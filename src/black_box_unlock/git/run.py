"""Single entry point for checked git subprocess calls.

Centralizes the three things every git invocation in this package needs: the
not-a-repo guard, the git-missing mapping, and the unborn-HEAD tolerance.
"""

import os
import subprocess
from pathlib import Path

from ..core.exceptions import (
    BlackBoxUnlockError,
    GitToolNotFoundError,
    InvalidRevisionError,
    NotAGitRepoError,
    RepositoryPathError,
)

_UNBORN_HEAD_MARKERS = ("does not have any commits", "bad default revision")


def _run(
    cmd: list[str],
    *,
    text: bool,
    stdin: bytes | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Run cmd checked, mapping a missing git binary. A failed command propagates."""
    try:
        return subprocess.run(
            cmd, input=stdin, capture_output=True, text=text, check=True, timeout=timeout
        )
    except FileNotFoundError as e:
        raise GitToolNotFoundError("git not found on PATH") from e


def _git_command(repo_path: Path, args: list[str], config: list[str] | None = None) -> list[str]:
    if not (repo_path / ".git").exists():
        raise NotAGitRepoError(f"Not a git repository: {repo_path}")
    cmd = [
        "git",
        "-c",
        "core.quotePath=false",
        "-c",
        "color.ui=false",
        "-c",
        "diff.noprefix=false",
        "-c",
        "diff.mnemonicPrefix=false",
    ]
    for setting in config or []:
        cmd += ["-c", setting]
    return [*cmd, "-C", str(repo_path), *args]


def resolve_repo_root(path: Path) -> Path:
    """Return the repository root for path, supporting subdirectories and linked worktrees.

    Fast-paths an existing ``.git`` directory so unit tests with synthetic ``.git``
    directories do not shell out unnecessarily. Linked worktrees (where ``.git`` is
    a file pointing at a gitdir) are always verified via ``git rev-parse`` so stale
    or broken worktree pointers raise ``NotAGitRepoError``.
    """
    if (path / ".git").is_dir():
        return path
    return repo_toplevel(path.resolve())


def repo_toplevel(path: Path) -> Path:
    """Return the working-tree root that contains path, asking git rather than looking for .git.

    Works from subdirectories and linked worktrees, where run_git's
    ``.git`` check does not hold.

    Raises:
        NotAGitRepoError: If path is not inside a git working tree.
        GitToolNotFoundError: If the git binary is not installed.
    """
    try:
        result = _run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], text=True)
    except subprocess.CalledProcessError as e:
        raise NotAGitRepoError(f"Not a git repository: {path}: {e.stderr.strip()}") from e
    return Path(result.stdout.strip())


def run_git(
    repo_path: Path,
    args: list[str],
    *,
    config: list[str] | None = None,
    tolerate_unborn: bool = False,
    timeout: float | None = None,
) -> str:
    """Run a checked git command in repo_path and return stdout.

    Always passes core.quotePath=false so non-ASCII paths survive; extra ``-c``
    settings go in ``config``. With ``tolerate_unborn``, an unborn-HEAD repo
    (freshly init'd, no commits) yields "" instead of raising.

    Raises:
        NotAGitRepoError: If repo_path is not a git repository.
        GitToolNotFoundError: If the git binary is not installed.
    """
    try:
        result = _run(_git_command(repo_path, args, config), text=True, timeout=timeout)
    except subprocess.CalledProcessError as e:
        stderr_text = (
            e.stderr.decode(errors="ignore") if isinstance(e.stderr, bytes) else (e.stderr or "")
        )
        if (
            tolerate_unborn
            and e.returncode == 128
            and any(m in stderr_text for m in _UNBORN_HEAD_MARKERS)
        ):
            return ""
        raise
    return result.stdout


def run_git_bytes(repo_path: Path, args: list[str], *, stdin: bytes = b"") -> bytes:
    """Run a checked git command with bytes on stdin and return stdout as bytes.

    For batch commands such as ``cat-file --batch`` whose output mixes headers
    with raw blob contents. A failed command raises
    subprocess.CalledProcessError whose ``stderr`` is bytes.

    Raises:
        NotAGitRepoError: If repo_path is not a git repository.
        GitToolNotFoundError: If the git binary is not installed.
    """
    return _run(_git_command(repo_path, args), text=False, stdin=stdin).stdout


def validate_git_rev(rev: str) -> str:
    """Reject empty, whitespace-padded, NUL-containing, or leading-dash revision strings."""
    if not rev or rev != rev.strip() or "\0" in rev or rev.startswith("-"):
        raise InvalidRevisionError(f"Invalid Git revision: {rev!r}")
    return rev


def head_oid(repo_path: Path, rev: str = "HEAD") -> str | None:
    """Return the full oid of rev (HEAD by default), or None when rev names no commit.

    An unborn HEAD makes git say "unknown revision", which is not one of the
    unborn markers run_git tolerates, so the verify failure is caught here.
    """
    validate_git_rev(rev)
    try:
        return (
            run_git(
                repo_path,
                ["rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"],
            ).strip()
            or None
        )
    except subprocess.CalledProcessError:
        return None


def is_shallow(repo_path: Path) -> bool:
    """Return True when the repository is a shallow clone."""
    return run_git(repo_path, ["rev-parse", "--is-shallow-repository"]).strip() == "true"


def _parse_ls_tree_z(
    output: str, *, include_symlinks: bool = False
) -> tuple[frozenset[str], dict[str, str]]:
    """Parse ``git ls-tree -r --full-tree -z`` output into ``(all_paths, blob_oids)``."""
    excluded_modes = ("160000",) if include_symlinks else ("120000", "160000")
    all_paths: set[str] = set()
    blob_oids: dict[str, str] = {}
    for entry in output.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        all_paths.add(path)
        parts = meta.split(" ")
        if len(parts) == 3:
            mode, kind, oid = parts
            if mode not in excluded_modes and kind == "blob":
                blob_oids[path] = oid
    return frozenset(all_paths), blob_oids


def tree_entries(repo_path: Path, rev: str = "HEAD") -> tuple[frozenset[str], dict[str, str]]:
    """Return ``(all_paths, regular_oids)`` at ``rev`` using one ``git ls-tree -z`` call.

    ``regular_oids`` maps each regular-file path (excluding symlinks and submodules)
    to its Git blob OID.
    """
    validate_git_rev(rev)
    output = run_git(
        repo_path,
        ["ls-tree", "-r", "--full-tree", "-z", rev, "--"],
        tolerate_unborn=True,
    )
    return _parse_ls_tree_z(output)


def tree_paths(repo_path: Path, rev: str = "HEAD") -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(all_paths, regular_paths)`` at ``rev`` using one ``git ls-tree -z`` call.

    ``regular_paths`` excludes symlinks (mode 120000) and submodules (mode 160000).
    """
    all_paths, regular_oids = tree_entries(repo_path, rev)
    return all_paths, frozenset(regular_oids)


def head_paths(repo_path: Path, rev: str = "HEAD") -> frozenset[str]:
    """Return every repo-relative file path in the tree at rev (HEAD by default).

    Raises:
        NotAGitRepoError: If repo_path is not a git repository.
        GitToolNotFoundError: If the git binary is not installed.
        InvalidRevisionError: If rev starts with '-' or is malformed.
    """
    validate_git_rev(rev)
    output = run_git(
        repo_path,
        ["ls-tree", "-r", "--name-only", "--full-tree", "-z", rev, "--"],
    )
    return frozenset(path for path in output.split("\0") if path)


def _blob_oids_at_rev(
    repo_path: Path, rev: str, *, include_symlinks: bool = False
) -> dict[str, str]:
    """Map tracked paths at ``rev`` (or the git index when ``rev == ""``) to blob OIDs."""
    excluded_modes = ("160000",) if include_symlinks else ("120000", "160000")
    if rev == "":
        output = run_git(repo_path, ["ls-files", "-s", "-z"])
        oids: dict[str, str] = {}
        for entry in output.split("\0"):
            if not entry or "\t" not in entry:
                continue
            meta, path = entry.split("\t", 1)
            parts = meta.split(" ")
            if len(parts) == 3:
                mode, oid, stage = parts
                if mode not in excluded_modes and stage == "0":
                    oids[path] = oid
        return oids
    validate_git_rev(rev)
    output = run_git(
        repo_path,
        ["ls-tree", "-r", "--full-tree", "-z", rev, "--"],
        tolerate_unborn=True,
    )
    _, oids = _parse_ls_tree_z(output, include_symlinks=include_symlinks)
    return oids


def _resolve_unsafe_batch_specs(repo_path: Path, specs: list[str]) -> dict[str, str]:
    """Resolve line-break-containing ``<rev>:<path>`` specs to hex OIDs via NUL-delimited listings."""
    by_rev: dict[str, list[tuple[str, str]]] = {}
    for spec in specs:
        if "\0" in spec or ":" not in spec:
            continue
        rev, path = spec.split(":", 1)
        if "\n" in rev or "\r" in rev:
            continue
        if rev != "":
            try:
                validate_git_rev(rev)
            except InvalidRevisionError:
                continue
        by_rev.setdefault(rev, []).append((spec, path))

    resolved: dict[str, str] = {}
    for rev, items in by_rev.items():
        try:
            oids = _blob_oids_at_rev(repo_path, rev, include_symlinks=True)
        except subprocess.CalledProcessError:
            continue
        for spec, path in items:
            oid = oids.get(path)
            if oid is not None:
                resolved[spec] = oid
    return resolved


def batch_cat_file(
    repo_path: Path,
    specs: list[str],
    *,
    strict: bool = False,
) -> dict[str, tuple[str, str]]:
    """Batch-read git blob objects by object spec (e.g. blob OID or ``<rev>:<path>``).

    Returns ``{spec: (blob_oid, decoded_content)}`` for every spec that resolves
    to a blob. Missing objects, trees, commits, and tags are omitted. Specs
    containing line breaks are resolved to blob OIDs via NUL-delimited tree/index
    listings so they can never split ``cat-file --batch`` requests.
    """
    unique_specs = list(dict.fromkeys(specs))
    if not unique_specs:
        return {}
    unsafe_specs = [spec for spec in unique_specs if any(ch in spec for ch in ("\n", "\r", "\0"))]
    resolved_unsafe = _resolve_unsafe_batch_specs(repo_path, unsafe_specs) if unsafe_specs else {}

    query_to_specs: dict[str, list[str]] = {}
    for spec in unique_specs:
        if any(ch in spec for ch in ("\n", "\r", "\0")):
            query = resolved_unsafe.get(spec)
            if query is None:
                continue
        else:
            query = spec
        query_to_specs.setdefault(query, []).append(spec)

    queries = list(query_to_specs)
    if not queries:
        return {}
    try:
        output = run_git_bytes(
            repo_path,
            ["cat-file", "--batch"],
            stdin="".join(f"{query}\n" for query in queries).encode(),
        )
    except subprocess.CalledProcessError as e:
        detail = (
            e.stderr.decode(errors="ignore") if isinstance(e.stderr, bytes) else (e.stderr or "")
        )
        if strict:
            raise BlackBoxUnlockError(f"git cat-file failed: {detail}") from e
        return {}
    contents: dict[str, tuple[str, str]] = {}
    pos = 0
    for query in queries:
        newline = output.index(b"\n", pos)
        header = output[pos:newline].decode(errors="ignore")
        pos = newline + 1
        if header.endswith((" missing", " ambiguous")):
            continue
        oid, kind, size = header.split(" ", 2)
        byte_len = int(size)
        if kind == "blob":
            decoded = (oid, output[pos : pos + byte_len].decode(errors="ignore"))
            for spec in query_to_specs[query]:
                contents[spec] = decoded
        pos += byte_len + 1
    return contents


def read_git_blobs(
    repo_path: Path,
    rev: str,
    paths: list[str],
    *,
    strict: bool = False,
    regular_paths: frozenset[str] | None = None,
    regular_oids: dict[str, str] | None = None,
) -> dict[str, str]:
    """Batch-read regular-file blobs at ``rev`` (or ``""`` for the git index).

    Resolves paths to blob OIDs via NUL-delimited tree/index listings before
    calling ``git cat-file --batch``, so filenames containing newlines cannot
    split batch requests or shift responses.

    Missing paths, trees, symlinks (mode 120000), and submodules are omitted.
    When ``strict=True``, git tree/object lookup failures raise ``BlackBoxUnlockError``.
    """
    if not paths:
        return {}
    if rev != "":
        validate_git_rev(rev)
    if regular_oids is None:
        try:
            regular_oids = _blob_oids_at_rev(repo_path, rev)
        except subprocess.CalledProcessError as e:
            if strict:
                detail = (
                    e.stderr.decode(errors="ignore")
                    if isinstance(e.stderr, bytes)
                    else (e.stderr or "")
                )
                raise BlackBoxUnlockError(f"git cat-file failed: {detail}") from e
            return {}
    path_to_oid = {
        path: regular_oids[path]
        for path in paths
        if path in regular_oids and (regular_paths is None or path in regular_paths)
    }
    if not path_to_oid:
        return {}
    blobs = batch_cat_file(repo_path, list(path_to_oid.values()), strict=strict)
    return {path: blobs[oid][1] for path, oid in path_to_oid.items() if oid in blobs}


def relative_to_repo(repo_path: Path, file_path: str) -> str:
    """Return file_path as the repo-relative POSIX path git records it under.

    Parent directories are resolved, so a path through a symlinked directory
    (macOS ``/tmp`` versus ``/private/tmp``) lands inside the repository. The
    final component is not, so a tracked symlink keeps its own path.

    Raises:
        RepositoryPathError: If the path lies outside the repository, or is a directory.
    """
    root = repo_path.resolve()
    candidate = Path(file_path)
    joined = candidate if candidate.is_absolute() else root / candidate
    normalised = Path(os.path.normpath(joined))
    path = normalised.parent.resolve() / normalised.name
    if not path.is_relative_to(root):
        raise RepositoryPathError(f"{file_path} is outside the repository at {root}")
    rel = path.relative_to(root).as_posix()
    if rel == "." or (path.is_dir() and not path.is_symlink()):
        raise RepositoryPathError(f"{file_path} is a directory; name a file")
    return rel
