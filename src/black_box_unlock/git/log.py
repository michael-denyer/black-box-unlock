"""Native git history extraction via git log --numstat.

`fetch_git_history` is the boundary: it parses raw git output into typed
`Commit` models once, so downstream forensics never touch raw strings or
re-parse timestamps. It also follows renames, so every path it returns is the
file's name at the end of the history.
"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .run import run_git, validate_git_rev

Clock = Literal["author", "committer"]

# \x01 marks the start of a commit record so we never collide with file content.
_COMMIT_MARKER = "\x01"
# \x1f separates optional DAG metadata (sha, parents) from the legacy tab fields.
_DAG_SEPARATOR = "\x1f"
# %x09 is a git-side tab — the field separator _parse_log_output splits on.
# %aE applies .mailmap so one person with several emails counts once.
_PRETTY_FORMATS: dict[Clock, str] = {
    "author": f"{_COMMIT_MARKER}%H{_DAG_SEPARATOR}%P{_DAG_SEPARATOR}%aI%x09%aE%x09%s",
    "committer": f"{_COMMIT_MARKER}%H{_DAG_SEPARATOR}%P{_DAG_SEPARATOR}%cI%x09%aE%x09%s",
}


class CommitFile(BaseModel):
    """One file's line delta within a commit (line counts default 0 for callers that ignore them).

    ``path`` is the file's name at the end of the history. ``former_paths``
    lists the other names it had in this commit: the source of a rename, or
    the name an older commit recorded before a later rename.
    """

    path: str
    added_lines: int = 0
    deleted_lines: int = 0
    former_paths: list[str] = []


class Commit(BaseModel):
    """One commit's history record. The timestamp is parsed once, here at the boundary."""

    sha: str = ""
    timestamp: datetime
    author_email: str = ""
    message: str = ""
    files: list[CommitFile] = []

    def is_bulk(self, max_changeset_size: int) -> bool:
        """True when the commit touches more distinct paths than max_changeset_size."""
        return len({file.path for file in self.files}) > max_changeset_size


def exclude_bulk(commits: list[Commit], max_changeset_size: int) -> tuple[list[Commit], int]:
    """Drop bulk commits (migrations, vendoring, reformatting) and count them."""
    kept = [commit for commit in commits if not commit.is_bulk(max_changeset_size)]
    return kept, len(commits) - len(kept)


def fetch_git_history(
    repo_path: Path,
    days: int,
    rev: str | None = None,
    *,
    clock: Clock = "author",
    aliases: dict[str, str] | None = None,
    timeout: float | None = None,
) -> list[Commit]:
    """Fetch commit history with per-file line stats as typed Commit models.

    History ends at rev when given, otherwise at HEAD. A range such as
    `a..b` is accepted as rev.

    `--since` always filters on committer date. `clock` picks which date each
    Commit's timestamp records: author (the default, what the forensics show)
    or committer (what orders history; validation uses it so one clock both
    filters the window and splits it).

    Renames detected within the window are followed: each file is reported
    under its name at the end of the history, and older names move to
    ``CommitFile.former_paths``. Detection uses git's default similarity
    threshold (50%); bbu does not expose ``--find-renames`` tuning. A path
    reused after its file was renamed away stays a separate file. ``aliases``
    adds renames history cannot see yet (a reviewed change's own), mapping a
    path at ``rev`` to its new name; they are followed the same way.

    An empty repo (unborn HEAD) returns an empty list.

    Raises:
        NotAGitRepoError: If repo_path is not a git repository.
        GitToolNotFoundError: If the git binary is not installed.
    """
    if rev is not None:
        validate_git_rev(rev)
    output = run_git(
        repo_path,
        [
            "log",
            "--topo-order",
            f"--since={days} days ago",
            "--numstat",
            "--find-renames",
            "-z",
            f"--pretty=format:{_PRETTY_FORMATS[clock]}",
            *(["--end-of-options", rev] if rev is not None else []),
        ],
        tolerate_unborn=True,
        timeout=timeout,
    )
    return _parse_log_output(output, aliases)


@dataclass
class _RawFile:
    path: str
    previous_path: str | None
    added_lines: int
    deleted_lines: int


@dataclass
class _RawCommit:
    sha: str
    parents: tuple[str, ...]
    timestamp: str
    author_email: str
    message: str
    files: list[_RawFile] = field(default_factory=list)
    renames: list[tuple[str, str]] = field(default_factory=list)


def _parse_header(header: str) -> tuple[str, tuple[str, ...], str, str, str]:
    if _DAG_SEPARATOR in header:
        sha, parents_str, rest = header.split(_DAG_SEPARATOR, 2)
        parents = tuple(parents_str.split())
    else:
        sha, parents, rest = "", (), header
    timestamp, author_email, message = rest.split("\t", 2)
    return sha, parents, timestamp, author_email, message


def _parse_raw_commits(output: str) -> list[_RawCommit]:
    raw_commits: list[_RawCommit] = []
    current: _RawCommit | None = None
    fields = iter(output.split("\0"))

    for field_text in fields:
        if field_text.startswith(_COMMIT_MARKER):
            header, _, field_text = field_text[1:].partition("\n")
            sha, parents, timestamp, author_email, message = _parse_header(header)
            current = _RawCommit(
                sha=sha,
                parents=parents,
                timestamp=timestamp,
                author_email=author_email,
                message=message,
            )
            raw_commits.append(current)
        if not field_text.strip() or current is None:
            continue
        added, deleted, path = field_text.split("\t", 2)
        previous_path = None
        if not path:
            previous_path, path = next(fields), next(fields)
            current.renames.append((previous_path, path))
        if added == "-" or deleted == "-":
            continue  # binary file
        current.files.append(
            _RawFile(
                path=path,
                previous_path=previous_path,
                added_lines=int(added),
                deleted_lines=int(deleted),
            )
        )
    return raw_commits


