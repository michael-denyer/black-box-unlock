"""MCP server exposing forensic signals as agent context.

Run with: bbu-mcp (stdio transport). Register in Claude Code via the
black-box-unlock plugin or .mcp.json.

Offline results are cached per (repo, HEAD oid, days, shallow, config/mailmap,
hour) in a small LRU, so a new commit, unshallow, config/mailmap edit, or new
hour triggers a fresh analysis. ``include_ci=True`` and CI-only tools always run
fresh. Every result carries a ``provenance`` object saying which HEAD it read
and whether the cache served it.
"""

import functools
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from . import __version__
from .analysis import build_provenance, run_analysis
from .cicd.github_actions import collect_ci_signals
from .config import CONFIG_FILE_NAME
from .core.exceptions import BlackBoxUnlockError, NotAGitRepoError
from .core.models import AnalysisResult, FileForensics
from .doctor import diagnose_repo
from .git.changes import ChangeMode, selector_for
from .git.ownership import ownership_risk
from .git.run import head_oid, is_shallow, relative_to_repo, resolve_repo_root, run_git
from .git.xray import xray_file as _xray_file
from .path_roles import PathRole
from .review import ChangeReviewRequest
from .review import run_change_review as _run_change_review

mcp = MCPServer(
    "black-box-unlock",
    version=__version__,
)  # [1b] MCP server - forensic signals as agent tools

_CACHE_SIZE = 8


@dataclass(frozen=True, slots=True)
class _AnalysisCacheKey:
    repo_root: str
    head_oid: str | None
    days: int
    shallow: bool
    config_fingerprint: tuple[int, int] | None
    mailmap_fingerprint: tuple[int, int] | None
    hour_bucket: int


_cache: OrderedDict[_AnalysisCacheKey, AnalysisResult] = OrderedDict()
_cache_lock = threading.Lock()


