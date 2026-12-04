"""Black Box Unlock CLI - Code forensics commands."""

import json
import statistics
import sys
from enum import Enum
from pathlib import Path

import typer
from loguru import logger
from pydantic import ValidationError
from rich.console import Console

from black_box_unlock import __version__, guard, hooks, validation
from black_box_unlock.analysis import SHALLOW_CLONE_WARNING, export_to_json, run_analysis
from black_box_unlock.config import resolve_coupling_policy
from black_box_unlock.core.exceptions import (
    BlackBoxUnlockError,
    NotAGitRepoError,
    RepositoryPathError,
)
from black_box_unlock.core.logging import configure_logging
from black_box_unlock.doctor import diagnose_repo
from black_box_unlock.git import xray as xray_mod
from black_box_unlock.git.changes import ChangeMode, ChangeSelector, selector_for
from black_box_unlock.git.run import is_shallow, relative_to_repo, resolve_repo_root
from black_box_unlock.review import ChangeReview, ChangeReviewRequest, run_change_review
from black_box_unlock.review.hook import detect_bash_trigger, evaluate_review_hook
from black_box_unlock.visualization.html import generate_html_report

REVIEW_ACTIONS_EXIT_CODE = 3
_VALID_FAIL_ON_KINDS = frozenset(
    {
        "check_coupled_paths",
        "add_or_update_tests",
        "inspect_ci_failures",
        "focus_review",
    }
)
_ACTIONABLE_FAIL_ON_KINDS = frozenset({"check_coupled_paths", "add_or_update_tests"})


def _version_callback(value: bool) -> None:
    if value:
        print(f"Black Box Unlock v{__version__}")
        raise typer.Exit()


def _main_callback(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable verbose output"),
    version: bool | None = typer.Option(
        None, "--version", callback=_version_callback, is_eager=True
    ),
) -> None:
    """Configure logging based on verbose flag."""
    configure_logging(verbose=verbose)


# [1a] CLI App - Typer application with `bbu` command
app = typer.Typer(
    name="bbu",
    help="Black Box Unlock - Code forensics tool. Investigate your codebase like a crime scene.",
    no_args_is_help=True,
    callback=_main_callback,
)
console = Console()
err_console = Console(stderr=True)


def _print_error(message: object) -> None:
    """Write a clean error line to stderr without interpreting Rich markup in message."""
    err_console.print(f"Error: {message}", markup=False, highlight=False)


def _parse_fail_on(values: list[str] | None, *, flag_name: str = "--fail-on") -> frozenset[str]:
    """Parse repeatable or comma-separated action kinds for --fail-on / --block-on."""
    if not values:
        return frozenset()
    selected: set[str] = set()
    invalid: list[str] = []
    for raw in values:
        for item in raw.split(","):
            token = item.strip()
            if not token:
                continue
            if token == "actionable":
                selected.update(_ACTIONABLE_FAIL_ON_KINDS)
            elif token in _VALID_FAIL_ON_KINDS:
                selected.add(token)
            else:
                invalid.append(token)
    if invalid:
        valid = ", ".join([*sorted(_VALID_FAIL_ON_KINDS), "actionable"])
        raise typer.BadParameter(
            f"Unknown {flag_name} action kind(s): {', '.join(invalid)}; valid values: {valid}"
        )
    if not selected:
        raise typer.BadParameter(f"{flag_name} must name at least one action kind")
    return frozenset(selected)


class OutputFormat(str, Enum):
    json = "json"
    html = "html"


def _review_selector(
    base: str | None,
    staged: bool,
    working_tree: bool,
) -> ChangeSelector:
    selected = sum((base is not None, staged, working_tree))
    if selected > 1:
        raise typer.BadParameter("--base, --staged, and --working-tree are mutually exclusive")
    mode: ChangeMode = "base" if base is not None else "staged" if staged else "working_tree"
    return selector_for(mode, base)


def _warn_if_shallow(repo_path: Path) -> None:
    if is_shallow(repo_path):
        logger.warning(SHALLOW_CLONE_WARNING)


def _resolve_repo_or_raw(repo: Path) -> Path:
    try:
        return resolve_repo_root(repo)
    except NotAGitRepoError:
        return repo


