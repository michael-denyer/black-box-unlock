"""Per-function churn for one file via git patch parsing (Tornhill's X-Ray).

Engine: one `git log --follow -p -U0` pass with git's built-in language diff drivers
injected via a temp core.attributesFile (an in-repo .gitattributes still wins).
For .py files, each revision's content is fetched and hunks are attributed to
exact ast spans (indentation fallback on SyntaxError); other languages use the
hunk-header function name, which git truncates at ~80 bytes.
"""

import re
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from ..complexity import indentation_complexity_lines
from ..core.exceptions import GitToolNotFoundError, NotAGitRepoError
from ..core.models import FileXRay, FunctionChurn, FunctionCoupling
from ..spans import (
    SPAN_LANGUAGES,
    FunctionSpan,
    indentation_spans,
    python_spans,
    span_at,
    spans_for_language,
)
from .run import run_git

# Pairs sharing fewer commits than this are noise within a recency window.
MIN_SHARED_REVISIONS = 2

# git's stderr when a path simply did not exist at a revision (the normal
# deletion case) — distinct from a real failure we must surface. git picks
# between the two by whether the path currently exists on disk, so both are
# legitimate absence signals and must stay silent. Caveat: a corrupt/missing
# *tree* object also yields "exists on disk, but not in", so that rare
# corruption is indistinguishable here and degrades silently (git log -p runs
# first and would usually surface it); blob corruption says "bad object" and is
# logged. Narrowing these markers would spuriously warn on real deletions.
_ABSENT_PATH_MARKERS = ("does not exist in", "exists on disk, but not in")

UNSUPPORTED_LANGUAGE = "unsupported language"

UNPARSEABLE_SNAPSHOT = "current snapshot could not be parsed"

HEADER_ONLY_ATTRIBUTION = "no span attribution for this language"

_COMMIT_MARKER = "\x01"
_DAG_SEPARATOR = "\x1f"
_PRETTY_FORMAT = f"{_COMMIT_MARKER}%H{_DAG_SEPARATOR}%P"
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
_HEADER_DEF_RE = re.compile(r"\bdef\s+([\w.]+[?!=]?)")

# Map of extensions to git diff drivers (built-in userdiff.c plus custom xfuncname below).
DIFF_DRIVERS = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
    ".mts": "javascript",
    ".cts": "javascript",
    ".go": "golang",
    ".java": "java",
    ".kt": "kotlin",
    ".rs": "rust",
    ".rb": "ruby",
    ".php": "php",
    ".pl": "perl",
    ".cs": "csharp",
    ".c": "cpp",
    ".h": "cpp",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".swift": "swift",
    ".ex": "elixir",
    ".exs": "elixir",
    ".dart": "dart",
    ".m": "objc",
    ".sh": "bash",
    ".bash": "bash",
    ".css": "css",
    ".html": "html",
    ".md": "markdown",
    ".tex": "tex",
    ".f90": "fortran",
    ".pas": "pascal",
    ".scm": "scheme",
}

# POSIX ERE xfuncname patterns for drivers git's userdiff.c does not bundle.
_CUSTOM_XFUNCNAME = {
    "javascript": (
        "^[ \t]*("
        "(export[ \t]+(default[ \t]+)?)?(async[ \t]+)?function[ \t*]+[A-Za-z_$][A-Za-z0-9_$]*|"
        "(export[ \t]+(default[ \t]+)?)?(abstract[ \t]+)?class[ \t]+[A-Za-z_$][A-Za-z0-9_$]*|"
        "(export[ \t]+)?(const|let|var)[ \t]+[A-Za-z_$][A-Za-z0-9_$]*[ \t]*=[ \t]*(async[ \t]+)?(\\([^)]*\\)|[A-Za-z_$][A-Za-z0-9_$]*)[ \t]*=>|"
        "(export[ \t]+)?(const|let|var)[ \t]+[A-Za-z_$][A-Za-z0-9_$]*[ \t]*=[ \t]*(async[ \t]+)?function[ \t*(]|"
        "(public|private|protected|static|readonly|async|get|set)[ \t]+[A-Za-z_$][A-Za-z0-9_$]*[ \t]*\\([^)]*\\)[^{;]*\\{"
        ").*$"
    ),
}


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str  # funcname text from the hunk header ("" if none)


