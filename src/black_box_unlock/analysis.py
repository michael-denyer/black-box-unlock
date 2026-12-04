"""Repository analysis combining git forensics."""

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from loguru import logger

from . import __version__
from .cicd.github_actions import collect_ci_signals
from .cicd.models import CIAnalysis
from .complexity import indentation_complexity, indentation_complexity_text
from .config import ProjectConfig, load_project_config
from .core.models import (
    AnalysisParameters,
    AnalysisResult,
    AnalysisSummary,
    CouplingPolicy,
    FileForensics,
    Provenance,
    SignalState,
    SignalStatus,
)
from .git.churn import parse_history_entries
from .git.coupling import analyze_temporal_coupling, couplings_by_file
from .git.defects import bugfix_counts
from .git.history import load_history_window
from .git.ownership import parse_ownership_from_history
from .git.run import head_oid, is_shallow, read_git_blobs
from .git.xray import xray_file
from .path_roles import classify_path_role

ComplexitySource = Literal["tree", "index", "working_tree"]


def _canonicalize_ci_paths(
    ci_analysis: CIAnalysis,
    path_aliases: dict[str, str],
) -> CIAnalysis:
    """Apply the same renamed-path identity to optional CI evidence."""
    if not path_aliases:
        return ci_analysis

    failed_runs = [
        run.model_copy(
            update={
                "implicated_paths": sorted(
                    {path_aliases.get(path, path) for path in run.implicated_paths}
                )
            }
        )
        for run in ci_analysis.failed_runs
    ]
    file_failures: Counter[str] = Counter()
    for run in failed_runs:
        file_failures.update(run.implicated_paths)
    return ci_analysis.model_copy(
        update={
            "file_failures": dict(file_failures),
            "failed_runs": failed_runs,
        }
    )


SHALLOW_CLONE_WARNING = "history is truncated: shallow clone; counts are lower bounds"


def build_provenance(
    repo_path: Path,
    days: int,
    include_ci: bool,
    *,
    oid: str | None,
    analysed_at: datetime | None = None,
) -> Provenance:
    """Describe the repository state an analysis reads (oid is its HEAD)."""
    shallow = is_shallow(repo_path)
    return Provenance(
        head_oid=oid,
        analysed_at=analysed_at or datetime.now(timezone.utc),
        days=days,
        include_ci=include_ci,
        shallow_clone=shallow,
        bbu_version=__version__,
        warnings=[SHALLOW_CLONE_WARNING] if shallow else [],
    )


def _ci_signals(repo_path: Path, days: int, aliases: dict[str, str]) -> CIAnalysis:
    """Collect CI evidence for the window and record it under current paths."""
    ci_analysis = _canonicalize_ci_paths(
        collect_ci_signals(repo_path=repo_path, limit=100, days=days), aliases
    )
    for error in ci_analysis.status.errors:
        logger.warning("CI data degraded: {}", error)
    return ci_analysis


_XRAY_PRIORITY_ROLES = frozenset({"source", "migration"})


def _xray_top_hotspots(
    repo_path: Path,
    files: list[FileForensics],
    top: int,
    days: int,
    *,
    rev: str | None = None,
    live_paths: frozenset[str] | None = None,
) -> int:
    """Attach per-function churn to the top code hotspots in place; return how many were X-Rayed.

    Prioritizes source and migration files so test suites do not crowd out code
    hotspots. Files not selected for auto X-Ray record ``xray_skipped="not requested"``
    so empty ``functions`` is never ambiguous.
    """
    if top <= 0:
        for f in files:
            f.xray_skipped = "not requested"
        return 0
    prioritized = [f for f in files if f.path_role.value in _XRAY_PRIORITY_ROLES]
    remainder = [f for f in files if f.path_role.value not in _XRAY_PRIORITY_ROLES]
    selected = [*prioritized, *remainder][:top]
    selected_ids = {id(f) for f in selected}
    for f in files:
        if id(f) not in selected_ids:
            f.xray_skipped = "not requested"

    xrayed = 0
    for f in selected:
        if rev is not None:
            if live_paths is not None and f.path not in live_paths:
                f.xray_skipped = f"file absent at {rev}"
                continue
        elif not (repo_path / f.path).exists():
            f.xray_skipped = "file absent from working tree"
            continue
        try:
            xray = (
                xray_file(repo_path, f.path, days=days)
                if rev is None
                else xray_file(repo_path, f.path, days=days, rev=rev)
            )
            f.functions = xray.functions
            f.xray_skipped = xray.skipped
            if xray.skipped is None:
                xrayed += 1
        except Exception as e:
            f.xray_failed = True
            logger.warning("X-Ray failed for {}: {}", f.path, e)
    return xrayed