@app.command()
def analyze_repo(  # [1a.1] Main analysis command
    days: int = typer.Option(30, min=1, help="Days of git history to analyze"),
    output: OutputFormat = typer.Option(OutputFormat.json, help="Output format: json, html"),
    min_coupling: float | None = typer.Option(
        None, min=0.0, max=1.0, help="Minimum coupling ratio to include (default 0.3)"
    ),
    min_shared_revisions: int | None = typer.Option(
        None, min=1, help="Minimum shared revisions for a coupled pair (default 2)"
    ),
    max_changeset_size: int | None = typer.Option(
        None,
        min=2,
        help="Commits touching more files are bulk and excluded from every signal (default 50)",
    ),
    no_ci: bool = typer.Option(False, "--no-ci", help="Skip CI failure analysis"),
    repo: Path = typer.Option(Path("."), "--repo", help="Path to the git repository to analyze"),
    xray_top: int = typer.Option(
        5, "--xray-top", min=0, help="Auto X-Ray the top N hotspot files (0 disables)"
    ),
) -> None:
    """Analyze repository git history for code forensics.

    Extracts file churn, temporal coupling, and ownership patterns
    from git history. Based on 'Your Code as a Crime Scene' methodology.
    """
    try:
        repo_path = _resolve_repo_or_raw(repo)
        result = run_analysis(
            repo_path,
            days=days,
            include_ci=not no_ci,
            xray_top=xray_top,
            policy=resolve_coupling_policy(
                repo_path,
                min_ratio=min_coupling,
                min_shared_revisions=min_shared_revisions,
                max_changeset_size=max_changeset_size,
            ),
        )
        _warn_if_shallow(repo_path)
    except BlackBoxUnlockError as e:
        _print_error(e)
        raise typer.Exit(code=1) from e

    match output:
        case OutputFormat.json:
            # print() not console.print(): Rich wraps at terminal width, which
            # inserts newlines inside JSON strings longer than ~80 chars
            print(export_to_json(result))
        case OutputFormat.html:
            # Use print() instead of console.print() to avoid Rich markup interpretation
            # Rich would strip [dir], [data-tab=...] etc. as invalid markup tags
            print(generate_html_report(result))


@app.command()
def coupling_guard(
    file: str = typer.Argument(..., help="Repo-relative path of the edited file"),
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
    threshold: float | None = typer.Option(
        None,
        "--threshold",
        min=0.0,
        max=1.0,
        help="Minimum share of FILE's revisions that touched a partner (default 0.3)",
    ),
) -> None:
    """Emit a Claude Code hook warning when the edited file has strong temporal coupling.

    Designed for PostToolUse hooks: prints hook JSON when there is something
    to say, nothing otherwise. Never fails - a guard must not break an edit.
    """
    try:
        repo_root = _resolve_repo_or_raw(repo)
        rel_path = relative_to_repo(repo_root, file)
        warnings = guard.coupling_warnings(
            rel_path, repo_root, resolve_coupling_policy(repo_root, min_ratio=threshold)
        )
    except Exception as e:
        # A guard must never break the edit it observes; degrade to silence — but
        # log so a permanently-failing guard stays diagnosable instead of silently dead.
        logger.warning("coupling guard skipped for {}: {}", file, e)
        raise typer.Exit(code=0) from None
    hooks.print_hook_context(warnings)


