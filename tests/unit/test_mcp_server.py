"""Unit tests for the bbu-mcp server tools."""

import asyncio
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from black_box_unlock import mcp_server
from black_box_unlock.core.exceptions import NotAGitRepoError
from black_box_unlock.core.models import (
    AnalysisResult,
    AnalysisSummary,
    CouplingInfo,
    FailedWorkflowRun,
    FileForensics,
    Provenance,
    SignalState,
    SignalStatus,
)
from black_box_unlock.path_roles import PathRole


def _result() -> AnalysisResult:
    return AnalysisResult(
        repo="demo",
        analyzed_days=30,
        generated_at=datetime(2026, 6, 12),
        files=[
            FileForensics(
                path="src/auth.py",
                path_role=PathRole.source,
                commits=10,
                lines_changed=500,
                complexity=40.0,
                authors=["a@x.com"],
                coupled_with=[
                    CouplingInfo(
                        file="src/token.py",
                        ratio=0.8,
                        shared_revisions=8,
                        file_revisions=10,
                        coupled_file_revisions=10,
                        rate_lower_bound=0.49,
                        recent_shared_commits=["abc1234", "def5678"],
                    )
                ],
                build_failures=2,
                bugfix_commits=3,
            ),
            FileForensics(
                path="src/util.py",
                path_role=PathRole.source,
                commits=2,
                lines_changed=20,
                complexity=5.0,
                authors=["a@x.com"],
                coupled_with=[],
            ),
        ],
        summary=AnalysisSummary(total_files=2, high_risk_ownership=0, coupled_pairs=1),
        ci_status=SignalStatus(state=SignalState.available),
        provenance=Provenance(
            head_oid="a" * 40,
            analysed_at=datetime(2026, 6, 12, tzinfo=timezone.utc),
            days=30,
            include_ci=False,
            shallow_clone=False,
            bbu_version="1.5.2",
        ),
    )