def _after_renames(current_names: dict[str, str], renames: list[tuple[str, str]]) -> dict[str, str]:
    """Return the rename map seen by a commit's parents after applying this commit's renames."""
    if not renames:
        return dict(current_names)
    updated = dict(current_names)
    targets = {old: updated.get(new, new) for old, new in renames}
    for _, new in renames:
        updated.pop(new, None)
    updated.update(targets)
    return updated


def _resolve_dag_names(
    raw_commits: list[_RawCommit], aliases: dict[str, str] | None
) -> list[dict[str, str]]:
    """Propagate renames across a DAG so parallel branches merged after a rename stay unified."""
    n = len(raw_commits)
    idx = {commit.sha: i for i, commit in enumerate(raw_commits) if commit.sha}
    anc = [1 << i for i in range(n)]
    has_child = [False] * n
    for i in range(n - 1, -1, -1):
        for parent_sha in raw_commits[i].parents:
            parent_idx = idx.get(parent_sha)
            if parent_idx is not None:
                anc[i] |= anc[parent_idx]
                has_child[parent_idx] = True

    seed = dict(aliases or {})
    names_at: list[dict[str, str] | None] = [
        dict(seed) if not has_child[i] else None for i in range(n)
    ]
    for i in range(n):
        names = names_at[i]
        if names is None:
            names = dict(seed)
            names_at[i] = names
        parent_names = _after_renames(names, raw_commits[i].renames)
        for parent_sha in raw_commits[i].parents:
            parent_idx = idx.get(parent_sha)
            if parent_idx is None:
                continue
            existing = names_at[parent_idx]
            if existing is None:
                names_at[parent_idx] = dict(parent_names)
            else:
                for old, target in parent_names.items():
                    existing.setdefault(old, target)

    resolved: list[dict[str, str]] = [m if m is not None else {} for m in names_at]
    # Reconcile renames across sibling branches merged into a common descendant:
    # an edit to `old` on a parallel branch (neither ancestor nor descendant of the
    # rename commit) belongs to the same file unless a closer rename already claimed it.
    for r, commit in enumerate(raw_commits):
        if not commit.renames:
            continue
        r_bit = 1 << r
        for old, new in commit.renames:
            final_target = resolved[r].get(new, new)
            for c in range(n):
                if c == r or (anc[c] & r_bit) or (anc[r] & (1 << c)):
                    continue
                if old not in resolved[c]:
                    resolved[c][old] = final_target
    return resolved


def _materialize_commit(raw: _RawCommit, current_names: dict[str, str]) -> Commit:
    files_by_path: dict[str, CommitFile] = {}
    for item in raw.files:
        final_path = current_names.get(item.path, item.path)
        names = dict.fromkeys(name for name in (item.previous_path, item.path) if name)
        commit_file = CommitFile(
            path=final_path,
            added_lines=item.added_lines,
            deleted_lines=item.deleted_lines,
            former_paths=[name for name in names if name != final_path],
        )
        existing = files_by_path.get(final_path)
        files_by_path[final_path] = (
            merge_commit_files(existing, commit_file) if existing is not None else commit_file
        )
    return Commit(
        sha=raw.sha,
        timestamp=raw.timestamp,
        author_email=raw.author_email,
        message=raw.message,
        files=list(files_by_path.values()),
    )


def _parse_log_output(output: str, aliases: dict[str, str] | None = None) -> list[Commit]:
    """Parse NUL-delimited git log --numstat output, newest commit first, into Commit models.

    With -z, a commit header ends in a newline that runs straight into its
    first numstat record, and a rename record is ``added\\tdeleted\\t`` followed
    by the old and new paths as separate NUL-terminated fields.

    Walking from newest to oldest, ``current_names`` maps a name seen in older
    history to the file's final name. It starts from ``aliases``, the renames
    newer than the history itself. A rename's effect starts at the commit
    below it, so the renames a commit records apply once it is fully parsed.
    When commit/parent hashes are present and history includes merges, renames
    propagate over the commit DAG so concurrent edits on merged branches stay
    attached to the renamed file.
    """
    raw_commits = _parse_raw_commits(output)
    if not raw_commits:
        return []

    has_renames = bool(aliases) or any(commit.renames for commit in raw_commits)
    has_dag = (
        has_renames
        and all(commit.sha for commit in raw_commits)
        and any(len(commit.parents) > 1 for commit in raw_commits)
    )
    if has_dag:
        names_per_commit = _resolve_dag_names(raw_commits, aliases)
        return [
            _materialize_commit(raw, names)
            for raw, names in zip(raw_commits, names_per_commit, strict=True)
        ]

    commits: list[Commit] = []
    current_names: dict[str, str] = dict(aliases or {})
    for raw in raw_commits:
        commits.append(_materialize_commit(raw, current_names))
        if raw.renames:
            current_names = _after_renames(current_names, raw.renames)
    return commits


def merge_commit_files(first: CommitFile, second: CommitFile) -> CommitFile:
    """Combine two records of one file within a commit into one."""
    return first.model_copy(
        update={
            "added_lines": first.added_lines + second.added_lines,
            "deleted_lines": first.deleted_lines + second.deleted_lines,
            "former_paths": list(dict.fromkeys(first.former_paths + second.former_paths)),
        }
    )