@dataclass
class CommitPatch:
    sha: str
    hunks: list[Hunk] = field(default_factory=list)
    old_path: str | None = None  # file's name in the parent; None when the patch omits it
    new_path: str | None = None  # file's name at sha; differs from the X-Rayed path before a rename
    created: bool = (
        False  # the patch adds the file; --follow keeps walking past this into a reused name
    )
    parents: tuple[str, ...] = ()


def _attributes_content() -> str:
    """Build gitattributes content mapping known extensions to built-in diff drivers."""
    return "\n".join(f"*{ext} diff={drv}" for ext, drv in sorted(DIFF_DRIVERS.items())) + "\n"


def _until_creation(commits: list[CommitPatch]) -> list[CommitPatch]:
    """Cut a newest-first patch log at the commit that created the file.

    ``git log --follow`` keeps the old pathspec after a rename chain reaches
    the file's creation, so a name reused by an unrelated earlier file would
    leak that file's history in. File-level history keeps the two apart, and
    X-Ray must agree with it.
    """
    for index, commit in enumerate(commits):
        if commit.created:
            return commits[: index + 1]
    return commits


def _parse_patch_log_raw(output: str) -> list[CommitPatch]:
    """Parse patch log keeping zero-hunk creation and pure-rename commits for boundary/rename detection."""
    commits: list[CommitPatch] = []
    current: CommitPatch | None = None
    for line in output.splitlines():
        if line.startswith(_COMMIT_MARKER):
            header = line[1:].strip()
            if _DAG_SEPARATOR in header:
                sha, parents_str = header.split(_DAG_SEPARATOR, 1)
                parents = tuple(parents_str.split())
            else:
                sha, parents = header, ()
            current = CommitPatch(sha=sha, parents=parents)
            commits.append(current)
        elif (
            current is not None
            and not current.hunks
            and line.startswith(("--- /dev/null", "new file mode "))
        ):
            current.created = True
        elif current is not None and not current.hunks and line.startswith("rename from "):
            current.old_path = line[len("rename from ") :].rstrip("\t")
        elif current is not None and not current.hunks and line.startswith("rename to "):
            current.new_path = line[len("rename to ") :].rstrip("\t")
        elif current is not None and not current.hunks and line.startswith(("--- a/", "+++ b/")):
            path = line[len("--- a/") :].rstrip("\t")
            if line.startswith("-"):
                current.old_path = path
            else:
                current.new_path = path
        elif current is not None:
            m = _HUNK_RE.match(line)
            if m:
                current.hunks.append(
                    Hunk(
                        old_start=int(m.group(1)),
                        old_count=int(m.group(2)) if m.group(2) is not None else 1,
                        new_start=int(m.group(3)),
                        new_count=int(m.group(4)) if m.group(4) is not None else 1,
                        header=m.group(5).strip(),
                    )
                )
    return commits


def parse_patch_log(output: str) -> list[CommitPatch]:
    """Parse `git log -p -U0 --pretty=<marker>%H` output into commits with hunks.

    The ``--- a/`` and ``+++ b/`` lines before a commit's first hunk name the
    file on each side, which differ on a rename that ``--follow`` crossed.
    Creation boundaries (including zero-byte ``new file mode`` commits) are
    respected before dropping commits without hunks.
    """
    return [c for c in _until_creation(_parse_patch_log_raw(output)) if c.hunks]


def _header_name(header: str) -> str | None:
    """Function identity from a hunk header: def name for Python, raw text otherwise."""
    if not header:
        return None
    m = _HEADER_DEF_RE.search(header)
    if m:
        return m.group(1)
    return header.strip() or None


