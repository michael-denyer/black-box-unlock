"""The bounded action policy: pure rules over the facts of one review."""

from collections.abc import Callable
from dataclasses import dataclass

from ..core.models import AnalysisResult
from ..git.changes import ChangeKind, ChangeSet
from ..git.ownership import OwnershipRisk, ownership_risk
from ..path_roles import PathRole, PathRoleRule
from .evidence import (
    ci_failure_evidence,
    coupling_evidence,
    file_evidence,
    related_tests_by_source,
)
from .models import (
    MAX_REVIEW_COUPLINGS,
    AddOrUpdateTestsAction,
    ChangedFileReview,
    ChangeReview,
    ChangeReviewResult,
    CheckCoupledPathsAction,
    CIFailureEvidence,
    CouplingEvidence,
    FocusFileEvidence,
    FocusReviewAction,
    InspectCIFailuresAction,
    NoChanges,
    ReviewAction,
    ReviewParameters,
    TestGapEvidence,
)

ACTIONABLE_ROLES = frozenset({PathRole.source, PathRole.migration, PathRole.config})


@dataclass(frozen=True)
class ReviewFacts:
    """Everything a rule may read: the selected change, its joined files and couplings, the analysis, and the policy."""

    change_set: ChangeSet
    files: list[ChangedFileReview]
    couplings: list[CouplingEvidence]
    analysis: AnalysisResult
    parameters: ReviewParameters
    changed_sources: tuple[str, ...]
    related_tests: dict[str, frozenset[str]]
    ci_failures: list[CIFailureEvidence]


def check_coupled_paths(facts: ReviewFacts) -> ReviewAction | None:
    missing = [
        item
        for item in facts.couplings
        if not item.coupled_path_is_changed and item.changed_path_role.role in ACTIONABLE_ROLES
    ]
    if not missing:
        return None
    return CheckCoupledPathsAction(
        message="Check whether historically coupled paths need the same change.",
        evidence=missing[:3],
    )


def add_or_update_tests(facts: ReviewFacts) -> ReviewAction | None:
    source_paths = list(facts.changed_sources)
    if not source_paths:
        return None
    test_paths = sorted(
        file.change.path
        for file in facts.files
        if file.evidence.role.role is PathRole.test and file.change.kind is not ChangeKind.deleted
    )
    if not test_paths:
        related = sorted(
            {test for source in source_paths for test in facts.related_tests.get(source, ())}
        )
        return AddOrUpdateTestsAction(
            message="Confirm the changed source behavior is covered by tests.",
            evidence=TestGapEvidence(
                source_paths=source_paths,
                changed_test_paths=test_paths,
                related_test_paths=related,
            ),
        )

    changed_tests = set(test_paths)
    uncovered_sources: list[str] = []
    untouched_related: set[str] = set()
    for source in source_paths:
        candidates = facts.related_tests.get(source)
        if not candidates or (candidates & changed_tests):
            continue
        uncovered_sources.append(source)
        untouched_related.update(candidates)

    if not uncovered_sources:
        return None
    return AddOrUpdateTestsAction(
        message="Confirm whether changed source files need updates to their related tests.",
        evidence=TestGapEvidence(
            source_paths=uncovered_sources,
            changed_test_paths=test_paths,
            related_test_paths=sorted(untouched_related),
        ),
    )


def inspect_ci_failures(facts: ReviewFacts) -> ReviewAction | None:
    if not facts.parameters.include_ci or not facts.ci_failures:
        return None
    return InspectCIFailuresAction(
        message=(
            "Inspect failed workflow runs containing changed paths. "
            "The paths are implicated by the failed commit, not proven causal."
        ),
        evidence=facts.ci_failures[:3],
    )


def focus_review(facts: ReviewFacts) -> ReviewAction | None:
    focus = [
        FocusFileEvidence(
            path=file.change.path,
            bugfix_commits=file.evidence.bugfix_commits,
            author_count=file.evidence.author_count,
            main_author_share=file.evidence.main_author_share,
            commits=file.evidence.commits,
            complexity=file.evidence.complexity,
        )
        for file in facts.files
        if file.evidence.role.role in ACTIONABLE_ROLES
        and (
            file.evidence.bugfix_commits > 0
            or ownership_risk(file.evidence) is OwnershipRisk.diffuse
        )
    ]
    focus.sort(
        key=lambda item: (
            -item.bugfix_commits,
            -item.author_count,
            -item.commits,
            -item.complexity,
            item.path,
        )
    )
    if not focus:
        return None
    return FocusReviewAction(
        message="Focus review on changed files with defect or ownership history.",
        evidence=focus[:3],
    )


RULES: tuple[Callable[[ReviewFacts], ReviewAction | None], ...] = (
    check_coupled_paths,
    add_or_update_tests,
    inspect_ci_failures,
    focus_review,
)
"""Rules run in this order; the first ``max_actions`` results are kept."""


def project_change_review(
    change_set: ChangeSet,
    analysis: AnalysisResult,
    parameters: ReviewParameters,
    path_role_rules: tuple[PathRoleRule, ...] = (),
    warnings: list[str] | None = None,
    repo_paths: frozenset[str] | None = None,
) -> ChangeReviewResult:
    """Purely join selected paths, repository facts, and bounded action policy."""
    if not change_set.paths:
        return NoChanges(
            repo=analysis.repo,
            generated_at=analysis.generated_at,
            provenance=change_set.provenance,
            parameters=parameters,
            warnings=warnings or [],
            ci_status=analysis.ci_status,
        )

    by_path = {file.path: file for file in analysis.files}
    files = [
        ChangedFileReview(
            change=change,
            evidence=file_evidence(
                change.path,
                by_path.get(change.path),
                path_role_rules,
            ),
        )
        for change in change_set.paths
    ]
    couplings = coupling_evidence(change_set, analysis, parameters, path_role_rules)
    known_paths = (
        repo_paths
        if repo_paths is not None
        else frozenset(
            {file.path for file in analysis.files}
            | {change.path for change in change_set.paths if change.kind is not ChangeKind.deleted}
        )
    )
    changed_sources = tuple(
        sorted(
            file.change.path
            for file in files
            if file.evidence.role.role in {PathRole.source, PathRole.migration}
            and file.change.kind is not ChangeKind.deleted
        )
    )
    selected_paths = {change.path for change in change_set.paths}
    facts = ReviewFacts(
        change_set=change_set,
        files=files,
        couplings=couplings,
        analysis=analysis,
        parameters=parameters,
        changed_sources=changed_sources,
        related_tests=related_tests_by_source(
            list(changed_sources),
            change_set,
            couplings,
            known_paths,
            path_role_rules,
        ),
        ci_failures=(
            ci_failure_evidence(analysis, selected_paths) if parameters.include_ci else []
        ),
    )
    actions = [action for rule in RULES if (action := rule(facts)) is not None]
    kept_actions = actions[: parameters.max_actions]
    omitted_actions = actions[parameters.max_actions :]
    return ChangeReview(
        repo=analysis.repo,
        generated_at=analysis.generated_at,
        provenance=change_set.provenance,
        parameters=parameters,
        files=facts.files,
        couplings=facts.couplings[:MAX_REVIEW_COUPLINGS],
        actions=kept_actions,
        omitted_actions=len(omitted_actions),
        omitted_action_kinds=[action.kind for action in omitted_actions],
        warnings=warnings or [],
        ci_status=analysis.ci_status,
    )