def _complexity_by_path(
    repo_path: Path,
    all_paths: set[str],
    *,
    rev: str | None,
    ensure_paths: frozenset[str],
    complexity_source: ComplexitySource,
) -> dict[str, float]:
    """Score each path's complexity from git objects (default/index) or working tree."""
    if not (repo_path / ".git").exists():
        return {path: indentation_complexity(repo_path / path) for path in all_paths}

    if complexity_source == "index":
        blobs = read_git_blobs(repo_path, "", sorted(all_paths))
        return {
            path: indentation_complexity_text(Path(path), blobs[path]) if path in blobs else 0.0
            for path in all_paths
        }

    if complexity_source == "working_tree":
        tree_paths = sorted(all_paths - ensure_paths)
        blobs = read_git_blobs(repo_path, rev or "HEAD", tree_paths) if tree_paths else {}
        scores: dict[str, float] = {}
        for path in all_paths:
            if path in ensure_paths:
                scores[path] = indentation_complexity(repo_path / path)
            elif path in blobs:
                scores[path] = indentation_complexity_text(Path(path), blobs[path])
            else:
                scores[path] = 0.0
        return scores

    blobs = read_git_blobs(repo_path, rev or "HEAD", sorted(all_paths))
    return {
        path: indentation_complexity_text(Path(path), blobs[path]) if path in blobs else 0.0
        for path in all_paths
    }