@patch("black_box_unlock.mcp_server._analysis")
class TestMcpTools:
    def test_get_hotspots_returns_top_n_sorted(self, mock_analysis):
        mock_analysis.return_value = _result()

        out = mcp_server.get_hotspots(repo_path=".", days=30, top_n=1)
        hotspots = out["hotspots"]

        assert len(hotspots) == 1
        assert hotspots[0]["path"] == "src/auth.py"
        assert hotspots[0]["hotspot_score"] == 400.0
        assert hotspots[0]["bugfix_commits"] == 3

    def test_get_hotspots_roles_filter_runs_before_top_n(self, mock_analysis):
        result = _result()
        result.files.insert(
            0,
            FileForensics(
                path="tests/test_auth.py",
                path_role=PathRole.test,
                commits=20,
                lines_changed=900,
                complexity=50.0,
                authors=["a@x.com"],
                coupled_with=[],
            ),
        )
        mock_analysis.return_value = result

        source = mcp_server.get_hotspots(repo_path=".", top_n=1, roles=["source"])["hotspots"]
        tests = mcp_server.get_hotspots(repo_path=".", roles=["test"])["hotspots"]
        both = mcp_server.get_hotspots(repo_path=".", roles=["test", "source"])["hotspots"]
        unfiltered = mcp_server.get_hotspots(repo_path=".")["hotspots"]

        assert [f["path"] for f in source] == ["src/auth.py"]
        assert [f["path"] for f in tests] == ["tests/test_auth.py"]
        assert tests[0]["path_role"] == "test"
        assert len(both) == len(unfiltered) == 3

    def test_get_hotspots_unknown_role_raises(self, mock_analysis):
        mock_analysis.return_value = _result()

        with pytest.raises(ToolError, match="Unknown path role"):
            mcp_server.get_hotspots(repo_path=".", roles=["source", "scrips"])

    def test_get_hotspots_empty_roles_raises(self, mock_analysis):
        mock_analysis.return_value = _result()

        with pytest.raises(ToolError, match="roles must not be empty"):
            mcp_server.get_hotspots(repo_path=".", roles=[])

    def test_get_file_forensics_finds_file(self, mock_analysis):
        mock_analysis.return_value = _result()

        info = mcp_server.get_file_forensics("src/auth.py", repo_path=".", days=30)

        assert info["commits"] == 10
        assert info["build_failures"] == 2

    def test_get_file_forensics_unknown_file_raises(self, mock_analysis):
        mock_analysis.return_value = _result()

        with pytest.raises(ToolError, match="nope.py is not in the repository tree"):
            mcp_server.get_file_forensics("nope.py", repo_path=".", days=30)

    def test_get_coupled_files(self, mock_analysis):
        mock_analysis.return_value = _result()

        coupled = mcp_server.get_coupled_files("src/auth.py", repo_path=".", days=30)

        assert coupled["coupled_files"] == [
            {
                "file": "src/token.py",
                "ratio": 0.8,
                "shared_revisions": 8,
                "file_revisions": 10,
                "coupled_file_revisions": 10,
                "rate_lower_bound": 0.49,
                "recent_shared_commits": ["abc1234", "def5678"],
                "rate_to_partner": 0.8,
            }
        ]

    @patch("black_box_unlock.mcp_server.head_oid", return_value="a" * 40)
    @patch("black_box_unlock.mcp_server.collect_ci_signals")
    def test_get_ci_failures_only_nonzero(self, mock_ci, _mock_oid, mock_analysis):
        from black_box_unlock.cicd.models import CIAnalysis

        mock_ci.return_value = CIAnalysis(
            status=SignalStatus(state=SignalState.available),
            file_failures={"src/auth.py": 2, "src/util.py": 0},
        )

        failures = mcp_server.get_ci_failures(repo_path=".")

        mock_analysis.assert_not_called()
        assert failures.pop("provenance")["head_oid"] == "a" * 40
        assert failures == {
            "status": "available",
            "errors": [],
            "files": [{"path": "src/auth.py", "build_failures": 2}],
            "runs": [],
        }

    @patch("black_box_unlock.mcp_server.head_oid", return_value="a" * 40)
    @patch("black_box_unlock.mcp_server.collect_ci_signals")
    def test_get_ci_failures_keeps_actionable_run_details(self, mock_ci, _mock_oid, mock_analysis):
        from black_box_unlock.cicd.models import CIAnalysis

        mock_ci.return_value = CIAnalysis(
            status=SignalStatus(state=SignalState.available),
            file_failures={"src/auth.py": 1},
            failed_runs=[
                FailedWorkflowRun(
                    run_id=42,
                    workflow_name="CI",
                    run_url="https://github.com/example/repo/actions/runs/42",
                    commit_sha="abc123",
                    conclusion="failure",
                    created_at=datetime(2026, 6, 12),
                    implicated_paths=["src/auth.py"],
                )
            ],
        )

        failures = mcp_server.get_ci_failures(repo_path=".")

        mock_analysis.assert_not_called()
        assert failures["runs"][0] == {
            "run_id": 42,
            "workflow_name": "CI",
            "run_url": "https://github.com/example/repo/actions/runs/42",
            "commit_sha": "abc123",
            "conclusion": "failure",
            "created_at": "2026-06-12T00:00:00",
            "implicated_paths": ["src/auth.py"],
            "attribution": "changed_in_failed_commit",
        }

    @patch("black_box_unlock.mcp_server.head_oid", return_value="a" * 40)
    @patch("black_box_unlock.mcp_server.collect_ci_signals")
    def test_get_flaky_steps_reports_signal_status(self, mock_ci, _mock_oid, mock_analysis):
        from black_box_unlock.cicd.models import CIAnalysis

        mock_ci.return_value = CIAnalysis(status=SignalStatus(state=SignalState.available))

        flaky = mcp_server.get_flaky_steps(repo_path=".")

        mock_analysis.assert_not_called()
        assert flaky.pop("provenance")["head_oid"] == "a" * 40
        assert flaky == {
            "status": "available",
            "errors": [],
            "steps": [],
        }

    def test_get_ownership_reports_share_recency_and_risk(self, mock_analysis):
        result = _result()
        result.files[0] = result.files[0].model_copy(
            update={
                "authors": ["a@x.com", "b@x.com", "c@x.com", "d@x.com"],
                "main_author": "a@x.com",
                "main_author_share": 0.25,
                "last_active": datetime(2026, 6, 1, tzinfo=timezone.utc),
            }
        )
        mock_analysis.return_value = result

        info = mcp_server.get_ownership("src/auth.py", repo_path=".", days=30)

        assert info["main_author"] == "a@x.com"
        assert info["main_author_share"] == 0.25
        assert info["last_active"] == "2026-06-01T00:00:00+00:00"
        assert info["ownership_risk"] == "diffuse"

    def test_get_ownership_without_history_has_null_owner_and_owned_risk(self, mock_analysis):
        mock_analysis.return_value = _result()

        info = mcp_server.get_ownership("src/util.py", repo_path=".", days=30)

        assert info["main_author"] is None
        assert info["main_author_share"] == 0.0
        assert info["last_active"] is None
        assert info["ownership_risk"] == "owned"

    def test_get_ownership_unknown_file_raises(self, mock_analysis):
        mock_analysis.return_value = _result()

        with pytest.raises(ToolError, match="nope.py is not in the repository tree"):
            mcp_server.get_ownership("nope.py", repo_path=".", days=30)

    def test_bad_repo_raises_tool_error(self, mock_analysis):
        mock_analysis.side_effect = NotAGitRepoError("Not a git repository: /tmp")

        with pytest.raises(ToolError, match="Not a git repository: /tmp"):
            mcp_server.get_hotspots(repo_path="/tmp", days=1)


