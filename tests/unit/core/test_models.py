"""Tests for core data models."""

from datetime import datetime

import pytest

from black_box_unlock.core.models import (
    FailedWorkflowRun,
    FileChurn,
    FileForensics,
    TemporalCoupling,
    coupling_info_for,
    wilson_lower_bound,
)
from black_box_unlock.path_roles import PathRole


class TestFailedWorkflowRun:
    def test_keeps_the_actionable_attribution_contract(self):
        run = FailedWorkflowRun(
            run_id=42,
            workflow_name="CI",
            run_url="https://github.com/example/repo/actions/runs/42",
            commit_sha="abc123",
            conclusion="timed_out",
            created_at=datetime(2026, 7, 30),
            implicated_paths=["src/main.py"],
        )

        assert run.model_dump(mode="json") == {
            "run_id": 42,
            "workflow_name": "CI",
            "run_url": "https://github.com/example/repo/actions/runs/42",
            "commit_sha": "abc123",
            "conclusion": "timed_out",
            "created_at": "2026-07-30T00:00:00",
            "implicated_paths": ["src/main.py"],
            "attribution": "changed_in_failed_commit",
        }

    def test_rejects_a_non_failure_conclusion(self):
        with pytest.raises(ValueError):
            FailedWorkflowRun(
                run_id=42,
                workflow_name="CI",
                run_url="https://github.com/example/repo/actions/runs/42",
                commit_sha="abc123",
                conclusion="success",
                created_at=datetime(2026, 7, 30),
            )


class TestCouplingEvidence:
    def test_repeated_evidence_has_a_stronger_lower_bound_than_one_off(self):
        assert wilson_lower_bound(11, 13) > wilson_lower_bound(1, 1)

    def test_display_projection_preserves_oriented_raw_counts(self):
        coupling = TemporalCoupling(
            file_a="src/a.py",
            file_b="tests/test_a.py",
            co_change_count=11,
            commits_a=13,
            commits_b=12,
            recent_shared_commits=["sha-3", "sha-2", "sha-1"],
        )

        info = coupling_info_for(coupling, "tests/test_a.py")

        assert info.file == "src/a.py"
        assert info.shared_revisions == 11
        assert info.file_revisions == 12
        assert info.coupled_file_revisions == 13
        assert info.rate_lower_bound == wilson_lower_bound(11, 12)
        assert info.recent_shared_commits == ["sha-3", "sha-2", "sha-1"]

    def test_rejects_impossible_coupling_counts(self):
        with pytest.raises(ValueError, match="co-change count exceeds"):
            TemporalCoupling(
                file_a="a.py",
                file_b="b.py",
                co_change_count=3,
                commits_a=2,
                commits_b=4,
            )


class TestFileChurn:
    """Tests for FileChurn model."""

    def test_creates_valid_file_churn(self):
        """FileChurn accepts valid data."""
        churn = FileChurn(
            path="src/main.py",
            commits=10,
            lines_added=100,
            lines_deleted=50,
        )

        assert churn.path == "src/main.py"
        assert churn.commits == 10
        assert churn.lines_added == 100
        assert churn.lines_deleted == 50

    def test_total_lines_changed(self):
        """total_lines_changed returns sum of added and deleted."""
        churn = FileChurn(
            path="src/main.py",
            commits=5,
            lines_added=100,
            lines_deleted=30,
        )

        assert churn.total_lines_changed == 130

    def test_rejects_negative_commits(self):
        """FileChurn rejects negative commit count."""
        with pytest.raises(ValueError):
            FileChurn(
                path="src/main.py",
                commits=-1,
                lines_added=100,
                lines_deleted=50,
            )

    def test_rejects_empty_path(self):
        """FileChurn rejects empty path."""
        with pytest.raises(ValueError):
            FileChurn(
                path="",
                commits=10,
                lines_added=100,
                lines_deleted=50,
            )