def run_analysis(  # [2a] Main analysis pipeline
    repo_path: Path,
    days: int = 30,
    include_ci: bool = True,
    xray_top: int = 5,
    *,
    policy: CouplingPolicy | None = None,
    config: ProjectConfig | None = None,
    ensure_paths: frozenset[str] = frozenset(),
    path_aliases: dict[str, str] | None = None,
    rev: str | None = None,
    complexity_source: ComplexitySource = "tree",
) -> AnalysisResult:
    """Run complete forensic analysis on a repository.

    Every path is the file's name at ``rev``: history recorded under an older
    name within the window follows git's rename detection to the current
    path, and ``FileForensics.renamed_from`` lists the older names. Complexity
    is measured from current file contents, so files deleted within the window
    score 0 and drop from the hotspot ranking.

    Bulk commits (more than ``policy.max_changeset_size`` files) are excluded
    from churn, ownership, defects, and coupling. Auto X-Ray reads each file's
    own history and keeps them. A file's ``coupled_with`` lists a partner only
    when the share of the file's revisions that touched it reaches
    ``policy.min_ratio``. With ``policy.require_live_partner``, pairs whose
    side is absent from the tree at ``rev`` (and not in ensure_paths) are
    dropped, so a base-mode review still sees partners of a file the branch
    deletes.

    Args:
        repo_path: Path to git repository.
        days: Number of days of history to analyze.
        include_ci: Whether to include CI/CD build failure data.
        xray_top: Auto X-Ray the top N hotspot files (0 disables).
        policy: Coupling and bulk-commit policy; None uses ``config``.
        config: Project configuration; None reads ``.bbu.toml``.
        ensure_paths: Current paths to include even when they have no history.
        path_aliases: Renames git history cannot see yet (a reviewed change's
            own), mapping a path at ``rev`` to its new path. Applied on top of
            the renames history already follows.
        rev: Last revision whose history is analyzed (HEAD when None).

    Returns:
        AnalysisResult with file forensics, summary, and the provenance of the
        repository state it read.
    """
    config = config if config is not None else load_project_config(repo_path)
    policy = policy if policy is not None else config.coupling
    window = load_history_window(
        repo_path, days, policy, rev=rev, aliases=path_aliases, ensure_paths=ensure_paths
    )

    ci_analysis = CIAnalysis(
        status=SignalStatus(state=SignalState.disabled),
    )
    if include_ci:
        ci_analysis = _ci_signals(repo_path, days, window.aliases)

    # Parse individual analyses
    churn_list = parse_history_entries(window.commits)
    ownership_list = parse_ownership_from_history(window.commits)
    coupling_analysis = analyze_temporal_coupling(window.commits, policy, window.live_paths)
    coupling_list = coupling_analysis.couplings
    defect_counts = bugfix_counts(window.commits)

    # Index by path for joining
    churn_by_path = {c.path: c for c in churn_list}
    ownership_by_path = {o.path: o for o in ownership_list}

    coupling_by_file = couplings_by_file(coupling_list, min_rate=policy.min_ratio)

    # All unique paths
    all_paths = (
        set(churn_by_path.keys())
        | set(ownership_by_path.keys())
        | set(ci_analysis.file_failures.keys())
        | set(ensure_paths)
    )

    complexities = _complexity_by_path(
        repo_path,
        all_paths,
        rev=rev,
        ensure_paths=ensure_paths,
        complexity_source=complexity_source,
    )

    # Build FileForensics for each file
    files: list[FileForensics] = []
    for path in all_paths:
        churn = churn_by_path.get(path)
        ownership = ownership_by_path.get(path)

        files.append(
            FileForensics(
                path=path,
                path_role=classify_path_role(path, config.path_roles).role,
                commits=churn.commits if churn else 0,
                lines_changed=churn.total_lines_changed if churn else 0,
                complexity=complexities.get(path, 0.0),
                authors=ownership.authors if ownership else [],
                main_author=ownership.main_author if ownership else None,
                main_author_share=ownership.main_author_share if ownership else 0.0,
                last_active=ownership.last_active if ownership else None,
                coupled_with=coupling_by_file.get(path, []),
                build_failures=ci_analysis.file_failures.get(path, 0),
                bugfix_commits=defect_counts.get(path, 0),
                renamed_from=window.renamed_from.get(path, []),
            )
        )

    # Hotspot score descending; path breaks ties so output is reproducible
    files.sort(key=lambda f: (-f.hotspot_score, f.path))

    xrayed = _xray_top_hotspots(
        repo_path, files, xray_top, days, rev=rev, live_paths=window.live_paths
    )

    # Compute summary
    high_risk_count = sum(1 for f in files if f.is_high_risk)
    coupled_pairs = len(coupling_list)

    repo_name = repo_path.resolve().name
    generated_at = datetime.now(timezone.utc)

    logger.info("Analyzed {} files over {} days", len(files), days)

    return AnalysisResult(
        repo=repo_name,
        analyzed_days=days,
        generated_at=generated_at,
        files=files,
        couplings=coupling_list,
        parameters=AnalysisParameters(
            coupling=policy,
            include_ci=include_ci,
            xray_top=xray_top,
        ),
        ci_status=ci_analysis.status,
        failed_ci_runs=ci_analysis.failed_runs,
        flaky_steps=ci_analysis.flaky_steps,
        summary=AnalysisSummary(
            total_files=len(files),
            high_risk_ownership=high_risk_count,
            coupled_pairs=coupled_pairs,
            xrayed_files=xrayed,
            ignored_large_changesets=window.ignored_bulk_commits,
            dropped_deleted_partners=coupling_analysis.dropped_deleted_partners,
        ),
        provenance=build_provenance(
            repo_path,
            days,
            include_ci,
            oid=head_oid(repo_path, rev or "HEAD"),
            analysed_at=generated_at,
        ),
    )


def export_to_json(result: AnalysisResult) -> str:  # [2b] Serialize result to JSON
    """Export analysis result to JSON string.

    Computed properties (hotspot_score, author_count, is_high_risk) are
    automatically included via Pydantic's @computed_field decorator.

    Args:
        result: The analysis result to export.

    Returns:
        JSON string representation.
    """
    return json.dumps(result.model_dump(mode="json"), indent=2)