class TestAnalysisCache:
    @patch("black_box_unlock.mcp_server.run_analysis")
    def test_same_args_hit_cache(self, mock_run):
        mock_run.return_value = _result()
        mcp_server._cache.clear()

        mcp_server._analysis(".", 30, False)
        mcp_server._analysis(".", 30, False)

        assert mock_run.call_count == 1

    @patch("black_box_unlock.mcp_server.run_analysis")
    def test_different_include_ci_are_separate_cache_entries(self, mock_run):
        mock_run.return_value = _result()
        mcp_server._cache.clear()

        mcp_server._analysis(".", 30, False)
        mcp_server._analysis(".", 30, True)

        assert mock_run.call_count == 2


class TestToolRegistration:
    def test_all_ten_tools_registered_with_annotations_and_output_schema(self):
        tools = asyncio.run(mcp_server.mcp.list_tools())
        by_name = {t.name: t for t in tools}
        assert set(by_name) == {
            "get_hotspots",
            "get_repo_overview",
            "get_file_forensics",
            "get_coupled_files",
            "get_ownership",
            "get_ci_failures",
            "get_flaky_steps",
            "xray_file",
            "review_change",
            "doctor",
        }
        closed_world = {"get_coupled_files", "get_ownership", "xray_file", "doctor"}
        for name, tool in by_name.items():
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is True
            assert tool.annotations.open_world_hint is (name not in closed_world)
            assert tool.output_schema is not None

    def test_server_exposes_package_version(self):
        import json
        import sys

        from black_box_unlock import __version__

        proc = subprocess.Popen(
            [sys.executable, "-m", "black_box_unlock.mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        response = json.loads(proc.stdout.readline())
        proc.stdin.close()
        proc.wait(timeout=5)
        assert response["result"]["serverInfo"]["version"] == __version__


class TestErrorsReachTheClient:
    @patch("black_box_unlock.mcp_server._analysis")
    def test_tool_error_message_is_returned_to_the_caller(self, mock_analysis):
        mock_analysis.side_effect = NotAGitRepoError("Not a git repository: /tmp")

        with pytest.raises(ToolError, match="Not a git repository: /tmp") as raised:
            asyncio.run(
                mcp_server.mcp.call_tool("get_hotspots", {"repo_path": "/tmp"}, context=None)
            )

        # UnexpectedToolError is the crash path: the server hides its message from the client.
        assert not isinstance(raised.value, UnexpectedToolError)


class TestReviewChangeTool:
    def test_review_is_fresh_and_bypasses_analysis_cache(self):
        with patch("black_box_unlock.mcp_server._run_change_review") as mock_review:
            mock_review.return_value.model_dump.return_value = {"kind": "no_changes"}

            mcp_server.review_change(repo_path=".", mode="working_tree")
            mcp_server.review_change(repo_path=".", mode="working_tree")

        assert mock_review.call_count == 2

    def test_profile_and_overrides_reach_the_review_core(self, tmp_path):
        (tmp_path / ".bbu.toml").write_text(
            """
[[path_roles]]
pattern = "app/**/*.vue"
role = "source"

[profiles.release]
days = 180
include_ci = true
""".strip()
            + "\n"
        )
        with patch("black_box_unlock.mcp_server._run_change_review") as mock_review:
            mock_review.return_value.model_dump.return_value = {"kind": "no_changes"}

            mcp_server.review_change(
                repo_path=str(tmp_path),
                profile="release",
                days=30,
            )

        request = mock_review.call_args.args[1]
        assert request.profile == "release"
        assert request.days == 30
        assert request.include_ci is None


class TestXrayFileTool:
    def test_returns_function_churn_json(self):
        from black_box_unlock.core.models import FileXRay, FunctionChurn

        fake = FileXRay(
            path="mod.py",
            days=365,
            revisions_analyzed=2,
            revision_cap_hit=False,
            functions=[
                FunctionChurn(
                    name="alpha",
                    start_line=1,
                    end_line=3,
                    revisions=2,
                    lines_added=4,
                    lines_deleted=1,
                    complexity=2.0,
                )
            ],
        )
        with patch("black_box_unlock.mcp_server._xray_file") as mock_xray:
            mock_xray.return_value = fake
            out = mcp_server.xray_file("mod.py", repo_path=".", days=365)
        assert out["functions"][0]["hotspot_score"] == 4.0
        assert out["provenance"]["days"] == 365
        assert out["provenance"]["cached"] is False

    def test_unmeasurable_complexity_serializes_as_null_with_reason(self):
        from black_box_unlock.core.models import FileXRay, FunctionChurn

        fake = FileXRay(
            path="gen.py",
            days=365,
            revisions_analyzed=1,
            revision_cap_hit=False,
            functions=[
                FunctionChurn(
                    name="f",
                    revisions=1,
                    lines_added=1,
                    lines_deleted=0,
                    complexity=None,
                    score_unavailable_reason="current snapshot could not be parsed",
                )
            ],
        )
        with patch("black_box_unlock.mcp_server._xray_file", return_value=fake):
            out = mcp_server.xray_file("gen.py")
        fn = out["functions"][0]
        assert fn["hotspot_score"] is None
        assert fn["complexity"] is None
        assert fn["score_unavailable_reason"] == "current snapshot could not be parsed"

    def test_bbu_error_becomes_tool_error(self):
        with patch("black_box_unlock.mcp_server._xray_file") as mock_xray:
            mock_xray.side_effect = NotAGitRepoError("not a repo")
            with pytest.raises(ToolError, match="not a repo"):
                mcp_server.xray_file("mod.py")


class TestXrayFileToolCoupling:
    def test_min_coupling_forwarded_and_coupling_serialized(self):
        from black_box_unlock.core.models import FileXRay, FunctionCoupling

        fake = FileXRay(
            path="mod.py",
            days=365,
            revisions_analyzed=3,
            revision_cap_hit=False,
            functions=[],
            coupling=[
                FunctionCoupling(
                    function_a="alpha",
                    function_b="beta",
                    shared_revisions=2,
                    revisions_a=3,
                    revisions_b=2,
                )
            ],
        )
        with patch("black_box_unlock.mcp_server._xray_file") as mock_xray:
            mock_xray.return_value = fake
            out = mcp_server.xray_file("mod.py", min_coupling=0.5)
        assert mock_xray.call_args[1]["min_coupling"] == 0.5
        assert out["coupling"][0]["coupling_ratio"] == 1.0


def _git(repo: Path, *args: str, date: str | None = None) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    if date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _commit(repo: Path, name: str, date: str | None = None) -> None:
    (repo / name).write_text("def f():\n    if True:\n        return 1\n")
    _git(repo, "add", name)
    _git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-m",
        f"add {name}",
        date=date,
    )


@pytest.fixture
def scratch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _commit(repo, "a.py")
    mcp_server._cache.clear()
    return repo


class TestCacheFollowsRepositoryState:
    def test_new_commit_is_reflected(self, scratch):
        before = mcp_server.get_hotspots(repo_path=str(scratch))
        _commit(scratch, "b.py")

        after = mcp_server.get_hotspots(repo_path=str(scratch))

        assert {h["path"] for h in before["hotspots"]} == {"a.py"}
        assert {h["path"] for h in after["hotspots"]} == {"a.py", "b.py"}
        assert after["provenance"]["head_oid"] != before["provenance"]["head_oid"]

    def test_cached_flag_reports_whether_the_call_hit_the_cache(self, scratch):
        first = mcp_server.get_hotspots(repo_path=str(scratch))
        second = mcp_server.get_hotspots(repo_path=str(scratch))

        assert first["provenance"]["cached"] is False
        assert second["provenance"]["cached"] is True
        assert second["provenance"]["analysed_at"] == first["provenance"]["analysed_at"]

    def test_new_hour_bucket_reruns_the_analysis(self, scratch):
        with patch("black_box_unlock.mcp_server._hour_bucket", side_effect=[1, 1, 2]):
            first = mcp_server.get_hotspots(repo_path=str(scratch))
            second = mcp_server.get_hotspots(repo_path=str(scratch))
            third = mcp_server.get_hotspots(repo_path=str(scratch))

        assert [r["provenance"]["cached"] for r in (first, second, third)] == [False, True, False]

    @patch("black_box_unlock.mcp_server.run_analysis")
    def test_cache_is_bounded(self, mock_run, scratch):
        mock_run.return_value = _result()

        for days in range(1, 13):
            mcp_server._analysis(str(scratch), days)

        assert len(mcp_server._cache) == mcp_server._CACHE_SIZE == 8
        mock_run.reset_mock()
        mcp_server._analysis(str(scratch), 12)
        assert mock_run.call_count == 0
        mcp_server._analysis(str(scratch), 1)
        assert mock_run.call_count == 1


class TestAnalysisRequest:
    @patch("black_box_unlock.mcp_server.run_analysis")
    def test_mcp_skips_auto_xray(self, mock_run, scratch):
        mock_run.return_value = _result()

        mcp_server._analysis(str(scratch), 30)

        assert mock_run.call_args.kwargs["xray_top"] == 0


class TestProvenance:
    def test_every_tool_result_carries_provenance(self, scratch):
        calls = [
            mcp_server.get_hotspots(repo_path=str(scratch)),
            mcp_server.get_file_forensics("a.py", repo_path=str(scratch)),
            mcp_server.get_coupled_files("a.py", repo_path=str(scratch)),
            mcp_server.get_ownership("a.py", repo_path=str(scratch)),
            mcp_server.xray_file("a.py", repo_path=str(scratch)),
        ]
        for out in calls:
            prov = out["provenance"]
            assert set(prov) == {
                "head_oid",
                "analysed_at",
                "days",
                "include_ci",
                "shallow_clone",
                "bbu_version",
                "cached",
                "warnings",
            }
            assert len(prov["head_oid"]) == 40
            assert prov["shallow_clone"] is False

    def test_shallow_clone_is_flagged(self, scratch, tmp_path):
        _commit(scratch, "b.py")
        clone = tmp_path / "clone"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"file://{scratch}", str(clone)],
            check=True,
            capture_output=True,
        )

        out = mcp_server.get_hotspots(repo_path=str(clone))

        assert out["provenance"]["shallow_clone"] is True


