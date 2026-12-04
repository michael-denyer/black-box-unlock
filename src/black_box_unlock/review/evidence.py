"""Historical facts projected onto the selected paths."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath

from ..core.models import AnalysisResult, FileForensics, PathRole, coupling_info_for
from ..git.changes import ChangeKind, ChangeSet
from ..path_roles import PathRoleRule, classify_path_role
from .models import CIFailureEvidence, CouplingEvidence, FileEvidence, ReviewParameters

_EXT_FAMILIES: dict[str, str] = {
    ".py": "py",
    ".js": "js",
    ".jsx": "js",
    ".ts": "js",
    ".tsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".mts": "js",
    ".cts": "js",
    ".go": "go",
    ".rs": "rs",
    ".rb": "rb",
    ".java": "java",
    ".kt": "kt",
    ".kts": "kt",
    ".scala": "scala",
    ".cs": "cs",
    ".swift": "swift",
    ".php": "php",
    ".dart": "dart",
    ".ex": "ex",
    ".exs": "ex",
}
_SIBLING_TEST_DIRS = frozenset({"__tests__", "test", "tests", "spec", "specs"})
_TEST_CONTAINER_SEGMENTS = frozenset({"test", "tests", "spec", "specs", "__tests__"})
_TEST_SUBDIR_PREFIXES = frozenset(
    {
        "unit",
        "integration",
        "functional",
        "e2e",
        "java",
        "kotlin",
        "scala",
        "python",
        "ruby",
        "rust",
        "go",
        "src",
    }
)
_GENERIC_SOURCE_STEMS = frozenset({"__init__", "__main__", "index", "init", "lib", "mod"})


def empty_forensics(path: str, path_role_rules: tuple[PathRoleRule, ...]) -> FileForensics:
    return FileForensics(
        path=path,
        path_role=classify_path_role(path, path_role_rules).role,
        commits=0,
        lines_changed=0,
        authors=[],
        coupled_with=[],
    )


def file_evidence(
    path: str,
    forensics: FileForensics,
    path_role_rules: tuple[PathRoleRule, ...],
) -> FileEvidence:
    return FileEvidence(
        path=path,
        role=classify_path_role(path, path_role_rules),
        commits=forensics.commits,
        complexity=forensics.complexity,
        bugfix_commits=forensics.bugfix_commits,
        author_count=forensics.author_count,
        main_author_share=forensics.main_author_share,
        build_failures=forensics.build_failures,
    )


def coupling_evidence(
    change_set: ChangeSet,
    analysis: AnalysisResult,
    parameters: ReviewParameters,
    path_role_rules: tuple[PathRoleRule, ...],
) -> list[CouplingEvidence]:
    """Orient each pair from the changed path and keep partners it usually moves with.

    The analysis already applied the support floor and live-partner rule and
    reports every path under its current name. The ratio floor applies to the
    directional rate shared / changed-path revisions.
    """
    selected_paths = {change.path for change in change_set.paths}

    evidence: list[CouplingEvidence] = []
    for coupling in analysis.couplings:
        changed_candidates = [
            path for path in (coupling.file_a, coupling.file_b) if path in selected_paths
        ]
        if not changed_candidates:
            continue
        changed_path, info = max(
            ((path, coupling_info_for(coupling, path)) for path in changed_candidates),
            key=lambda pair: (pair[1].rate_to_partner, pair[1].rate_lower_bound),
        )
        if info.file == changed_path or info.rate_to_partner < parameters.coupling.min_ratio:
            continue
        item = CouplingEvidence(
            changed_path=changed_path,
            changed_path_role=classify_path_role(changed_path, path_role_rules),
            coupled_path=info.file,
            coupled_path_role=classify_path_role(info.file, path_role_rules),
            shared_revisions=info.shared_revisions,
            changed_path_revisions=info.file_revisions,
            coupled_path_revisions=info.coupled_file_revisions,
            coupling_ratio=info.ratio,
            changed_to_coupled_rate=info.rate_to_partner,
            rate_lower_bound=info.rate_lower_bound,
            ratio_lower_bound=coupling.ratio_lower_bound,
            coupled_path_is_changed=info.file in selected_paths,
            recent_shared_commits=list(info.recent_shared_commits),
        )
        evidence.append(item)

    return sorted(
        evidence,
        key=lambda item: (
            -item.rate_lower_bound,
            -item.shared_revisions,
            -item.changed_to_coupled_rate,
            item.changed_path,
            item.coupled_path,
        ),
    )


def ci_failure_evidence(
    analysis: AnalysisResult,
    selected_paths: set[str],
) -> list[CIFailureEvidence]:
    evidence: list[CIFailureEvidence] = []
    for run in analysis.failed_ci_runs:
        matched_paths = sorted(set(run.implicated_paths) & selected_paths)
        if not matched_paths:
            continue
        evidence.append(
            CIFailureEvidence(
                run_id=run.run_id,
                workflow_name=run.workflow_name,
                run_url=run.run_url,
                commit_sha=run.commit_sha,
                conclusion=run.conclusion,
                created_at=run.created_at,
                implicated_changed_paths=matched_paths,
            )
        )
    return sorted(evidence, key=lambda item: (-item.created_at.timestamp(), -item.run_id))


def _ext_family(suffix: str) -> str:
    lowered = suffix.lower()
    return _EXT_FAMILIES.get(lowered, lowered)


def _test_target_stem(path: PurePosixPath) -> str | None:
    """Extract the source file stem named by a conventional test filename, or None."""
    raw_stem = path.stem
    lower_stem = raw_stem.lower()
    for suffix in (".test", ".tests", ".spec"):
        if lower_stem.endswith(suffix):
            target = lower_stem[: -len(suffix)]
            return target or None
    for prefix in ("test_", "spec_"):
        if lower_stem.startswith(prefix):
            target = lower_stem[len(prefix) :]
            return target or None
    for suffix in ("_test", "_tests", "_spec"):
        if lower_stem.endswith(suffix):
            target = lower_stem[: -len(suffix)]
            return target or None
    for suffix in ("Tests", "Test", "Spec"):
        if raw_stem.endswith(suffix) and len(raw_stem) > len(suffix):
            return raw_stem[: -len(suffix)].lower()
    return None


def _mirrored_test_dir(test_dir: tuple[str, ...]) -> tuple[str, ...] | None:
    """Return the package subpath after a test root segment (e.g. tests/unit/core -> ('core',)).

    Returns None when ``test_dir`` contains no test-container segment (so co-located
    tests outside ``tests/``/``spec/`` only match their direct sibling directory).
    """
    rest: tuple[str, ...] | None = None
    for index, segment in enumerate(test_dir):
        if segment in _TEST_CONTAINER_SEGMENTS:
            rest = test_dir[index + 1 :]
    if rest is None:
        return None
    while rest and rest[0] in _TEST_SUBDIR_PREFIXES:
        rest = rest[1:]
    return rest


def _test_matches_source(
    source_dir: tuple[str, ...],
    source_stem: str,
    test_path: str,
    *,
    is_unique_source_stem: bool,
) -> bool:
    test_dir = tuple(part.lower() for part in PurePosixPath(test_path).parts[:-1])
    if test_dir == source_dir:
        return True
    if (
        len(test_dir) == len(source_dir) + 1
        and test_dir[:-1] == source_dir
        and test_dir[-1] in _SIBLING_TEST_DIRS
    ):
        return True

    rel_dir = _mirrored_test_dir(test_dir)
    if rel_dir is None:
        return False
    if rel_dir:
        return len(source_dir) >= len(rel_dir) and source_dir[-len(rel_dir) :] == rel_dir
    return source_stem not in _GENERIC_SOURCE_STEMS and is_unique_source_stem


def related_tests_by_source(
    source_paths: list[str],
    change_set: ChangeSet,
    couplings: list[CouplingEvidence],
    repo_paths: frozenset[str],
    path_role_rules: tuple[PathRoleRule, ...],
) -> dict[str, frozenset[str]]:
    """Map each changed source path to concrete existing test files linked by history or naming."""
    if not source_paths:
        return {}

    source_set = set(source_paths)
    deleted_paths = {
        change.path for change in change_set.paths if change.kind is ChangeKind.deleted
    }
    links: dict[str, set[str]] = defaultdict(set)

    for item in couplings:
        if (
            item.changed_path in source_set
            and item.coupled_path_role.role is PathRole.test
            and item.coupled_path not in deleted_paths
        ):
            links[item.changed_path].add(item.coupled_path)
        if (
            item.coupled_path in source_set
            and item.changed_path_role.role is PathRole.test
            and item.changed_path not in deleted_paths
        ):
            links[item.coupled_path].add(item.changed_path)

    live_paths = repo_paths - deleted_paths
    tests_by_key: dict[tuple[str, str], list[str]] = defaultdict(list)
    source_stem_counts: Counter[tuple[str, str]] = Counter()
    for path in live_paths:
        role = classify_path_role(path, path_role_rules).role
        parsed = PurePosixPath(path)
        family = _ext_family(parsed.suffix)
        if role is PathRole.test:
            target = _test_target_stem(parsed)
            if target is not None:
                tests_by_key[(family, target)].append(path)
        elif role in {PathRole.source, PathRole.migration}:
            source_stem_counts[(family, parsed.stem.lower())] += 1

    for source_path in source_paths:
        parsed = PurePosixPath(source_path)
        key = (_ext_family(parsed.suffix), parsed.stem.lower())
        candidates = tests_by_key.get(key)
        if not candidates:
            continue
        source_dir = tuple(part.lower() for part in parsed.parts[:-1])
        is_unique = source_stem_counts[key] <= 1
        for test_path in candidates:
            if _test_matches_source(
                source_dir,
                key[1],
                test_path,
                is_unique_source_stem=is_unique,
            ):
                links[source_path].add(test_path)

    return {source: frozenset(tests) for source, tests in links.items() if tests}
