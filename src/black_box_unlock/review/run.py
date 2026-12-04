"""Collect a selected change and review it against a fresh analysis."""

from datetime import datetime, timezone
from pathlib import Path

from ..analysis import SHALLOW_CLONE_WARNING, ComplexitySource, run_analysis
from ..core.exceptions import NotAGitRepoError
from ..core.models import SignalStatus
from ..git.changes import (
    BaseProvenance,
    ChangeKind,
    ChangeProvenance,
    ChangeSet,
    StagedChange,
    collect_change_set,
)
from ..git.run import head_oid, head_paths, is_shallow, resolve_repo_root
from .models import ChangeReviewRequest, ChangeReviewResult, NoChanges
from .resolve import resolve_review_settings
from .rules import project_change_review


def _change_renames(change_set: ChangeSet) -> dict[str, str]:
    """Map each rename the change itself makes, which history cannot see yet, to its new path."""
    return {
        change.previous_path: change.path
        for change in change_set.paths
        if change.kind is ChangeKind.renamed and change.previous_path is not None
    }


def _history_end(provenance: ChangeProvenance) -> str | None:
    """End base-mode history at the merge base so the branch is not its own evidence."""
    return provenance.merge_base_oid if isinstance(provenance, BaseProvenance) else None


def _current_repo_paths(
    repo_root: Path,
    change_set: ChangeSet,
    current_paths: frozenset[str],
) -> frozenset[str]:
    """Current non-deleted paths in the repository, tolerating unborn HEAD."""
    rev = _history_end(change_set.provenance) or "HEAD"
    if head_oid(repo_root, rev) is None:
        return current_paths
    gone_paths = frozenset(
        path
        for change in change_set.paths
        for path in (
            (change.path,)
            if change.kind is ChangeKind.deleted
            else (change.previous_path,)
            if change.kind is ChangeKind.renamed and change.previous_path is not None
            else ()
        )
    )
    return (head_paths(repo_root, rev) | current_paths) - gone_paths


def _shallow_warnings(repo_root: Path) -> list[str]:
    try:
        return [SHALLOW_CLONE_WARNING] if is_shallow(repo_root) else []
    except NotAGitRepoError:
        return []


def run_change_review(
    repo_path: Path,
    request: ChangeReviewRequest,
) -> ChangeReviewResult:
    """Collect the selected change and analyze it afresh."""
    try:
        repo_root = resolve_repo_root(repo_path)
    except NotAGitRepoError:
        repo_root = repo_path
    settings = resolve_review_settings(repo_root, request)
    policy = settings.parameters
    change_set = collect_change_set(repo_root, request.selector)
    if not change_set.paths:
        return NoChanges(
            repo=repo_root.resolve().name,
            generated_at=datetime.now(timezone.utc),
            provenance=change_set.provenance,
            parameters=policy,
            warnings=_shallow_warnings(repo_root),
            ci_status=SignalStatus(),
        )
    current_paths = frozenset(
        change.path for change in change_set.paths if change.kind is not ChangeKind.deleted
    )
    complexity_source: ComplexitySource = (
        "index" if isinstance(request.selector, StagedChange) else "working_tree"
    )
    analysis = run_analysis(
        repo_root,
        days=policy.days,
        include_ci=policy.include_ci,
        xray_top=0,
        policy=policy.coupling,
        config=settings.config,
        ensure_paths=current_paths,
        path_aliases=_change_renames(change_set),
        rev=_history_end(change_set.provenance),
        complexity_source=complexity_source,
    )
    return project_change_review(
        change_set,
        analysis,
        policy,
        path_role_rules=settings.config.path_roles,
        warnings=[SHALLOW_CLONE_WARNING] if is_shallow(repo_root) else [],
        repo_paths=_current_repo_paths(repo_root, change_set, current_paths),
    )