class TestPathHandling:
    def test_absolute_path_inside_repo_is_normalised(self, scratch):
        rel = mcp_server.get_file_forensics("a.py", repo_path=str(scratch))
        absolute = mcp_server.get_file_forensics(str(scratch / "a.py"), repo_path=str(scratch))

        assert absolute["path"] == rel["path"] == "a.py"

    def test_absolute_path_through_a_symlinked_root_is_accepted(self, scratch, tmp_path):
        alias = tmp_path / "alias"
        alias.symlink_to(scratch, target_is_directory=True)

        result = mcp_server.get_file_forensics(str(alias / "a.py"), repo_path=str(scratch))

        assert result["path"] == "a.py"

    def test_absolute_path_outside_repo_raises(self, scratch, tmp_path):
        outside = tmp_path / "elsewhere.py"
        outside.write_text("x = 1\n")

        for call in (
            lambda: mcp_server.get_file_forensics(str(outside), repo_path=str(scratch)),
            lambda: mcp_server.get_coupled_files(str(outside), repo_path=str(scratch)),
            lambda: mcp_server.xray_file(str(outside), repo_path=str(scratch)),
        ):
            with pytest.raises(ToolError, match="outside the repository"):
                call()

    def test_dotdot_escape_raises(self, scratch):
        with pytest.raises(ToolError, match="outside the repository"):
            mcp_server.get_ownership("../x.py", repo_path=str(scratch))

    def test_nonexistent_path_is_not_in_tree(self, scratch):
        for call in (
            lambda: mcp_server.get_file_forensics("nope.py", repo_path=str(scratch)),
            lambda: mcp_server.get_coupled_files("nope.py", repo_path=str(scratch)),
            lambda: mcp_server.get_ownership("nope.py", repo_path=str(scratch)),
            lambda: mcp_server.xray_file("nope.py", repo_path=str(scratch)),
        ):
            with pytest.raises(ToolError, match="nope.py is not in the repository tree"):
                call()

    def test_existing_path_without_history_in_window(self, scratch):
        _commit(scratch, "old.py", date="2020-01-01T00:00:00Z")
        mcp_server._cache.clear()

        for call in (
            lambda: mcp_server.get_file_forensics("old.py", repo_path=str(scratch), days=30),
            lambda: mcp_server.get_coupled_files("old.py", repo_path=str(scratch), days=30),
            lambda: mcp_server.xray_file("old.py", repo_path=str(scratch), days=30),
        ):
            with pytest.raises(ToolError, match="old.py exists but has no history in the last 30"):
                call()


