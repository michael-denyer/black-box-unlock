"""Tests for the pure change-review decision."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from black_box_unlock.core.exceptions import ConfigurationError
from black_box_unlock.core.models import (
    AnalysisResult,
    AnalysisSummary,
    CouplingPolicy,
    FailedWorkflowRun,
    FileForensics,
    SignalStatus,
    TemporalCoupling,
)
from black_box_unlock.git.changes import (
    ChangedPath,
    ChangeKind,
    ChangeSet,
    WorkingTreeChange,
    WorkingTreeProvenance,
)
from black_box_unlock.path_roles import PathRole, PathRoleRule, classify_path_role
from black_box_unlock.review import (
    ChangeReview,
    ChangeReviewRequest,
    NoChanges,
    ReviewParameters,
    project_change_review,
    run_change_review,
)
from tests.factories import make_provenance


def _change_set(*paths: str) -> ChangeSet:
    return ChangeSet(
        selector=WorkingTreeChange(),
        provenance=WorkingTreeProvenance(
            head_oid="abc123",
            analysed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
        ),
        paths=[ChangedPath(path=path, kind=ChangeKind.modified) for path in paths],
    )


def _analysis() -> AnalysisResult:
    return AnalysisResult(
        repo="demo",
        analyzed_days=90,
        generated_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
        files=[
            FileForensics(
                path="src/a.py",
                path_role=PathRole.source,
                commits=13,
                lines_changed=100,
                complexity=10,
                authors=["a@example.com"],
                coupled_with=[],
                bugfix_commits=2,
            ),
            FileForensics(
                path="tests/test_a.py",
                path_role=PathRole.test,
                commits=13,
                lines_changed=80,
                complexity=5,
                authors=["a@example.com"],
                coupled_with=[],
            ),
        ],
        couplings=[
            TemporalCoupling(
                file_a="src/a.py",
                file_b="tests/test_a.py",
                co_change_count=11,
                commits_a=13,
                commits_b=13,
            )
        ],
        summary=AnalysisSummary(total_files=2, high_risk_ownership=0, coupled_pairs=1),
        ci_status=SignalStatus(),
        provenance=make_provenance(),
    )


def test_no_selected_paths_has_an_explicit_result():
    result = project_change_review(_change_set(), _analysis(), ReviewParameters())

    assert isinstance(result, NoChanges)
    assert result.kind == "no_changes"
    assert result.ci_status.state.value == "disabled"


@patch("black_box_unlock.review.run.collect_change_set")
def test_change_review_request_resolves_public_defaults(mock_collect, tmp_path):
    mock_collect.return_value = _change_set()

    result = run_change_review(
        tmp_path,
        ChangeReviewRequest(selector=WorkingTreeChange()),
    )

    assert isinstance(result, NoChanges)
    assert result.parameters.model_dump() == {
        "days": 90,
        "coupling": {
            "min_ratio": 0.3,
            "min_shared_revisions": 2,
            "max_changeset_size": 50,
            "require_live_partner": True,
        },
        "include_ci": False,
        "max_actions": 3,
        "profile": "default",
        "config_path": None,
    }


@patch("black_box_unlock.review.run.collect_change_set")
def test_request_overrides_win_over_the_named_profile(mock_collect, tmp_path):
    (tmp_path / ".bbu.toml").write_text(
        """
[profiles.release]
days = 180
include_ci = true
""".strip()
        + "\n"
    )
    mock_collect.return_value = _change_set()

    result = run_change_review(
        tmp_path,
        ChangeReviewRequest(
            selector=WorkingTreeChange(),
            profile="release",
            days=30,
            include_ci=False,
        ),
    )

    assert isinstance(result, NoChanges)
    assert result.parameters.days == 30
    assert result.parameters.include_ci is False
    assert result.parameters.profile == "release"
    assert result.parameters.config_path == ".bbu.toml"


@patch("black_box_unlock.review.run.collect_change_set")
def test_coupling_table_then_profile_then_request_set_the_policy(mock_collect, tmp_path):
    (tmp_path / ".bbu.toml").write_text(
        """
[coupling]
min_ratio = 0.6
min_shared_revisions = 4
max_changeset_size = 80

