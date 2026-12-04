"""Unit tests for Claude Code hook CLI commands and hook logging."""

import json
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from black_box_unlock.cli import app
from black_box_unlock.doctor import DoctorReport, diagnose_repo
from tests.factories import git_run, init_git_repo, make_coupled_repo

runner = CliRunner()


def _hook_payload(path: Path) -> str:
    return json.dumps({"tool_input": {"file_path": str(path)}})


class TestCouplingGuardHookCommand:
    def test_reads_claude_payload_without_jq(self, tmp_path):
        repo = init_git_repo(tmp_path / "repo")
        edited = repo / "src" / "a.py"
        edited.parent.mkdir()
        edited.write_text("x = 1\n")
        payload = json.dumps({"tool_input": {"file_path": str(edited)}})

        with patch("black_box_unlock.guard.coupling_warnings") as mock_warnings:
            mock_warnings.return_value = ["check the companion"]
            result = runner.invoke(
                app,
                ["coupling-guard-hook", "--repo", str(repo)],
                input=payload,
            )

        assert result.exit_code == 0
        assert json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        mock_warnings.assert_called_once_with(
            "src/a.py",
            repo.resolve(),
            exclude_paths=frozenset({"src/a.py"}),
            display_path="src/a.py",
            timeout=10.0,
            head_oid_known=(True, None),
        )

    def test_subdirectory_resolves_the_repository_root(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        (repo / "sub").mkdir()

        result = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo / "sub")],
            input=_hook_payload(repo / "a.py"),
        )

        assert result.exit_code == 0
        assert "b.py" in json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_unexpected_error_exits_zero_and_appends_to_the_hook_log(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")

        with patch(
            "black_box_unlock.guard.coupling_warnings",
            side_effect=[RuntimeError("first boom"), RuntimeError("second boom")],
        ):
            results = [
                runner.invoke(
                    app,
                    ["coupling-guard-hook", "--repo", str(repo)],
                    input=_hook_payload(repo / "a.py"),
                )
                for _ in range(2)
            ]

        assert [result.exit_code for result in results] == [0, 0]
        lines = (repo / ".git" / "bbu" / "hook.log").read_text().splitlines()
        assert len(lines) == 2
        assert "[coupling-guard-hook] RuntimeError: first boom" in lines[0]
        assert "[coupling-guard-hook] RuntimeError: second boom" in lines[1]

    def test_hook_declaration_keeps_stderr_visible(self, repo_root):
        hooks = json.loads((repo_root / "hooks" / "hooks.json").read_text())
        command = hooks["hooks"]["PostToolUse"][0]["hooks"][0]["command"]

        assert "2>/dev/null" not in command
        assert command.endswith("|| true")

    def test_hooks_declaration_has_no_jq_dependency(self, repo_root):
        hooks = (repo_root / "hooks" / "hooks.json").read_text()

        assert "jq" not in hooks
        assert "coupling-guard-hook" in hooks


class TestCouplingGuardHookOutsideRepo:
    def test_edit_outside_the_repository_is_not_a_failure(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        outside = tmp_path / "outside.py"
        outside.write_text("x = 1\n")

        result = runner.invoke(
            app, ["coupling-guard-hook", "--repo", str(repo)], input=_hook_payload(outside)
        )

        assert result.exit_code == 0
        assert result.stdout == ""
        assert not (repo / ".git" / "bbu" / "hook.log").exists()

    def test_hook_resolves_repo_from_parent_workspace_and_linked_worktree(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        repo = make_coupled_repo(ws / "repo")
        wt = repo / ".claude" / "worktrees" / "feat"
        git_run(repo, "worktree", "add", str(wt), "-b", "feat")

        from_parent = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(ws)],
            input=_hook_payload(repo / "a.py"),
        )
        assert from_parent.exit_code == 0
        assert "b.py" in json.loads(from_parent.stdout)["hookSpecificOutput"]["additionalContext"]

        from_main_to_wt = runner.invoke(
            app,
            ["coupling-guard-hook"],
            input=_hook_payload(wt / "a.py"),
        )
        assert from_main_to_wt.exit_code == 0
        assert (
            "b.py" in json.loads(from_main_to_wt.stdout)["hookSpecificOutput"]["additionalContext"]
        )

    def test_hook_suppresses_already_modified_partner(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        (repo / "a.py").write_text("changed a\n")
        (repo / "b.py").write_text("changed b\n")

        result = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo)],
            input=_hook_payload(repo / "b.py"),
        )

        assert result.exit_code == 0
        assert result.stdout == ""

    def test_doctor_and_cli_paths_work_from_subdirectory(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        sub = repo / "sub"
        sub.mkdir()

        report = diagnose_repo(sub)
        assert isinstance(report, DoctorReport)
        assert report.ok is True
        assert report.checks.repository is True

        doc = json.loads(runner.invoke(app, ["doctor", "--repo", str(sub)]).stdout)
        assert doc["ok"] is True
        assert doc["checks"]["repository"] is True

        guard_dot = runner.invoke(app, ["coupling-guard", "./a.py", "--repo", str(repo)])
        assert guard_dot.exit_code == 0
        assert "b.py" in guard_dot.stdout

        empty_base = runner.invoke(app, ["review-change", "--repo", str(repo), "--base", ""])
        assert empty_base.exit_code == 1
        assert empty_base.stdout == ""
        assert "Error:" in empty_base.stderr


class TestWave3Hooks:
    def test_coupling_guard_hook_handles_notebook_edit_null_input_and_relative_cwd(self, tmp_path):
        repo = init_git_repo(tmp_path / "repo")
        (repo / "sub").mkdir()
        for i in ("1", "2"):
            (repo / "a.py").write_text(f"root = {i}\n")
            (repo / "root_partner.py").write_text(f"rp = {i}\n")
            git_run(repo, "add", "a.py", "root_partner.py")
            git_run(repo, "commit", "-m", f"root {i}")
            (repo / "sub" / "a.py").write_text(f"sub = {i}\n")
            (repo / "sub" / "sub_partner.py").write_text(f"sp = {i}\n")
            git_run(repo, "add", "sub/a.py", "sub/sub_partner.py")
            git_run(repo, "commit", "-m", f"sub {i}")
            (repo / "nb.ipynb").write_text(f'{{"cells": [{i}]}}\n')
            (repo / "pipe.py").write_text(f"p = {i}\n")
            git_run(repo, "add", "nb.ipynb", "pipe.py")
            git_run(repo, "commit", "-m", f"nb {i}")

        nb = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo)],
            input=json.dumps(
                {
                    "tool_name": "NotebookEdit",
                    "cwd": str(repo),
                    "tool_input": {"notebook_path": str(repo / "nb.ipynb")},
                }
            ),
        )
        assert nb.exit_code == 0
        assert "pipe.py" in nb.stdout

        null_input = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo)],
            input=json.dumps({"tool_name": "Edit", "tool_input": None}),
        )
        assert null_input.exit_code == 0
        assert null_input.stdout == ""
        assert not (repo / ".git" / "bbu" / "hook.log").exists()

        rel = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo)],
            input=json.dumps({"cwd": str(repo / "sub"), "tool_input": {"file_path": "a.py"}}),
        )
        assert rel.exit_code == 0
        assert "sub/sub_partner.py" in rel.stdout
        assert "root_partner.py" not in rel.stdout

    def test_coupling_guard_hook_handles_staged_renames_and_silent_non_repo_edits(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        git_run(repo, "mv", "b.py", "b_renamed.py")
        (repo / "a.py").write_text("a = 99\n")

        partner_renamed = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo)],
            input=json.dumps({"tool_input": {"file_path": str(repo / "a.py")}}),
        )
        assert partner_renamed.exit_code == 0
        assert partner_renamed.stdout == ""

        repo2 = make_coupled_repo(tmp_path / "repo2")
        git_run(repo2, "mv", "a.py", "a_renamed.py")
        (repo2 / "a_renamed.py").write_text("a = 99\n")
        edited_renamed = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(repo2)],
            input=json.dumps({"tool_input": {"file_path": str(repo2 / "a_renamed.py")}}),
        )
        assert edited_renamed.exit_code == 0
        assert "a_renamed.py" in edited_renamed.stdout
        assert "b.py" in edited_renamed.stdout

        ws = tmp_path / "plain_dir"
        ws.mkdir()
        note = ws / "note.md"
        note.write_text("hi\n")
        non_repo = runner.invoke(
            app,
            ["coupling-guard-hook", "--repo", str(ws)],
            input=json.dumps({"cwd": str(ws), "tool_input": {"file_path": str(note)}}),
        )
        assert non_repo.exit_code == 0
        assert non_repo.stdout == ""
        assert non_repo.stderr == ""

    def test_review_change_hook_fast_paths_non_commit_and_reviews_commit_and_pr(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        (repo / ".bbu.toml").write_text(
            'default_profile = "release"\n[profiles.release]\ninclude_ci = true\n'
        )
        (repo / "a.py").write_text("a = 99\n")

        for cmd in ("pytest -q", 'echo "git commit -m hi"'):
            noop = runner.invoke(
                app,
                ["review-change-hook", "--repo", str(repo)],
                input=json.dumps({"tool_input": {"command": cmd}}),
            )
            assert noop.exit_code == 0
            assert noop.stdout == ""

        advisory = runner.invoke(
            app,
            ["review-change-hook", "--repo", str(repo)],
            input=json.dumps({"tool_input": {"command": "git add a.py && git commit -m 'wip'"}}),
        )
        assert advisory.exit_code == 0
        payload = json.loads(advisory.stdout)["hookSpecificOutput"]
        assert payload["hookEventName"] == "PreToolUse"
        assert "b.py" in payload["additionalContext"]

        blocked = runner.invoke(
            app,
            ["review-change-hook", "--repo", str(repo), "--block-on", "actionable"],
            input=json.dumps({"tool_input": {"command": "git commit -am 'wip'"}}),
        )
        assert blocked.exit_code == 2
        assert blocked.stdout == ""
        assert "b.py" in blocked.stderr

        git_run(repo, "checkout", "--", "a.py")
        git_run(repo, "checkout", "-b", "feat")
        (repo / "README.md").write_text("# docs\n")
        git_run(repo, "add", "README.md")
        git_run(repo, "commit", "-m", "docs: add readme")
        (repo / "scratch_debug.py").write_text("print(1)\n")

        pr_clean = runner.invoke(
            app,
            ["review-change-hook", "--repo", str(repo)],
            input=json.dumps({"tool_input": {"command": "gh pr create --fill"}}),
        )
        assert pr_clean.exit_code == 0
        assert pr_clean.stdout == ""

    def test_review_change_hook_logs_its_own_hook_name_on_error(self, tmp_path):
        repo = make_coupled_repo(tmp_path / "repo")
        result = runner.invoke(
            app,
            ["review-change-hook", "--repo", str(repo), "--block-on", "bogus_kind"],
            input=json.dumps({"tool_input": {"command": "git commit -m 'x'"}}),
        )
        assert result.exit_code == 0
        log_text = (repo / ".git" / "bbu" / "hook.log").read_text()
        assert "[review-change-hook]" in log_text
        assert "--block-on" in log_text