class TestUnbornAndUntrackedPaths:
    def test_unborn_repository_returns_no_hotspots(self, tmp_path):
        repo = tmp_path / "fresh"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        mcp_server._cache.clear()

        result = mcp_server.get_hotspots(repo_path=str(repo))

        assert result["hotspots"] == []
        assert result["provenance"]["head_oid"] is None

    def test_gitignored_file_is_not_in_tree(self, scratch):
        (scratch / ".gitignore").write_text("ignored.txt\n")
        (scratch / "ignored.txt").write_text("x\n")
        _git(scratch, "add", ".gitignore")
        _git(
            scratch, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "ignore"
        )
        mcp_server._cache.clear()

        with pytest.raises(ToolError, match="not in the repository tree"):
            mcp_server.get_file_forensics("ignored.txt", repo_path=str(scratch))
        with pytest.raises(ToolError, match="not in the repository tree"):
            mcp_server.xray_file("ignored.txt", repo_path=str(scratch))

    def test_directory_path_is_rejected(self, scratch):
        (scratch / "sub").mkdir()
        (scratch / "sub" / "b.py").write_text("y = 1\n")
        _git(scratch, "add", "sub")
        _git(scratch, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "sub")
        mcp_server._cache.clear()

        with pytest.raises(ToolError, match="is a directory"):
            mcp_server.get_file_forensics("sub", repo_path=str(scratch))

    def test_tracked_symlink_keeps_its_own_path(self, scratch):
        (scratch / "link.py").symlink_to("a.py")
        _git(scratch, "add", "link.py")
        _git(scratch, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "link")
        mcp_server._cache.clear()

        info = mcp_server.get_ownership("link.py", repo_path=str(scratch))

        assert info["path"] == "link.py"