def _attribute_hunk(
    hunk: Hunk, new_spans: list[FunctionSpan] | None, old_spans: list[FunctionSpan] | None
) -> dict[str, list[int]]:
    """Map function name -> [added, deleted] for one hunk.

    Each added line goes to the innermost span containing it in the post-image
    (new_spans); each deleted line goes to the innermost span containing it in
    the pre-image (old_spans), so a function removed by the commit still
    receives its deletions. A side whose spans are None (no snapshot, or one
    that could not be parsed) falls back to the hunk-header name for that
    side's lines; an empty list means the snapshot parsed and owns no lines.
    """
    out: dict[str, list[int]] = {}
    header = _header_name(hunk.header)
    sides = (
        (new_spans, hunk.new_start, hunk.new_count, 0),
        (old_spans, hunk.old_start, hunk.old_count, 1),
    )
    for spans, start, count, slot in sides:
        if spans is None:
            if header and count:
                out.setdefault(header, [0, 0])[slot] += count
            continue
        for line in range(start, start + count):
            span = span_at(spans, line)
            if span:
                out.setdefault(span.name, [0, 0])[slot] += 1
    return out


def _git_patch_log(
    repo_path: Path,
    file_path: str,
    days: int,
    *,
    extra_paths: list[str] | None = None,
    rev: str | None = None,
) -> str:
    """Run one `git log -p -U0` pass with diff drivers injected.

    When ``extra_paths`` is None, runs ``--follow`` on ``file_path`` (50%
    similarity rename tracking). When ``extra_paths`` is provided, queries
    ``[file_path, *extra_paths]`` without ``--follow`` in ``--topo-order`` so
    sibling-branch edits on renamed paths merged into HEAD are recovered.
    """
    attrs = tempfile.NamedTemporaryFile("w", suffix=".gitattributes", delete=False)
    attrs.write(_attributes_content())
    attrs.close()
    try:
        args = ["log", f"--since={days} days ago"]
        if extra_paths:
            args.append("--topo-order")
        else:
            args.append("--follow")
        args += [
            "-p",
            "-U0",
            f"--pretty=format:{_PRETTY_FORMAT}",
            *([rev] if rev is not None else []),
            "--",
            file_path,
            *(extra_paths or []),
        ]
        return run_git(
            repo_path,
            args,
            config=[
                f"core.attributesFile={attrs.name}",
                *(
                    f"diff.{driver}.xfuncname={pattern}"
                    for driver, pattern in _CUSTOM_XFUNCNAME.items()
                ),
            ],
            tolerate_unborn=True,
        )
    finally:
        Path(attrs.name).unlink(missing_ok=True)


def _recover_merged_rename_commits(
    repo_path: Path,
    file_path: str,
    days: int,
    raw_follow: list[CommitPatch],
    *,
    rev: str | None = None,
) -> list[CommitPatch]:
    """Recover sibling-branch commits on former paths that `git log --follow` skips across merges."""
    rename_sha_by_old: dict[str, str] = {}
    for commit in raw_follow:
        if commit.old_path and commit.old_path != (commit.new_path or file_path):
            rename_sha_by_old.setdefault(commit.old_path, commit.sha)
    if not rename_sha_by_old:
        return [c for c in raw_follow if c.hunks]

    creation_sha = next((c.sha for c in raw_follow if c.created), None)
    follow_shas = {c.sha for c in raw_follow}
    multi_raw = _parse_patch_log_raw(
        _git_patch_log(repo_path, file_path, days, extra_paths=sorted(rename_sha_by_old), rev=rev)
    )
    if creation_sha is not None:
        for i, commit in enumerate(multi_raw):
            if commit.sha == creation_sha:
                multi_raw = multi_raw[: i + 1]
                break

    idx = {commit.sha: i for i, commit in enumerate(multi_raw)}
    anc = [1 << i for i in range(len(multi_raw))]
    for i in range(len(multi_raw) - 1, -1, -1):
        for parent_sha in multi_raw[i].parents:
            p_idx = idx.get(parent_sha)
            if p_idx is not None:
                anc[i] |= anc[p_idx]

    recovered: list[CommitPatch] = []
    for i, commit in enumerate(multi_raw):
        if commit.sha in follow_shas or not commit.hunks:
            continue
        touched_path = commit.new_path or commit.old_path
        rename_sha = rename_sha_by_old.get(touched_path or "")
        if rename_sha is None:
            continue
        rename_idx = idx.get(rename_sha)
        # Skip commits strictly newer than the rename (a reused path with the same name).
        if rename_idx is not None and (anc[i] & (1 << rename_idx)):
            continue
        recovered.append(commit)

    base = [c for c in raw_follow if c.hunks]
    if not recovered:
        return base
    # Preserve multi_raw newest-first topological ordering across combined commits.
    keep_by_sha = {c.sha: c for c in [*base, *recovered]}
    ordered = [keep_by_sha.pop(c.sha) for c in multi_raw if c.sha in keep_by_sha]
    return [*ordered, *keep_by_sha.values()]