[profiles.release]
min_shared_revisions = 3
""".strip()
        + "\n"
    )
    mock_collect.return_value = _change_set()

    result = run_change_review(
        tmp_path,
        ChangeReviewRequest(selector=WorkingTreeChange(), profile="release", min_coupling=0.4),
    )

    assert result.parameters.coupling == CouplingPolicy(
        min_ratio=0.4,
        min_shared_revisions=3,
        max_changeset_size=80,
    )


def test_editing_a_hub_does_not_recommend_a_leaf_it_once_touched():
    analysis = _analysis()
    analysis.couplings.append(
        TemporalCoupling(
            file_a="src/a.py",
            file_b="src/leaf.py",
            co_change_count=3,
            commits_a=13,
            commits_b=3,
        )
    )

    hub_review = project_change_review(_change_set("src/a.py"), analysis, ReviewParameters())
    leaf_review = project_change_review(_change_set("src/leaf.py"), analysis, ReviewParameters())

    assert isinstance(hub_review, ChangeReview)
    assert isinstance(leaf_review, ChangeReview)
    assert "src/leaf.py" not in {item.coupled_path for item in hub_review.couplings}
    [leaf_evidence] = leaf_review.couplings
    assert (leaf_evidence.coupled_path, leaf_evidence.changed_to_coupled_rate) == ("src/a.py", 1.0)
    assert leaf_review.actions[0].kind == "check_coupled_paths"


def test_unknown_request_profile_lists_available_names(tmp_path):
    (tmp_path / ".bbu.toml").write_text("[profiles.release]\ndays = 180\n")

    with pytest.raises(ConfigurationError, match="available profiles: release"):
        run_change_review(
            tmp_path,
            ChangeReviewRequest(
                selector=WorkingTreeChange(),
                profile="missing",
            ),
        )


def test_missing_repeated_companion_is_the_first_action():
    result = project_change_review(_change_set("src/a.py"), _analysis(), ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert result.actions[0].kind == "check_coupled_paths"
    evidence = result.actions[0].evidence[0]
    assert evidence.coupled_path == "tests/test_a.py"
    assert evidence.shared_revisions == 11
    assert evidence.changed_path_revisions == 13


def test_actions_beyond_max_actions_are_counted_as_omitted():
    analysis = _analysis()
    analysis.failed_ci_runs.append(
        FailedWorkflowRun(
            run_id=7,
            workflow_name="CI",
            run_url="https://github.com/example/repo/actions/runs/7",
            commit_sha="def456",
            conclusion="failure",
            created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
            implicated_paths=["src/a.py"],
        )
    )

    result = project_change_review(
        _change_set("src/a.py"),
        analysis,
        ReviewParameters(include_ci=True, max_actions=3),
    )

    assert isinstance(result, ChangeReview)
    assert [action.kind for action in result.actions] == [
        "check_coupled_paths",
        "add_or_update_tests",
        "inspect_ci_failures",
    ]
    assert result.omitted_actions == 1


def test_changed_companion_is_covered_not_recommended():
    result = project_change_review(
        _change_set("src/a.py", "tests/test_a.py"),
        _analysis(),
        ReviewParameters(),
    )

    assert isinstance(result, ChangeReview)
    assert all(action.kind != "check_coupled_paths" for action in result.actions)
    assert result.couplings[0].coupled_path_is_changed is True


def test_copy_starts_a_new_identity_without_source_coupling():
    change_set = ChangeSet(
        selector=WorkingTreeChange(),
        provenance=WorkingTreeProvenance(
            head_oid="abc123",
            analysed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
        ),
        paths=[
            ChangedPath(
                path="src/copied.py",
                previous_path="src/a.py",
                kind=ChangeKind.copied,
            )
        ],
    )
    analysis = _analysis()
    analysis.failed_ci_runs = [
        FailedWorkflowRun(
            run_id=42,
            workflow_name="CI",
            run_url="https://github.com/example/demo/actions/runs/42",
            commit_sha="deadbeef",
            conclusion="failure",
            created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
            implicated_paths=["src/a.py"],
        )
    ]

    result = project_change_review(
        change_set,
        analysis,
        ReviewParameters(include_ci=True),
    )

    assert isinstance(result, ChangeReview)
    assert result.files[0].evidence.commits == 0
    assert result.files[0].evidence.bugfix_commits == 0
    assert result.files[0].evidence.author_count == 0
    assert result.couplings == []
    assert all(action.kind != "inspect_ci_failures" for action in result.actions)


def test_action_list_is_bounded_to_three():
    analysis = _analysis()
    analysis.couplings.extend(
        TemporalCoupling(
            file_a="src/a.py",
            file_b=f"src/partner_{index}.py",
            co_change_count=5,
            commits_a=13,
            commits_b=6,
        )
        for index in range(6)
    )

    result = project_change_review(_change_set("src/a.py"), analysis, ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert len(result.actions) <= 3


def test_primary_evidence_list_is_bounded():
    analysis = _analysis()
    analysis.couplings.extend(
        TemporalCoupling(
            file_a="src/a.py",
            file_b=f"src/partner_{index}.py",
            co_change_count=5,
            commits_a=13,
            commits_b=6,
        )
        for index in range(25)
    )

    result = project_change_review(_change_set("src/a.py"), analysis, ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert len(result.couplings) == 20


def test_documentation_change_does_not_create_production_actions():
    analysis = _analysis()
    analysis.files.append(
        FileForensics(
            path="docs/guide.md",
            path_role=PathRole.docs,
            commits=9,
            lines_changed=100,
            complexity=4,
            authors=["a@example.com"],
            coupled_with=[],
            bugfix_commits=3,
        )
    )
    analysis.couplings.append(
        TemporalCoupling(
            file_a="docs/guide.md",
            file_b="docs/other.md",
            co_change_count=5,
            commits_a=9,
            commits_b=5,
        )
    )

    result = project_change_review(_change_set("docs/guide.md"), analysis, ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert result.actions == []


def test_project_path_role_overrides_the_builtin_classifier():
    result = project_change_review(
        _change_set("templates/account.tmpl"),
        _analysis(),
        ReviewParameters(),
        path_role_rules=(PathRoleRule(pattern="templates/**", role=PathRole.source),),
    )

    assert isinstance(result, ChangeReview)
    assert result.files[0].evidence.role.model_dump() == {
        "role": PathRole.source,
        "rule": "project:templates/**",
    }
    test_action = next(action for action in result.actions if action.kind == "add_or_update_tests")
    assert test_action.evidence.role_classifier_version == 2


def test_ci_action_keeps_run_details_and_states_attribution_limit():
    analysis = _analysis()
    analysis.failed_ci_runs = [
        FailedWorkflowRun(
            run_id=42,
            workflow_name="CI",
            run_url="https://github.com/example/demo/actions/runs/42",
            commit_sha="deadbeef",
            conclusion="failure",
            created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
            implicated_paths=["src/a.py", "src/unrelated.py"],
        )
    ]

    result = project_change_review(
        _change_set("src/a.py"),
        analysis,
        ReviewParameters(include_ci=True),
    )

    assert isinstance(result, ChangeReview)
    action = next(action for action in result.actions if action.kind == "inspect_ci_failures")
    assert "not proven causal" in action.message
    assert action.evidence[0].model_dump(mode="json") == {
        "run_id": 42,
        "workflow_name": "CI",
        "run_url": "https://github.com/example/demo/actions/runs/42",
        "commit_sha": "deadbeef",
        "conclusion": "failure",
        "created_at": "2026-07-29T00:00:00Z",
        "implicated_changed_paths": ["src/a.py"],
        "attribution": "changed_in_failed_commit",
    }


def test_failed_run_without_a_selected_path_does_not_create_an_action():
    analysis = _analysis()
    analysis.failed_ci_runs = [
        FailedWorkflowRun(
            run_id=42,
            workflow_name="CI",
            run_url="https://github.com/example/demo/actions/runs/42",
            commit_sha="deadbeef",
            conclusion="failure",
            created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
            implicated_paths=["src/unrelated.py"],
        )
    ]

    result = project_change_review(
        _change_set("src/a.py"),
        analysis,
        ReviewParameters(include_ci=True),
    )

    assert isinstance(result, ChangeReview)
    assert all(action.kind != "inspect_ci_failures" for action in result.actions)


def test_ci_evidence_cannot_create_an_action_when_the_signal_is_disabled():
    analysis = _analysis()
    analysis.failed_ci_runs = [
        FailedWorkflowRun(
            run_id=42,
            workflow_name="CI",
            run_url="https://github.com/example/demo/actions/runs/42",
            commit_sha="deadbeef",
            conclusion="failure",
            created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
            implicated_paths=["src/a.py"],
        )
    ]

    result = project_change_review(
        _change_set("src/a.py"),
        analysis,
        ReviewParameters(include_ci=False),
    )

    assert isinstance(result, ChangeReview)
    assert all(action.kind != "inspect_ci_failures" for action in result.actions)


def _shared_file_analysis(path: str, authors: list[str], share: float) -> AnalysisResult:
    analysis = _analysis()
    analysis.files = [
        FileForensics(
            path=path,
            path_role=classify_path_role(path).role,
            commits=20,
            lines_changed=100,
            complexity=5,
            authors=authors,
            main_author=authors[0],
            main_author_share=share,
            coupled_with=[],
        )
    ]
    analysis.couplings = []
    return analysis


def _focus_paths(result) -> list[str]:
    assert isinstance(result, ChangeReview)
    return [
        item.path
        for action in result.actions
        if action.kind == "focus_review"
        for item in action.evidence
    ]


FOUR_AUTHORS = ["a@x.com", "b@x.com", "c@x.com", "d@x.com"]


def test_four_authors_with_one_dominant_do_not_trigger_focus_review():
    analysis = _shared_file_analysis("src/owned.py", FOUR_AUTHORS, 0.9)

    result = project_change_review(_change_set("src/owned.py"), analysis, ReviewParameters())

    assert _focus_paths(result) == []


def test_four_authors_at_exactly_half_do_not_trigger_focus_review():
    analysis = _shared_file_analysis("src/shared.py", FOUR_AUTHORS, 0.5)

    result = project_change_review(_change_set("src/shared.py"), analysis, ReviewParameters())

    assert _focus_paths(result) == []


def test_diffuse_ownership_triggers_focus_review_with_the_share_as_evidence():
    analysis = _shared_file_analysis("src/diffuse.py", FOUR_AUTHORS, 0.3)

    result = project_change_review(_change_set("src/diffuse.py"), analysis, ReviewParameters())

    assert _focus_paths(result) == ["src/diffuse.py"]
    focus = next(a for a in result.actions if a.kind == "focus_review")
    assert focus.evidence[0].main_author_share == 0.3


def test_review_ranks_coupled_paths_by_directional_rate_lower_bound(tmp_path):
    """Stronger directional partners must outrank weaker leaves with smaller denominators."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")

    for i in range(20):
        (repo / "hub.py").write_text(f"x = {i}\n")
        if i < 16:
            (repo / "strong_partner.py").write_text(f"s = {i}\n")
        if i < 6:
            for leaf in ("leaf_1.py", "leaf_2.py", "leaf_3.py"):
                (repo / leaf).write_text(f"l = {i}\n")
        git("add", ".")
        git("commit", "-m", f"commit {i}")
    for i in range(4):
        (repo / "strong_partner.py").write_text(f"solo = {i}\n")
        git("add", ".")
        git("commit", "-m", f"solo {i}")

    (repo / "hub.py").write_text("x = 999\n")
    result = run_change_review(repo, ChangeReviewRequest(selector=WorkingTreeChange()))
    action = next(a for a in result.actions if a.kind == "check_coupled_paths")

    assert action.evidence[0].coupled_path == "strong_partner.py"
    assert action.evidence[0].rate_lower_bound > action.evidence[1].rate_lower_bound