class TestXrayNotRequested:
    @patch("black_box_unlock.mcp_server._analysis")
    def test_file_results_say_xray_was_not_requested(self, mock_analysis):
        mock_analysis.return_value = _result()

        info = mcp_server.get_file_forensics("src/auth.py", repo_path=".", days=30)
        hotspot = mcp_server.get_hotspots(repo_path=".")["hotspots"][0]

        assert info["xray_skipped"] == "not requested"
        assert hotspot["xray_skipped"] == "not requested"
        assert "functions" not in info
        assert "xray_failed" not in hotspot
        assert "coupled_with" not in hotspot
        assert hotspot["coupled_count"] == 1


class TestMcpHardeningAndOverview:
    def test_invalid_bounds_raise_tool_error(self):
        for name, args in [
            ("review_change", {"repo_path": ".", "days": 0}),
            ("review_change", {"repo_path": ".", "min_coupling": 1.5}),
            ("get_hotspots", {"repo_path": ".", "top_n": -1}),
            ("get_hotspots", {"repo_path": ".", "days": 0}),
            ("xray_file", {"file_path": "src/black_box_unlock/cli.py", "revision_cap": 0}),
        ]:
            with pytest.raises(ToolError) as raised:
                asyncio.run(mcp_server.mcp.call_tool(name, args, context=None))
            assert not isinstance(raised.value, UnexpectedToolError)

    def test_bbu_toml_edit_invalidates_analysis_cache(self, scratch):
        for i in range(2):
            (scratch / "a.py").write_text(f"a = {i}\n")
            (scratch / "b.py").write_text(f"b = {i}\n")
            _git(scratch, "add", ".")
            _git(
                scratch,
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-m",
                f"pair {i}",
            )
        mcp_server._cache.clear()
        before = mcp_server.get_coupled_files("a.py", repo_path=str(scratch))
        assert len(before["coupled_files"]) == 1

        (scratch / ".bbu.toml").write_text("[coupling]\nmin_shared_revisions = 10\n")
        after = mcp_server.get_coupled_files("a.py", repo_path=str(scratch))

        assert after["coupled_files"] == []
        assert after["provenance"]["cached"] is False

    def test_get_hotspots_works_from_subdirectory(self, scratch):
        sub = scratch / "sub"
        sub.mkdir()
        mcp_server._cache.clear()

        out = mcp_server.get_hotspots(repo_path=str(sub), top_n=5)

        assert out["hotspots"]

    @patch("black_box_unlock.mcp_server._analysis")
    def test_get_repo_overview_returns_compact_summary(self, mock_analysis):
        mock_analysis.return_value = _result()

        out = mcp_server.get_repo_overview(repo_path=".", days=90, top_n=5)

        assert out["repo"] == "demo"
        assert out["summary"]["total_files"] == 2
        assert len(out["hotspots"]) == 2
        assert "coupled_with" not in out["hotspots"][0]
        assert out["hotspots"][0]["coupled_count"] == 1
        assert "provenance" in out