def _show(repo_path: Path, sha: str, file_path: str) -> str | None:
    """Return file content at a revision; None if absent there (e.g. deletion commit).

    Routes through run_git so the not-a-repo/git-missing guards and non-ASCII
    path handling stay uniform. A path that simply did not exist at ``sha`` is
    the expected case and yields None silently; any other git failure is logged
    (that revision falls back to coarse hunk-header attribution) and also yields
    None, so one bad revision never aborts the whole X-Ray.
    """
    try:
        return run_git(repo_path, ["show", f"{sha}:{file_path}"])
    except (NotAGitRepoError, GitToolNotFoundError, subprocess.CalledProcessError) as e:
        stderr = getattr(e, "stderr", "") or ""
        if not any(marker in stderr for marker in _ABSENT_PATH_MARKERS):
            logger.warning(
                "git show {}:{} failed; X-Ray attribution degraded for this revision: {}",
                sha,
                file_path,
                stderr.strip() or e,
            )
        return None


def _spans_for(
    source: str, where: str = "current snapshot", language: str = "python"
) -> list[FunctionSpan] | None:
    """Spans for one snapshot; None when the source is too deeply nested to parse.

    Pathological (usually generated) Python source makes ast recurse past the
    interpreter limit. That snapshot is treated as unparseable so the rest of
    the history is still analyzed.
    """
    if language != "python":
        return spans_for_language(language, source)
    try:
        return python_spans(source)
    except SyntaxError:
        return indentation_spans(source)
    except RecursionError:
        logger.warning("X-Ray: {} too deeply nested to parse; skipping its spans", where)
        return None


def _spans_at(
    repo_path: Path, rev: str, file_path: str, language: str = "python"
) -> list[FunctionSpan] | None:
    """Function spans of the file at a revision; None if absent or unparseable there."""
    content = _show(repo_path, rev, file_path)
    if content is None:
        return None
    return _spans_for(content, f"{rev}:{file_path}", language=language)


def _function_coupling(
    touched: dict[str, set[str]], names: set[str], min_ratio: float
) -> list[FunctionCoupling]:
    """Same-file function pairs that change together (X-Ray internal coupling).

    A pair is reported when it shares at least MIN_SHARED_REVISIONS commits and
    its ratio (shared / min revisions, Tornhill's formula) meets min_ratio.
    Only functions in `names` participate — coupling never references a
    function the X-Ray output doesn't list.
    """
    ordered = sorted(n for n in names if n in touched)
    pairs: list[FunctionCoupling] = []
    for i, a in enumerate(ordered):
        for b in ordered[i + 1 :]:
            shared = len(touched[a] & touched[b])
            if shared < MIN_SHARED_REVISIONS:
                continue
            pair = FunctionCoupling(
                function_a=a,
                function_b=b,
                shared_revisions=shared,
                revisions_a=len(touched[a]),
                revisions_b=len(touched[b]),
            )
            if pair.coupling_ratio >= min_ratio:
                pairs.append(pair)
    pairs.sort(key=lambda c: (-c.coupling_ratio, c.function_a, c.function_b))
    return pairs