def _hour_bucket() -> int:
    return int(time.time() // 3600)


def _file_fingerprint(path: Path) -> tuple[int, int] | None:
    """Return (mtime_ns, size) for path so edits invalidate the cache."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _repo_root_or_resolved(repo_path: str) -> Path:
    try:
        return resolve_repo_root(Path(repo_path)).resolve()
    except NotAGitRepoError:
        return Path(repo_path).resolve()


def _validate_positive(name: str, value: int) -> None:
    if value < 1:
        raise ToolError(f"{name} must be at least 1; got {value}")


def _validate_unit_interval(name: str, value: float) -> None:
    if not 0.0 <= value <= 1.0:
        raise ToolError(f"{name} must be between 0.0 and 1.0; got {value}")


def _analysis(repo_path: str, days: int, include_ci: bool = False) -> AnalysisResult:
    """Run (or reuse) an analysis for the repo's current HEAD.

    The key holds the HEAD oid, shallow-clone state, .bbu.toml and .mailmap
    fingerprints, and current hour, so a new commit, unshallow, config/mailmap
    edit, or rolled ``--days`` window forces a re-run. Calls with
    ``include_ci=True`` always run fresh because remote CI runs change
    independently of local HEAD. X-Ray is off here: ``xray_file`` is the
    on-demand path.
    """
    _validate_positive("days", days)
    root = resolve_repo_root(Path(repo_path)).resolve()
    if include_ci:
        return run_analysis(root, days=days, include_ci=True, xray_top=0)
    oid = head_oid(root)
    shallow = is_shallow(root) if (root / ".git").exists() else False
    key = _AnalysisCacheKey(
        repo_root=str(root),
        head_oid=oid,
        days=days,
        shallow=shallow,
        config_fingerprint=_file_fingerprint(root / CONFIG_FILE_NAME),
        mailmap_fingerprint=_file_fingerprint(root / ".mailmap"),
        hour_bucket=_hour_bucket(),
    )
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            provenance = hit.provenance.model_copy(update={"cached": True})
            return hit.model_copy(update={"provenance": provenance})
    result = run_analysis(root, days=days, include_ci=False, xray_top=0)
    with _cache_lock:
        _cache[key] = result
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return result


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _tool(*, open_world: bool) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Register fn as a read-only MCP tool with accurate annotations and error mapping."""
    annotations = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=open_world,
    )

    def decorator(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            try:
                return fn(*args, **kwargs)
            except (BlackBoxUnlockError, ValidationError, ValueError) as e:
                raise ToolError(str(e)) from e
            except subprocess.CalledProcessError as e:
                detail = (
                    e.stderr.decode(errors="ignore").strip()
                    if isinstance(e.stderr, bytes)
                    else (e.stderr or "").strip()
                )
                raise ToolError(detail or str(e)) from e

        return mcp.tool(annotations=annotations)(wrapper)

    return decorator


def _parse_roles(roles: list[str] | None) -> set[PathRole] | None:
    """Validate role names at the tool boundary."""
    if roles is None:
        return None
    if not roles:
        raise ToolError("roles must not be empty; omit it to return every role")
    valid = {role.value for role in PathRole}
    unknown = sorted(set(roles) - valid)
    if unknown:
        raise ToolError(f"Unknown path role(s) {unknown}; valid roles: {sorted(valid)}")
    return {PathRole(name) for name in roles}


def _file_dict(f: FileForensics, *, include_coupling: bool = True) -> dict[str, Any]:
    """Dump a file for a tool result; the MCP analysis never runs X-Ray, so say so.

    List views such as ``get_hotspots`` and ``get_repo_overview`` omit the full
    ``coupled_with`` list and include ``coupled_count`` instead so agents save
    context tokens and fetch partner details on demand via ``get_coupled_files``.
    """
    exclude = {"functions", "xray_failed"}
    if not include_coupling:
        exclude.add("coupled_with")
    data = f.model_dump(mode="json", exclude=exclude)
    if not include_coupling:
        data["coupled_count"] = len(f.coupled_with)
    data["xray_skipped"] = "not requested"
    return data


def _provenance(result: AnalysisResult) -> dict[str, Any]:
    return result.provenance.model_dump(mode="json")


def _in_tree(repo_path: str, rel: str) -> bool:
    """True when git tracks rel in the index or at HEAD; untracked and ignored files are not."""
    root = _repo_root_or_resolved(repo_path)
    try:
        run_git(root, ["ls-files", "--error-unmatch", "--", rel])
        return True
    except subprocess.CalledProcessError:
        pass
    try:
        return bool(run_git(root, ["ls-tree", "HEAD", "--", rel]).strip())
    except subprocess.CalledProcessError:
        return False


def _no_history(repo_path: str, rel: str, days: int, *, in_tree: bool | None = None) -> ToolError:
    """Say why a path has no record: absent from the tree, or present but quiet in the window."""
    present = _in_tree(repo_path, rel) if in_tree is None else in_tree
    if present:
        return ToolError(f"{rel} exists but has no history in the last {days} days")
    return ToolError(f"{rel} is not in the repository tree")


def _find_file(repo_path: str, file_path: str, days: int, result: AnalysisResult) -> FileForensics:
    rel = relative_to_repo(_repo_root_or_resolved(repo_path), file_path)
    for f in result.files:
        if f.path == rel:
            return f
    raise _no_history(repo_path, rel, days)


@_tool(open_world=True)
def get_hotspots(
    repo_path: str = ".",
    days: int = 30,
    top_n: int = 10,
    include_ci: bool = False,
    roles: list[str] | None = None,
) -> dict[str, Any]:
    """Top hotspot files (commits x complexity), with bug-fix and CI failure counts.

    Use this to prioritize code review and refactoring: the highest-scoring
    files are the unstable, complex code where defects concentrate.

    Returns {"hotspots": [...], "provenance": {...}}. ``provenance`` names the
    HEAD oid analysed, when, the window, whether the repo is a shallow clone
    (history is truncated), the bbu version, whether this call hit the
    cache, and any warnings. The cache follows HEAD, so a new commit is reflected. Per-function
    X-Ray is not included here; call xray_file for it.

    Set include_ci=True to include CI build-failure counts; slower, needs gh.
    Set roles (source, test, docs, config, migration, generated, other) to keep
    only files with those path roles; the filter runs before top_n.
    """
    _validate_positive("days", days)
    _validate_positive("top_n", top_n)
    wanted = _parse_roles(roles)
    result = _analysis(repo_path, days, include_ci)
    files = [f for f in result.files if wanted is None or f.path_role in wanted]
    return {
        "hotspots": [_file_dict(f, include_coupling=False) for f in files[:top_n]],
        "ci_status": result.ci_status.model_dump(mode="json"),
        "provenance": _provenance(result),
    }


@_tool(open_world=True)
def get_repo_overview(
    repo_path: str = ".",
    days: int = 90,
    top_n: int = 5,
    include_ci: bool = False,
    roles: list[str] | None = None,
) -> dict[str, Any]:
    """Compact repository forensic overview: top hotspots, top couplings, diffuse ownership, and summary.

    Use this instead of dumping full JSON from ``bbu analyze-repo`` when
    surveying a repository. By default, hotspots focus on ``source`` and
    ``migration`` roles so test suites do not crowd out code hotspots; pass
    ``roles`` explicitly to inspect other roles. Call ``get_coupled_files``,
    ``get_file_forensics``, or ``xray_file`` to drill into a specific file.
    """
    _validate_positive("days", days)
    _validate_positive("top_n", top_n)
    parsed_roles = _parse_roles(roles)
    wanted = parsed_roles if parsed_roles is not None else {PathRole.source, PathRole.migration}
    result = _analysis(repo_path, days, include_ci)
    ranked_files = [f for f in result.files if f.path_role in wanted]
    if not ranked_files and roles is None:
        ranked_files = result.files

    diffuse = [
        {
            "path": f.path,
            "path_role": f.path_role.value,
            "author_count": f.author_count,
            "main_author": f.main_author,
            "main_author_share": f.main_author_share,
            "commits": f.commits,
        }
        for f in result.files
        if f.is_high_risk
    ][:top_n]

    overview: dict[str, Any] = {
        "repo": result.repo,
        "summary": result.summary.model_dump(mode="json"),
        "hotspots": [_file_dict(f, include_coupling=False) for f in ranked_files[:top_n]],
        "top_couplings": [c.model_dump(mode="json") for c in result.couplings[: top_n * 2]],
        "diffuse_ownership": diffuse,
        "ci_status": result.ci_status.model_dump(mode="json"),
        "provenance": _provenance(result),
    }
    if include_ci:
        overview["flaky_steps"] = [s.model_dump(mode="json") for s in result.flaky_steps]
    return overview


@_tool(open_world=True)
def get_file_forensics(
    file_path: str,
    repo_path: str = ".",
    days: int = 30,
    include_ci: bool = False,
) -> dict[str, Any]:
    """Full forensic record for one file: churn, complexity, authors, coupling, CI failures.

    file_path may be repo-relative or an absolute path inside the repo. Errors
    distinguish a path outside the repo, a path not in the tree, and a path
    with no history in the window. The result has a ``provenance`` object (HEAD
    oid, time, window, shallow-clone flag, cache hit, warnings). Functions are not
    included; call xray_file.

    Set include_ci=True to include CI build-failure counts; slower, needs gh.
    """
    result = _analysis(repo_path, days, include_ci)
    found = _find_file(repo_path, file_path, days, result)
    return {
        **_file_dict(found),
        "ci_status": result.ci_status.model_dump(mode="json"),
        "provenance": _provenance(result),
    }


@_tool(open_world=False)
def get_coupled_files(
    file_path: str,
    repo_path: str = ".",
    days: int = 30,
) -> dict[str, Any]:
    """Files that change together with the given file (hidden dependencies).

    Warn before editing: if you change this file, its coupled files
    historically change too - missing them is a common defect source.
    A partner is listed when rate_to_partner (the share of this file's
    revisions that also changed it) reaches the coupling policy's min_ratio
    and the pair has min_shared_revisions shared revisions. Commits touching
    more than max_changeset_size files and partners deleted at HEAD are
    excluded. The policy comes from the [coupling] table of .bbu.toml.

    Returns {"coupled_files": [...], "provenance": {...}}. file_path may be
    repo-relative or absolute inside the repo; an unknown path raises instead
    of returning an empty list.
    """
    result = _analysis(repo_path, days, include_ci=False)
    found = _find_file(repo_path, file_path, days, result)
    return {
        "coupled_files": [c.model_dump(mode="json") for c in found.coupled_with],
        "provenance": _provenance(result),
    }


@_tool(open_world=False)
def get_ownership(
    file_path: str,
    repo_path: str = ".",
    days: int = 30,
) -> dict[str, Any]:
    """Who owns a file, how concentrated that is, and how recently it was touched.

    Bot commits are ignored for all three numbers below. Authors are
    ``.mailmap``-resolved emails.

    - ``main_author`` and ``main_author_share``: the author with the most
      commits in the window, and their fraction of the file's commits. Read
      the share first. At or above 0.5 the file has an owner even with many
      authors. Below 0.5 with more than 3 authors it is diffuse, a
      coordination risk (``ownership_risk`` is ``diffuse``). ``shared`` means
      more than 3 authors but one holds half or more. ``owned`` means 1 to 3
      human authors. ``unowned`` means zero human authors (bot-only commits).
      ``main_author_share`` is 0.0 when no human touched it.
    - ``last_active``: ISO time of the latest non-bot commit in the window.
      Use it to ask who to consult. A main author whose last commit is old may
      have left. The window bounds it, so a file untouched all window is
      absent.
    - ``author_count`` and ``authors``: the raw spread. ``is_high_risk`` is
      true exactly when ``ownership_risk`` is ``diffuse``.

    file_path may be repo-relative or absolute inside the repo. The result has
    a ``provenance`` object.
    """
    result = _analysis(repo_path, days, include_ci=False)
    f = _find_file(repo_path, file_path, days, result)
    return {
        "path": f.path,
        "authors": f.authors,
        "author_count": f.author_count,
        "main_author": f.main_author,
        "main_author_share": f.main_author_share,
        "last_active": f.last_active.isoformat() if f.last_active else None,
        "ownership_risk": ownership_risk(f).value,
        "is_high_risk": f.is_high_risk,
        "provenance": _provenance(result),
    }


@_tool(open_world=True)
def get_ci_failures(repo_path: str = ".") -> dict[str, Any]:
    """Failed CI runs and implicated files, with most-failing files first.

    Scans workflow runs created in the last 30 days (at most 10 pages of 100).
    Changed paths are correlated with the failed run, not proven causal.
    The result has a ``provenance`` object.
    """
    root = resolve_repo_root(Path(repo_path)).resolve()
    ci = collect_ci_signals(repo_path=root, limit=100, days=30)
    failing = sorted(
        ((path, count) for path, count in ci.file_failures.items() if count > 0),
        key=lambda item: (-item[1], item[0]),
    )
    provenance = build_provenance(root, 30, True, oid=head_oid(root))
    return {
        "status": ci.status.state.value,
        "errors": ci.status.errors,
        "files": [{"path": path, "build_failures": count} for path, count in failing],
        "runs": [run.model_dump(mode="json") for run in ci.failed_runs],
        "provenance": provenance.model_dump(mode="json"),
    }


@_tool(open_world=True)
def get_flaky_steps(repo_path: str = ".") -> dict[str, Any]:
    """CI steps that failed then passed on re-run (unreliable tests/infra).

    Scans workflow runs created in the last 30 days (at most 10 pages of 100).
    The result has a ``provenance`` object.
    """
    root = resolve_repo_root(Path(repo_path)).resolve()
    ci = collect_ci_signals(repo_path=root, limit=100, days=30)
    provenance = build_provenance(root, 30, True, oid=head_oid(root))
    return {
        "status": ci.status.state.value,
        "errors": ci.status.errors,
        "steps": [s.model_dump(mode="json") for s in ci.flaky_steps],
        "provenance": provenance.model_dump(mode="json"),
    }


@_tool(open_world=False)
def xray_file(
    file_path: str,
    repo_path: str = ".",
    days: int = 365,
    revision_cap: int = 200,
    min_coupling: float = 0.3,
) -> dict[str, Any]:
    """Per-function churn for one file (Tornhill's X-Ray).

    Use after get_hotspots: X-Ray a hot file to see which functions drive its
    instability - the highest-scoring functions are the precise refactoring
    and review targets. The coupling list shows function pairs that change
    together (>= min_coupling ratio): edit one, check its partners. Python
    (AST) and JS/TS, Go, Rust, Ruby, Java, Kotlin, C#, Swift, PHP, and Dart
    files receive per-function spans, complexity, and hotspot scores; other
    languages with a git diff driver rank by revisions only; extensions
    without one return no functions and "skipped": "unsupported language".

    file_path may be repo-relative or absolute inside the repo. Always computed
    fresh from git, never cached; the result has a ``provenance`` object.
    """
    _validate_positive("days", days)
    _validate_positive("revision_cap", revision_cap)
    _validate_unit_interval("min_coupling", min_coupling)
    root = resolve_repo_root(Path(repo_path)).resolve()
    rel = relative_to_repo(root, file_path)
    result = _xray_file(
        root,
        rel,
        days=days,
        rev_cap=revision_cap,
        min_coupling=min_coupling,
    )
    if result.revisions_analyzed == 0:
        in_tree = _in_tree(str(root), rel)
        if result.skipped is None or not in_tree:
            raise _no_history(str(root), rel, days, in_tree=in_tree)
    provenance = build_provenance(root, days, False, oid=head_oid(root))
    return {**result.model_dump(mode="json"), "provenance": provenance.model_dump(mode="json")}


@_tool(open_world=True)
def review_change(
    repo_path: str = ".",
    mode: ChangeMode | None = None,
    base_ref: str | None = None,
    profile: str | None = None,
    days: int | None = None,
    min_coupling: float | None = None,
    min_shared_revisions: int | None = None,
    include_ci: bool | None = None,
) -> dict[str, Any]:
    """Review a current change and return at most three evidence-backed actions.

    ``base`` includes branch commits and all local layers from the merge base.
    ``staged`` reads only the index. ``working_tree`` reads unstaged and
    untracked files (the default when both ``mode`` and ``base_ref`` are
    omitted). Passing ``base_ref`` without ``mode`` selects ``base`` mode;
    passing ``base_ref`` together with ``mode="staged"`` or
    ``mode="working_tree"`` raises a ``ToolError``. Review always runs fresh.
    CI stays off unless a selected profile or ``include_ci`` turns it on.
    ``min_coupling`` and ``min_shared_revisions`` override the ``.bbu.toml``
    coupling policy; ``min_coupling`` applies to the share of the changed
    file's revisions that also changed the partner.
    """
    if base_ref is not None and mode in {"staged", "working_tree"}:
        raise ToolError(f"base_ref cannot be used with mode={mode!r}; use mode='base' or omit mode")
    resolved_mode: ChangeMode = (
        mode if mode is not None else ("base" if base_ref is not None else "working_tree")
    )
    result = _run_change_review(
        Path(repo_path),
        ChangeReviewRequest(
            selector=selector_for(resolved_mode, base_ref),
            profile=profile,
            days=days,
            min_coupling=min_coupling,
            min_shared_revisions=min_shared_revisions,
            include_ci=include_ci,
        ),
    )
    return result.model_dump(mode="json")


@_tool(open_world=False)
def doctor(repo_path: str = ".") -> dict[str, Any]:
    """Report local dependencies, repository validity, ``.bbu.toml`` config/profiles, and hook log.

    Use this to discover available review profiles, default profile settings,
    coupling thresholds, or why a hook or tool failed locally. Always runs
    locally with no network calls.
    """
    return diagnose_repo(Path(repo_path)).model_dump(mode="json")


def main() -> None:
    """Entry point for the bbu-mcp console script (stdio transport)."""
    mcp.run()


if __name__ == "__main__":
    main()