@app.command("coupling-guard-hook", hidden=True)
def coupling_guard_hook(
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
) -> None:
    """Parse a Claude PostToolUse payload and emit a quiet coupling warning.

    Failures exit 0 and append one line to the repository's hook log.
    """
    repo_root: Path | None = None
    try:
        parsed = hooks.parse_hook_payload(sys.stdin.read())
        if parsed is None:
            return
        tool_input, payload_cwd = parsed
        raw_path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if not isinstance(raw_path, str) or not raw_path:
            return
        candidate_path = (
            str(Path(payload_cwd) / raw_path)
            if isinstance(payload_cwd, str) and payload_cwd and not Path(raw_path).is_absolute()
            else raw_path
        )
        repo_root = hooks.resolve_hook_repo_root(
            repo, raw_path=candidate_path, payload_cwd=payload_cwd
        )
        rel_path = relative_to_repo(repo_root, candidate_path)
        status = guard.working_tree_status(repo_root)
        lookup_path = status.rename_sources.get(rel_path, rel_path)
        warnings = guard.coupling_warnings(
            lookup_path,
            repo_root,
            exclude_paths=status.modified_paths,
            display_path=rel_path,
            timeout=guard.HOOK_GIT_TIMEOUT_SECONDS,
            head_oid_known=(status.has_head_oid, status.head_oid),
        )
    except (RepositoryPathError, NotAGitRepoError):
        return
    except Exception as error:
        logger.warning("coupling guard hook skipped: {}", error)
        guard.record_hook_failure(repo_root or repo, error, hook_name="coupling-guard-hook")
        return
    hooks.print_hook_context(warnings)


@app.command("review-change-hook", hidden=True)
def review_change_hook(
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
    block_on: list[str] | None = typer.Option(
        None,
        "--block-on",
        help=(
            "Block (exit 2 with stderr summary) when any listed action kind fires "
            "(check_coupled_paths, add_or_update_tests, inspect_ci_failures, "
            "focus_review, or 'actionable'); advisory exit 0 when omitted"
        ),
    ),
) -> None:
    """Parse a Claude PreToolUse Bash payload and surface offline review actions before commit/PR."""
    repo_root: Path | None = None
    try:
        block_kinds = _parse_fail_on(block_on, flag_name="--block-on")
        parsed = hooks.parse_hook_payload(sys.stdin.read())
        if parsed is None:
            return
        tool_input, payload_cwd = parsed
        command = tool_input.get("command")
        if not isinstance(command, str):
            return
        trigger = detect_bash_trigger(command)
        if trigger is None:
            return
        repo_root = hooks.resolve_hook_repo_root(repo, payload_cwd=payload_cwd)
        outcome = evaluate_review_hook(repo_root, command, trigger=trigger, block_kinds=block_kinds)
    except (RepositoryPathError, NotAGitRepoError):
        return
    except Exception as error:
        logger.warning("review change hook skipped: {}", error)
        guard.record_hook_failure(repo_root or repo, error, hook_name="review-change-hook")
        return
    if outcome is None:
        return
    if block_kinds and (block_kinds & set(outcome.triggered_kinds)):
        err_console.print(outcome.summary, markup=False, highlight=False)
        raise typer.Exit(code=2)
    hooks.print_hook_context([outcome.summary], event_name="PreToolUse")


@app.command("review-change")
def review_change_command(
    base: str | None = typer.Option(
        None,
        "--base",
        help="Review branch and local work from this ref's merge base",
    ),
    staged: bool = typer.Option(False, "--staged", help="Review only the index"),
    working_tree: bool = typer.Option(
        False,
        "--working-tree",
        help="Review unstaged and untracked files (the default)",
    ),
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
    profile: str | None = typer.Option(
        None,
        "--profile",
        help="Named review profile from .bbu.toml",
    ),
    days: int | None = typer.Option(
        None,
        "--days",
        min=1,
        help="Override the profile's history window",
    ),
    min_coupling: float | None = typer.Option(
        None,
        "--min-coupling",
        min=0.0,
        max=1.0,
        help="Override the profile's minimum share of a changed file's revisions a partner must have",
    ),
    min_shared_revisions: int | None = typer.Option(
        None,
        "--min-shared-revisions",
        min=1,
        help="Override the profile's support floor",
    ),
    include_ci: bool | None = typer.Option(
        None,
        "--include-ci/--no-include-ci",
        help="Override whether the profile includes GitHub Actions evidence",
    ),
    fail_on: list[str] | None = typer.Option(
        None,
        "--fail-on",
        help=(
            "Exit 3 when any listed action kind fires (check_coupled_paths, "
            "add_or_update_tests, inspect_ci_failures, focus_review, or "
            "'actionable' for check_coupled_paths + add_or_update_tests; "
            "repeatable or comma-separated)"
        ),
    ),
) -> None:
    """Review the selected change and emit at most three evidence-backed actions."""
    fail_on_kinds = _parse_fail_on(fail_on)
    try:
        selector = _review_selector(base, staged, working_tree)
        repo_root = _resolve_repo_or_raw(repo)
        result = run_change_review(
            repo_root,
            ChangeReviewRequest(
                selector=selector,
                profile=profile,
                days=days,
                min_coupling=min_coupling,
                min_shared_revisions=min_shared_revisions,
                include_ci=include_ci,
            ),
        )
        _warn_if_shallow(repo_root)
    except (BlackBoxUnlockError, ValidationError) as error:
        _print_error(error)
        raise typer.Exit(code=1) from error
    if isinstance(result, ChangeReview) and result.omitted_actions:
        logger.warning(
            "{} more action(s) omitted (max_actions={})",
            result.omitted_actions,
            result.parameters.max_actions,
        )
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    if isinstance(result, ChangeReview) and (fail_on_kinds & set(result.all_action_kinds)):
        raise typer.Exit(code=REVIEW_ACTIONS_EXIT_CODE)