class TestFileForensicsBuildFailures:
    """Tests for build_failures field in FileForensics."""

    def test_build_failures_defaults_to_zero(self):
        """build_failures defaults to 0."""
        forensics = FileForensics(
            path="src/main.py",
            path_role=PathRole.source,
            commits=5,
            lines_changed=100,
            authors=["alice"],
            coupled_with=[],
        )
        assert forensics.build_failures == 0

    def test_build_failures_can_be_set(self):
        """build_failures can be set to a value."""
        forensics = FileForensics(
            path="src/main.py",
            path_role=PathRole.source,
            commits=5,
            lines_changed=100,
            authors=["alice"],
            coupled_with=[],
            build_failures=3,
        )
        assert forensics.build_failures == 3

    def test_rejects_negative_build_failures(self):
        """build_failures rejects negative values."""
        with pytest.raises(ValueError):
            FileForensics(
                path="src/main.py",
                path_role=PathRole.source,
                commits=5,
                lines_changed=100,
                authors=["alice"],
                coupled_with=[],
                build_failures=-1,
            )


class TestFunctionChurn:
    def test_hotspot_score_is_revisions_times_complexity(self):
        from black_box_unlock.core.models import FunctionChurn

        f = FunctionChurn(
            name="f",
            start_line=1,
            end_line=5,
            revisions=3,
            lines_added=10,
            lines_deleted=2,
            complexity=4.0,
        )
        assert f.hotspot_score == 12.0

    def test_header_only_defaults(self):
        from black_box_unlock.core.models import FunctionChurn

        f = FunctionChurn(name="parse", revisions=2, lines_added=5, lines_deleted=1)
        assert f.start_line == 0 and f.end_line == 0
        assert f.complexity == 0.0 and f.hotspot_score == 0.0


class TestFileXRay:
    def test_serializes_with_computed_score(self):
        from black_box_unlock.core.models import FileXRay, FunctionChurn

        xr = FileXRay(
            path="a.py",
            days=365,
            revisions_analyzed=4,
            revision_cap_hit=False,
            functions=[FunctionChurn(name="f", revisions=1, lines_added=1, lines_deleted=0)],
        )
        dumped = xr.model_dump(mode="json")
        assert dumped["functions"][0]["hotspot_score"] == 0.0


class TestFileForensicsFunctions:
    def test_functions_default_empty(self):
        from black_box_unlock.core.models import FileForensics

        f = FileForensics(
            path="a.py",
            path_role=PathRole.source,
            commits=1,
            lines_changed=1,
            authors=[],
            coupled_with=[],
        )
        assert f.functions == []


class TestTornhillRatio:
    def test_divides_shared_by_min_count(self):
        from black_box_unlock.core.models import tornhill_ratio

        assert tornhill_ratio(4, 10, 5) == 0.8

    def test_zero_min_count_gives_zero(self):
        from black_box_unlock.core.models import tornhill_ratio

        assert tornhill_ratio(0, 0, 5) == 0.0