def test_staged_review_reads_complexity_from_git_index(tmp_path):
    """--staged review scores the staged blob, not unstaged working-tree edits."""
    import subprocess

    from black_box_unlock.git.changes import StagedChange

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")
    (repo / "mod.py").write_text("x = 1\n")
    git("add", "mod.py")
    git("commit", "-m", "init")

    (repo / "mod.py").write_text("def f():\n    if True:\n        if True:\n            return 1\n")
    git("add", "mod.py")
    (repo / "mod.py").write_text("x = 2\n")

    result = run_change_review(repo, ChangeReviewRequest(selector=StagedChange()))

    assert result.files[0].evidence.complexity == 6.0


def test_coupling_evidence_carries_recent_shared_commit_shas():
    analysis = _analysis()
    analysis.couplings[0] = analysis.couplings[0].model_copy(
        update={"recent_shared_commits": ["sha-newest", "sha-older"]}
    )

    result = project_change_review(_change_set("src/a.py"), analysis, ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert result.couplings[0].recent_shared_commits == ["sha-newest", "sha-older"]
    action = next(a for a in result.actions if a.kind == "check_coupled_paths")
    assert action.evidence[0].recent_shared_commits == ["sha-newest", "sha-older"]


def test_unrelated_test_change_does_not_suppress_source_with_untouched_coupled_test():
    analysis = _analysis()
    analysis.files.extend(
        [
            FileForensics(
                path="src/b.py",
                path_role=PathRole.source,
                commits=5,
                lines_changed=40,
                complexity=4,
                authors=["a@example.com"],
                coupled_with=[],
            ),
            FileForensics(
                path="tests/test_b.py",
                path_role=PathRole.test,
                commits=5,
                lines_changed=40,
                complexity=2,
                authors=["a@example.com"],
                coupled_with=[],
            ),
        ]
    )

    result = project_change_review(
        _change_set("src/a.py", "src/b.py", "tests/test_b.py"),
        analysis,
        ReviewParameters(),
    )

    assert isinstance(result, ChangeReview)
    test_action = next(a for a in result.actions if a.kind == "add_or_update_tests")
    assert test_action.evidence.source_paths == ["src/a.py"]
    assert test_action.evidence.changed_test_paths == ["tests/test_b.py"]
    assert test_action.evidence.related_test_paths == ["tests/test_a.py"]


def test_integration_test_change_does_not_flag_source_without_known_dedicated_test():
    analysis = _analysis()
    analysis.couplings = []

    result = project_change_review(
        _change_set("src/pricing_helper.py", "tests/e2e/test_checkout.py"),
        analysis,
        ReviewParameters(),
        repo_paths=frozenset(
            {
                "src/pricing_helper.py",
                "tests/e2e/test_checkout.py",
            }
        ),
    )

    assert isinstance(result, ChangeReview)
    assert all(a.kind != "add_or_update_tests" for a in result.actions)


def test_mirrored_test_dirs_disambiguate_same_stem_modules():
    analysis = _analysis()
    analysis.couplings = []
    repo_paths = frozenset(
        {
            "src/pkg/core/models.py",
            "src/pkg/review/models.py",
            "tests/unit/core/test_models.py",
            "tests/unit/test_review.py",
        }
    )

    review_edit = project_change_review(
        _change_set("src/pkg/review/models.py", "tests/unit/test_review.py"),
        analysis,
        ReviewParameters(),
        repo_paths=repo_paths,
    )
    core_edit = project_change_review(
        _change_set("src/pkg/core/models.py", "tests/unit/test_review.py"),
        analysis,
        ReviewParameters(),
        repo_paths=repo_paths,
    )

    assert isinstance(review_edit, ChangeReview)
    assert all(a.kind != "add_or_update_tests" for a in review_edit.actions)

    assert isinstance(core_edit, ChangeReview)
    test_action = next(a for a in core_edit.actions if a.kind == "add_or_update_tests")
    assert test_action.evidence.source_paths == ["src/pkg/core/models.py"]
    assert test_action.evidence.related_test_paths == ["tests/unit/core/test_models.py"]


def test_colocated_sibling_tests_match_generic_and_multilang_stems():
    analysis = _analysis()
    analysis.couplings = []
    repo_paths = frozenset(
        {
            "src/auth/index.ts",
            "src/auth/index.test.ts",
            "pkg/pay/charge.go",
            "pkg/pay/charge_test.go",
            "tests/test_other.py",
        }
    )

    result = project_change_review(
        _change_set("src/auth/index.ts", "pkg/pay/charge.go", "tests/test_other.py"),
        analysis,
        ReviewParameters(),
        repo_paths=repo_paths,
    )

    assert isinstance(result, ChangeReview)
    test_action = next(a for a in result.actions if a.kind == "add_or_update_tests")
    assert test_action.evidence.source_paths == ["pkg/pay/charge.go", "src/auth/index.ts"]
    assert test_action.evidence.related_test_paths == [
        "pkg/pay/charge_test.go",
        "src/auth/index.test.ts",
    ]


def test_updating_one_of_multiple_related_tests_covers_the_source_file():
    analysis = _analysis()
    analysis.couplings = []
    repo_paths = frozenset(
        {
            "src/billing.py",
            "tests/unit/test_billing.py",
            "tests/integration/test_billing.py",
        }
    )

    result = project_change_review(
        _change_set("src/billing.py", "tests/unit/test_billing.py"),
        analysis,
        ReviewParameters(),
        repo_paths=repo_paths,
    )

    assert isinstance(result, ChangeReview)
    assert all(a.kind != "add_or_update_tests" for a in result.actions)


def test_deleted_related_test_is_not_suggested_as_missing():
    analysis = _analysis()
    change_set = ChangeSet(
        selector=WorkingTreeChange(),
        provenance=WorkingTreeProvenance(
            head_oid="abc123",
            analysed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
        ),
        paths=[
            ChangedPath(path="src/a.py", kind=ChangeKind.modified),
            ChangedPath(path="tests/test_a.py", kind=ChangeKind.deleted),
            ChangedPath(path="tests/test_other.py", kind=ChangeKind.modified),
        ],
    )

    result = project_change_review(change_set, analysis, ReviewParameters())

    assert isinstance(result, ChangeReview)
    assert all(a.kind != "add_or_update_tests" for a in result.actions)


def test_run_change_review_surfaces_commit_shas_and_per_file_test_gap(tmp_path):
    """End-to-end review surfaces real shared SHAs and catches an untouched sibling test."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "dev@example.com")
    git("config", "user.name", "Dev")

    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    billing_shas: list[str] = []
    for i in range(4):
        (repo / "src" / "auth.py").write_text(f"AUTH = {i}\n")
        (repo / "tests" / "test_auth.py").write_text(f"assert {i} == {i}\n")
        git("add", "src/auth.py", "tests/test_auth.py")
        git("commit", "-m", f"update auth {i}")

        (repo / "src" / "billing.py").write_text(f"BILL = {i}\n")
        (repo / "tests" / "test_billing.py").write_text(f"assert {i} == {i}\n")
        git("add", "src/billing.py", "tests/test_billing.py")
        git("commit", "-m", f"update billing {i}")
        billing_shas.append(git("rev-parse", "HEAD"))

    # Edit auth + test_auth AND billing (forgetting test_billing)
    (repo / "src" / "auth.py").write_text("AUTH = 99\n")
    (repo / "tests" / "test_auth.py").write_text("assert 99 == 99\n")
    (repo / "src" / "billing.py").write_text("BILL = 99\n")

    result = run_change_review(repo, ChangeReviewRequest(selector=WorkingTreeChange()))

    assert isinstance(result, ChangeReview)
    coupling = next(
        c
        for c in result.couplings
        if c.changed_path == "src/billing.py" and c.coupled_path == "tests/test_billing.py"
    )
    assert coupling.recent_shared_commits == list(reversed(billing_shas[-3:]))

    test_action = next(a for a in result.actions if a.kind == "add_or_update_tests")
    assert test_action.evidence.source_paths == ["src/billing.py"]
    assert test_action.evidence.changed_test_paths == ["tests/test_auth.py"]
    assert test_action.evidence.related_test_paths == ["tests/test_billing.py"]


def test_changed_coupling_orientation_is_independent_of_alphabetical_order(tmp_path):
    """Editing both sides of a coupling must not flip policy when test dir sorts before src."""
    import subprocess

    def run_for(test_dir: str):
        repo = tmp_path / f"repo_{test_dir}"
        repo.mkdir()

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

        git("init", "-b", "main")
        git("config", "user.email", "dev@example.com")
        git("config", "user.name", "Dev")
        (repo / "src").mkdir()
        (repo / test_dir).mkdir()
        (repo / "tests").mkdir()
        (repo / "tests" / "test_widget.py").write_text("assert True\n")
        for i in range(8):
            (repo / test_dir / "test_suite.py").write_text(f"assert {i} == {i}\n")
            git("add", ".")
            git("commit", "-m", f"suite {i}")
        for i in range(2):
            (repo / "src" / "widget.py").write_text(f"v = {i}\n")
            (repo / test_dir / "test_suite.py").write_text(f"assert {i + 10} == {i + 10}\n")
            git("add", ".")
            git("commit", "-m", f"widget {i}")
        (repo / "src" / "widget.py").write_text("v = 99\n")
        (repo / test_dir / "test_suite.py").write_text("assert 99 == 99\n")
        return run_change_review(repo, ChangeReviewRequest(selector=WorkingTreeChange()))

    res_a = run_for("a_tests")
    res_z = run_for("z_tests")

    assert isinstance(res_a, ChangeReview)
    assert isinstance(res_z, ChangeReview)
    assert len(res_a.couplings) == len(res_z.couplings) == 1
    assert res_a.actions == res_z.actions == []


def test_profiles_default_table_applies_without_explicit_default_profile(tmp_path):
    (tmp_path / ".bbu.toml").write_text("[profiles.default]\ndays = 180\nmax_actions = 1\n")

    with patch("black_box_unlock.review.run.collect_change_set", return_value=_change_set()):
        result = run_change_review(tmp_path, ChangeReviewRequest(selector=WorkingTreeChange()))

    assert isinstance(result, NoChanges)
    assert result.parameters.profile == "default"
    assert result.parameters.days == 180
    assert result.parameters.max_actions == 1


def test_no_changes_in_shallow_clone_carries_shallow_warning(tmp_path):
    import subprocess

    origin = tmp_path / "origin"
    origin.mkdir()
    for cmd in (
        ["init", "-b", "main"],
        ["config", "user.email", "dev@example.com"],
        ["config", "user.name", "Dev"],
    ):
        subprocess.run(["git", "-C", str(origin), *cmd], check=True, capture_output=True)
    for i in range(2):
        (origin / "a.py").write_text(f"x = {i}\n")
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(origin), "commit", "-m", f"c{i}"], check=True, capture_output=True
        )
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{origin}", str(shallow)],
        check=True,
        capture_output=True,
    )

    result = run_change_review(shallow, ChangeReviewRequest(selector=WorkingTreeChange()))

    assert isinstance(result, NoChanges)
    assert any("shallow clone" in warning for warning in result.warnings)


def test_non_container_test_dir_does_not_false_match_unrelated_subdir():
    analysis = _analysis()
    analysis.couplings = []
    repo_paths = frozenset(
        {
            "pkg_a/foo_test.py",
            "pkg_b/pkg_a/foo.py",
            "tests/test_other.py",
        }
    )

    result = project_change_review(
        _change_set("pkg_b/pkg_a/foo.py", "tests/test_other.py"),
        analysis,
        ReviewParameters(),
        repo_paths=repo_paths,
    )

    assert isinstance(result, ChangeReview)
    assert all(a.kind != "add_or_update_tests" for a in result.actions)


def test_explicit_default_profile_round_trips_without_toml_table(tmp_path):
    with patch("black_box_unlock.review.run.collect_change_set", return_value=_change_set()):
        result = run_change_review(
            tmp_path,
            ChangeReviewRequest(selector=WorkingTreeChange(), profile="default"),
        )

    assert isinstance(result, NoChanges)
    assert result.parameters.profile == "default"
    assert result.repo == tmp_path.resolve().name


def test_no_changes_resolves_dot_path_to_real_repo_name(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    with patch("black_box_unlock.review.run.collect_change_set", return_value=_change_set()):
        result = run_change_review(Path("."), ChangeReviewRequest(selector=WorkingTreeChange()))

    assert isinstance(result, NoChanges)
    assert result.repo == tmp_path.resolve().name