def xray_file(
    repo_path: Path,
    file_path: str,
    days: int = 365,
    rev_cap: int = 200,
    min_coupling: float = 0.3,
    *,
    rev: str | None = None,
) -> FileXRay:
    """Compute per-function churn for one file (Tornhill's X-Ray).

    Ranks the file's functions by revisions x current indentation complexity
    and reports function pairs that change together (internal coupling).
    Files whose extension has no diff driver return no functions and a
    ``skipped`` reason instead of guessed names.
    Python files get exact ast attribution per revision; other languages use
    git hunk-header names (complexity 0.0, ranked by revisions).
    X-Ray reads only this file's history, so bulk commits that touch it count
    as revisions here even though repository-wide signals exclude them.

    Raises:
        NotAGitRepoError: If repo_path is not a git repository.
        GitToolNotFoundError: If the git binary is not installed.
    """
    if Path(file_path).suffix.lower() not in DIFF_DRIVERS:
        return FileXRay(
            path=file_path,
            days=days,
            revisions_analyzed=0,
            revision_cap_hit=False,
            functions=[],
            skipped=UNSUPPORTED_LANGUAGE,
        )
    raw_follow = _until_creation(
        _parse_patch_log_raw(_git_patch_log(repo_path, file_path, days, rev=rev))
    )
    commits = _recover_merged_rename_commits(repo_path, file_path, days, raw_follow, rev=rev)
    cap_hit = len(commits) > rev_cap
    commits = commits[:rev_cap]  # git log emits newest first
    span_language = SPAN_LANGUAGES.get(Path(file_path).suffix.lower())

    tallies: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # name -> [added, deleted]
    touched: dict[str, set[str]] = defaultdict(set)  # name -> commit shas
    for commit in commits:
        new_spans: list[FunctionSpan] | None = None
        old_spans: list[FunctionSpan] | None = None
        if span_language is not None:
            new_spans = _spans_at(
                repo_path, commit.sha, commit.new_path or file_path, language=span_language
            )
            if any(h.old_count for h in commit.hunks):
                old_spans = _spans_at(
                    repo_path,
                    f"{commit.sha}^",
                    commit.old_path or file_path,
                    language=span_language,
                )
        for hunk in commit.hunks:
            for name, (added, deleted) in _attribute_hunk(hunk, new_spans, old_spans).items():
                tallies[name][0] += added
                tallies[name][1] += deleted
                touched[name].add(commit.sha)

    functions = _build_functions(
        repo_path, file_path, span_language is not None, tallies, touched, rev=rev
    )
    functions.sort(key=lambda f: (-(f.hotspot_score or 0.0), -f.revisions, f.name))
    coupling = _function_coupling(touched, {f.name for f in functions}, min_coupling)
    return FileXRay(
        path=file_path,
        days=days,
        revisions_analyzed=len(commits),
        revision_cap_hit=cap_hit,
        functions=functions,
        coupling=coupling,
    )


def _build_functions(
    repo_path: Path,
    file_path: str,
    has_spans: bool,
    tallies: dict[str, list[int]],
    touched: dict[str, set[str]],
    *,
    rev: str | None = None,
) -> list[FunctionChurn]:
    """Join churn tallies onto the current snapshot's spans or pass through header-only names."""
    if not has_spans:
        return [
            FunctionChurn(
                name=name,
                revisions=len(touched[name]),
                lines_added=added,
                lines_deleted=deleted,
                complexity=None,
                score_unavailable_reason=HEADER_ONLY_ATTRIBUTION,
            )
            for name, (added, deleted) in tallies.items()
        ]
    # Read the committed snapshot used for history, including a symlink as its Git blob.
    content = _show(repo_path, rev or "HEAD", file_path)
    if content is None:
        return []
    lines = content.splitlines()
    language = SPAN_LANGUAGES.get(Path(file_path).suffix.lower(), "python")
    spans = _spans_for(content, language=language)
    if spans is None:
        return [
            FunctionChurn(
                name=name,
                revisions=len(touched[name]),
                lines_added=added,
                lines_deleted=deleted,
                complexity=None,
                score_unavailable_reason=UNPARSEABLE_SNAPSHOT,
            )
            for name, (added, deleted) in tallies.items()
        ]
    current = {s.name: s for s in spans}
    functions: list[FunctionChurn] = []
    for name, (added, deleted) in tallies.items():
        span = current.get(name)
        if span is None:
            continue  # vanished within the window; ranking targets current code
        functions.append(
            FunctionChurn(
                name=name,
                start_line=span.start,
                end_line=span.end,
                revisions=len(touched[name]),
                lines_added=added,
                lines_deleted=deleted,
                complexity=indentation_complexity_lines(lines[span.start - 1 : span.end]),
            )
        )
    return functions
