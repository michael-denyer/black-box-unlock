"""Tests for typed CI input and result models."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from black_box_unlock.cicd.models import CIAnalysis, WorkflowJob, WorkflowRun
from black_box_unlock.core.models import SignalState, SignalStatus


class TestWorkflowRun:
    def test_failure_conclusions(self):
        common = {
            "run_id": 123,
            "workflow_name": "CI",
            "run_url": "https://github.com/example/repo/actions/runs/123",
            "commit_sha": "abc123",
            "created_at": datetime(2026, 1, 26, tzinfo=timezone.utc),
        }

        assert WorkflowRun(**common, conclusion="failure").failure_conclusion == "failure"
        assert WorkflowRun(**common, conclusion="timed_out").failure_conclusion == "timed_out"
        assert WorkflowRun(**common, conclusion="success").failure_conclusion is None

    def test_attempt_must_be_positive(self):
        with pytest.raises(ValidationError):
            WorkflowRun(
                run_id=123,
                workflow_name="CI",
                run_url="https://github.com/example/repo/actions/runs/123",
                commit_sha="abc123",
                conclusion="success",
                created_at=datetime(2026, 1, 26, tzinfo=timezone.utc),
                run_attempt=0,
            )

    @pytest.mark.parametrize("bad_sha", ["--all", "-p", "abc def", "abc\n123", "abc\x00123"])
    def test_commit_sha_rejects_option_injection_and_whitespace(self, bad_sha):
        with pytest.raises(ValidationError):
            WorkflowRun(
                run_id=123,
                workflow_name="CI",
                run_url="https://github.com/example/repo/actions/runs/123",
                commit_sha=bad_sha,
                conclusion="failure",
                created_at=datetime(2026, 1, 26, tzinfo=timezone.utc),
            )


class TestWorkflowJob:
    def test_parses_nested_step_timestamps(self):
        job = WorkflowJob.model_validate(
            {
                "name": "test (3.11)",
                "run_attempt": 2,
                "steps": [
                    {
                        "name": "Run tests",
                        "conclusion": "success",
                        "completed_at": "2026-06-02T10:00:00Z",
                    }
                ],
            }
        )

        assert job.run_attempt == 2
        assert job.steps[0].completed_at == datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)


class TestCIAnalysis:
    def test_empty_available_result_is_distinct_from_disabled(self):
        result = CIAnalysis(status=SignalStatus(state=SignalState.available))

        assert result.status.state is SignalState.available
        assert result.file_failures == {}
        assert result.flaky_steps == []