class TestFlakyStepStatsInvariant:
    """The shared base enforces 0 <= flaky_count <= failures <= total_attempts."""

    def _fields(self, **overrides):
        from datetime import timezone

        base = {
            "job_name": "test (3.11)",
            "step_name": "Run tests",
            "first_seen": datetime(2026, 6, 1, tzinfo=timezone.utc),
            "last_seen": datetime(2026, 6, 2, tzinfo=timezone.utc),
            "runs": 2,
            "flaky_runs": 1,
            "total_attempts": 3,
            "failures": 2,
            "flaky_count": 1,
        }
        base.update(overrides)
        return base

    def test_accepts_consistent_counts(self):
        from black_box_unlock.core.models import FlakyStepStats

        stats = FlakyStepStats(**self._fields())
        assert stats.flaky_count == 1

    def test_rejects_flaky_count_above_failures(self):
        from black_box_unlock.core.models import FlakyStepStats

        with pytest.raises(ValueError):
            FlakyStepStats(**self._fields(flaky_count=3, failures=2))

    def test_rejects_failures_above_total_attempts(self):
        from black_box_unlock.core.models import FlakyStepStats

        with pytest.raises(ValueError):
            FlakyStepStats(**self._fields(failures=5, total_attempts=3))

    def test_rejects_flaky_runs_above_runs(self):
        from black_box_unlock.core.models import FlakyStepStats

        with pytest.raises(ValueError):
            FlakyStepStats(**self._fields(flaky_runs=3, runs=2))

    def test_flaky_rate_is_flaky_runs_over_runs(self):
        from black_box_unlock.core.models import FlakyStepStats

        stats = FlakyStepStats(**self._fields(runs=4, flaky_runs=1, total_attempts=9, failures=3))
        assert stats.flaky_rate == 0.25

    def test_rejects_negative_flaky_count(self):
        from black_box_unlock.core.models import FlakyStepStats

        with pytest.raises(ValueError):
            FlakyStepStats(**self._fields(flaky_count=-1))

    def test_has_no_nondeterministic_is_active_field(self):
        from black_box_unlock.core.models import FlakyStepStats

        stats = FlakyStepStats(**self._fields())
        assert "is_active" not in stats.model_dump(mode="json")


class TestFunctionCoupling:
    def test_ratio_uses_min_revisions(self):
        from black_box_unlock.core.models import FunctionCoupling

        c = FunctionCoupling(
            function_a="alpha",
            function_b="beta",
            shared_revisions=3,
            revisions_a=4,
            revisions_b=6,
        )
        assert c.coupling_ratio == 0.75

    def test_zero_min_revisions_gives_zero_ratio(self):
        from black_box_unlock.core.models import FunctionCoupling

        c = FunctionCoupling(
            function_a="a", function_b="b", shared_revisions=0, revisions_a=0, revisions_b=5
        )
        assert c.coupling_ratio == 0.0

    def test_rejects_shared_revisions_exceeding_either_function(self):
        from black_box_unlock.core.models import FunctionCoupling

        with pytest.raises(ValueError, match="shared_revisions"):
            FunctionCoupling(
                function_a="a", function_b="b", shared_revisions=5, revisions_a=1, revisions_b=10
            )

    def test_filexray_coupling_defaults_empty(self):
        from black_box_unlock.core.models import FileXRay

        xr = FileXRay(
            path="a.py", days=365, revisions_analyzed=1, revision_cap_hit=False, functions=[]
        )
        assert xr.coupling == []


class TestCouplingInfoConfidence:
    def test_lower_bound_describes_the_oriented_rate(self):
        from black_box_unlock.core.models import (
            TemporalCoupling,
            coupling_info_for,
            wilson_lower_bound,
        )

        pair = TemporalCoupling(
            file_a="hub.py", file_b="leaf.py", co_change_count=4, commits_a=10, commits_b=4
        )

        hub = coupling_info_for(pair, "hub.py")
        leaf = coupling_info_for(pair, "leaf.py")

        assert hub.rate_lower_bound == wilson_lower_bound(4, 10)
        assert hub.rate_lower_bound < hub.rate_to_partner
        assert leaf.rate_lower_bound == wilson_lower_bound(4, 4)


class TestIsHighRiskFollowsTheShare:
    def test_dominant_author_among_four_is_not_high_risk(self):
        from black_box_unlock.core.models import FileForensics

        four = ["a", "b", "c", "d"]
        base = {
            "path_role": PathRole.source,
            "commits": 10,
            "lines_changed": 100,
            "complexity": 1.0,
            "coupled_with": [],
        }
        assert (
            FileForensics(path="a.py", authors=four, main_author_share=0.7, **base).is_high_risk
            is False
        )
        assert (
            FileForensics(path="b.py", authors=four, main_author_share=0.3, **base).is_high_risk
            is True
        )
