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


def tree_paths(repo_path: Path, rev: str = "HEAD") -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(all_paths, regular_paths)`` at ``rev`` using one ``git ls-tree -z`` call.

    ``regular_paths`` excludes symlinks (mode 120000) and submodules (mode 160000).
    """
    validate_git_rev(rev)
    output = run_git(
        repo_path,
        ["ls-tree", "-r", "--full-tree", "-z", "--end-of-options", rev],
        tolerate_unborn=True,
    )
    all_paths: set[str] = set()
    regular_paths: set[str] = set()
    for entry in output.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        all_paths.add(path)
        if not meta.startswith(("120000 ", "160000 ")):
            regular_paths.add(path)
    return frozenset(all_paths), frozenset(regular_paths)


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
        ["ls-tree", "-r", "--name-only", "--full-tree", "--end-of-options", rev],
    )
    return frozenset(output.splitlines())


def _non_symlink_paths(repo_path: Path, rev: str | None, paths: list[str]) -> list[str]:
    """Filter paths to regular-file entries at ``rev`` (or the index when ``rev == ""``).

    Symlinks (mode 120000) and submodules (mode 160000) are omitted so callers
    never score symlink target strings or dereference paths outside the repo.
    """
    if rev == "":
        output = run_git(repo_path, ["ls-files", "-s", "-z"])
        regular = {
            entry.split("\t", 1)[1]
            for entry in output.split("\0")
            if entry and not entry.startswith(("120000 ", "160000 "))
        }
    else:
        _, regular = tree_paths(repo_path, rev or "HEAD")
    return [path for path in paths if path in regular]


def batch_cat_file(
    repo_path: Path,
    specs: list[str],
    *,
    strict: bool = False,
) -> dict[str, tuple[str, str]]:
    """Batch-read git blob objects by object spec (e.g. ``<rev>:<path>``).

    Returns ``{spec: (blob_oid, decoded_content)}`` for every spec that resolves
    to a blob. Missing objects, trees, commits, and tags are omitted.
    """
    unique_specs = list(dict.fromkeys(specs))
    if not unique_specs:
        return {}
    try:
        output = run_git_bytes(
            repo_path,
            ["cat-file", "--batch"],
            stdin="".join(f"{spec}\n" for spec in unique_specs).encode(),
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
    for spec in unique_specs:
        newline = output.index(b"\n", pos)
        header = output[pos:newline].decode(errors="ignore")
        pos = newline + 1
        if header.endswith(" missing"):
            continue
        oid, kind, size = header.split(" ", 2)
        byte_len = int(size)
        if kind == "blob":
            contents[spec] = (oid, output[pos : pos + byte_len].decode(errors="ignore"))
        pos += byte_len + 1
    return contents


def read_git_blobs(
    repo_path: Path,
    rev: str,
    paths: list[str],
    *,
    strict: bool = False,
    regular_paths: frozenset[str] | None = None,
) -> dict[str, str]:
    """Batch-read regular-file blobs at ``rev`` (or ``""`` for the git index).

    Missing paths, trees, symlinks (mode 120000), and submodules are omitted.
    When ``strict=True``, git tree/object lookup failures raise ``BlackBoxUnlockError``.
    """
    if not paths:
        return {}
    if rev != "":
        validate_git_rev(rev)
    if regular_paths is not None:
        selected = [path for path in paths if path in regular_paths]
    else:
        try:
            selected = _non_symlink_paths(repo_path, rev, paths)
        except subprocess.CalledProcessError as e:
            if strict:
                detail = (
                    e.stderr.decode(errors="ignore")
                    if isinstance(e.stderr, bytes)
                    else (e.stderr or "")
                )
                raise BlackBoxUnlockError(f"git cat-file failed: {detail}") from e
            return {}
    if not selected:
        return {}
    spec_to_path = {f"{rev}:{path}": path for path in selected}
    blobs = batch_cat_file(repo_path, list(spec_to_path), strict=strict)
    return {spec_to_path[spec]: content for spec, (_, content) in blobs.items()}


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