@app.command()
def doctor(
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
) -> None:
    """Report whether local review dependencies and configuration are available."""
    report = diagnose_repo(repo)
    print(report.model_dump_json(indent=2))
    if not report.ok:
        raise typer.Exit(code=1)


@app.command()
def validate(
    repos: list[Path] = typer.Option(
        [Path(".")], "--repo", help="Repository to validate (repeatable)"
    ),
    days: int = typer.Option(730, min=1, help="Total days of history (train + test halves)"),
    split: float = typer.Option(0.5, help="Fraction of the window forming the train half"),
    json_output: bool = typer.Option(False, "--json", help="Emit results as JSON"),
) -> None:
    """Validate the hotspot ranking against subsequent bug-fix commits.

    Splits history at a cutoff: files are ranked by hotspot score from the
    older half, then scored against bug-fix commits in the newer half.
    """
    results = []
    for repo in repos:
        try:
            results.append(
                validation.validate_repo(_resolve_repo_or_raw(repo), days=days, split=split)
            )
        except BlackBoxUnlockError as e:
            _print_error(f"{repo}: {e}")
    usable = [r for r in results if not r.insufficient_data]
    if json_output:
        print(json.dumps([r.model_dump(mode="json") for r in results], indent=2))
    else:
        for r in results:
            console.print(validation.render_validation_report(r), soft_wrap=True)
        rhos = [
            r.methods["hotspot"].spearman
            for r in usable
            if r.methods["hotspot"].spearman is not None
        ]
        if len(rhos) > 1:
            console.print(f"median rho={statistics.median(rhos):.2f} across {len(rhos)} repos")
        if results and not usable:
            console.print("no repo met the sample floor")
    if not usable:
        raise typer.Exit(code=1)


@app.command()
def xray(
    file: str = typer.Argument(..., help="Repo-relative path of the file to X-Ray"),
    repo: Path = typer.Option(Path("."), "--repo", help="Repository root"),
    days: int = typer.Option(365, min=1, help="Days of history to analyze"),
    cap: int = typer.Option(200, "--cap", min=1, help="Maximum revisions to analyze"),
    min_coupling: float = typer.Option(
        0.3,
        "--min-coupling",
        min=0.0,
        max=1.0,
        help="Minimum function-pair coupling ratio to report",
    ),
) -> None:
    """Per-function churn for one file (Tornhill's X-Ray).

    Ranks the file's functions by revisions x indentation complexity and
    reports function pairs that change together. JSON to stdout.
    """
    try:
        repo_root = _resolve_repo_or_raw(repo)
        rel_path = relative_to_repo(repo_root, file)
        result = xray_mod.xray_file(
            repo_root, rel_path, days=days, rev_cap=cap, min_coupling=min_coupling
        )
    except BlackBoxUnlockError as e:
        _print_error(e)
        raise typer.Exit(code=1) from e
    print(json.dumps(result.model_dump(mode="json"), indent=2))


@app.command()
def version() -> None:  # [1a.2] Version info command
    """Show version information."""
    _version_callback(True)


if __name__ == "__main__":
    app()