class TestWave1AgentControlHardening:
    def test_concurrent_cached_tool_calls_do_not_race(self):
        import sys

        sys.setswitchinterval(1e-6)
        base = _result()
        mcp_server._cache.clear()

        async def stress():
            with (
                patch("black_box_unlock.mcp_server.run_analysis", return_value=base),
                patch("black_box_unlock.mcp_server.head_oid", return_value="a" * 40),
                patch("black_box_unlock.mcp_server.resolve_repo_root", return_value=Path(".")),
                patch("black_box_unlock.mcp_server.is_shallow", return_value=False),
            ):

                async def worker(i: int) -> None:
                    for k in range(50):
                        await mcp_server.mcp.call_tool(
                            "get_hotspots",
                            {"repo_path": ".", "days": (i + k) % 12 + 1, "top_n": 1},
                            context=None,
                        )

                await asyncio.gather(*(worker(i) for i in range(12)))

        asyncio.run(stress())

    def test_unshallow_and_mailmap_invalidate_analysis_cache(self, scratch, tmp_path):
        _commit(scratch, "b.py")
        clone = tmp_path / "clone"
        subprocess.run(
            ["git", "clone", "--depth", "1", f"file://{scratch}", str(clone)],
            check=True,
            capture_output=True,
        )
        mcp_server._cache.clear()
        before = mcp_server.get_hotspots(repo_path=str(clone), days=30)
        assert before["provenance"]["shallow_clone"] is True

        subprocess.run(
            ["git", "-C", str(clone), "fetch", "--unshallow"], check=True, capture_output=True
        )
        after = mcp_server.get_hotspots(repo_path=str(clone), days=30)
        assert after["provenance"]["shallow_clone"] is False
        assert after["provenance"]["cached"] is False

        (clone / ".mailmap").write_text("Dev <a@x.com> <b@x.com>\n")
        after_mailmap = mcp_server.get_hotspots(repo_path=str(clone), days=30)
        assert after_mailmap["provenance"]["cached"] is False

    @patch("black_box_unlock.mcp_server._analysis")
    def test_hotspots_and_forensics_surface_ci_status(self, mock_analysis):
        mock_analysis.return_value = _result()

        hotspots = mcp_server.get_hotspots(repo_path=".", include_ci=True)
        forensics = mcp_server.get_file_forensics("src/auth.py", repo_path=".", include_ci=True)

        assert hotspots["ci_status"]["state"] == "available"
        assert forensics["ci_status"]["state"] == "available"

    @patch("black_box_unlock.mcp_server._analysis")
    def test_coupled_files_and_ownership_never_invoke_ci(self, mock_analysis):
        import inspect

        mock_analysis.return_value = _result()
        assert "include_ci" not in inspect.signature(mcp_server.get_coupled_files).parameters
        assert "include_ci" not in inspect.signature(mcp_server.get_ownership).parameters

        mcp_server.get_coupled_files("src/auth.py", repo_path=".")
        assert mock_analysis.call_args.kwargs["include_ci"] is False

        mcp_server.get_ownership("src/auth.py", repo_path=".")
        assert mock_analysis.call_args.kwargs["include_ci"] is False

    def test_review_change_base_ref_selects_base_mode_and_rejects_conflict(self, scratch):
        subprocess.run(
            ["git", "-C", str(scratch), "checkout", "-b", "feat"],
            check=True,
            capture_output=True,
        )
        _commit(scratch, "feature.py")

        base_only = mcp_server.review_change(repo_path=str(scratch), base_ref="HEAD~1")
        assert base_only["kind"] == "review"
        assert base_only["provenance"]["kind"] == "base"

        with pytest.raises(ToolError, match="base_ref cannot be used with mode='working_tree'"):
            mcp_server.review_change(repo_path=str(scratch), mode="working_tree", base_ref="HEAD~1")

    def test_doctor_tool_exposes_profiles_and_detects_broken_worktree(self, scratch, tmp_path):
        (scratch / ".bbu.toml").write_text(
            'default_profile = "release"\n\n'
            "[coupling]\nmin_ratio = 0.5\n\n"
            "[profiles.release]\ndays = 180\ninclude_ci = true\n"
        )
        healthy = mcp_server.doctor(repo_path=str(scratch))
        assert healthy["ok"] is True
        assert healthy["config"]["config_path"] == ".bbu.toml"
        assert healthy["config"]["default_profile"] == "release"
        assert healthy["config"]["coupling"]["min_ratio"] == 0.5
        assert healthy["config"]["profile_details"] == {
            "release": {"days": 180, "include_ci": True}
        }

        broken = tmp_path / "broken_wt"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: /nonexistent/worktree\n")
        unhealthy = mcp_server.doctor(repo_path=str(broken))
        assert unhealthy["ok"] is False
        assert unhealthy["checks"]["repository"] is False

        with pytest.raises(ToolError) as raised:
            asyncio.run(
                mcp_server.mcp.call_tool("get_hotspots", {"repo_path": str(broken)}, context=None)
            )
        assert not isinstance(raised.value, UnexpectedToolError)
