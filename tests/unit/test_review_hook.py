"""Focused tests for PreToolUse review-change-hook, flags, formatting, and rev-aligned X-Ray."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from black_box_unlock.analysis import run_analysis
from black_box_unlock.cli import app
from black_box_unlock.review.hook import _format_action, detect_bash_trigger
from black_box_unlock.review.models import FocusFileEvidence, FocusReviewAction

runner = CliRunner()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")


def test_commit_flag_parser_ignores_message_and_file_flag_values():
    assert detect_bash_trigger("git commit -madd").stages_inline is False
    assert detect_bash_trigger("git commit -m -a").stages_inline is False
    assert detect_bash_trigger("git commit -Fbar.txt").stages_inline is False
    assert detect_bash_trigger("git commit --message --all").stages_inline is False
    assert detect_bash_trigger("git commit -am 'wip'").stages_inline is True
    assert detect_bash_trigger("git commit -sa -m 'wip'").stages_inline is True
    assert detect_bash_trigger("git add a.py && git commit -m 'wip'").adds_untracked is True
    assert detect_bash_trigger("git commit -am 'wip'").adds_untracked is False


def test_focus_review_hook_format_describes_diffuse_ownership_honestly():
    action = FocusReviewAction(
        message="Focus review on changed files with defect or ownership history.",
        evidence=[
            FocusFileEvidence(
                path="src/shared.py",
                bugfix_commits=0,
                author_count=5,
                main_author_share=0.25,
                commits=12,
                complexity=10.0,
            )
        ],
    )
    rendered = _format_action(action)
    assert "0 bugfix commits" not in rendered
    assert "diffuse ownership (5 authors, top 25%)" in rendered


def test_review_change_hook_typo_in_block_on_exits_zero_and_logs(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    result = runner.invoke(
        app,
        ["review-change-hook", "--repo", str(repo), "--block-on", "bogus_kind"],
        input=json.dumps({"tool_input": {"command": "git commit -m 'hi'"}}),
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    log = (repo / ".git" / "bbu" / "hook.log").read_text()
    assert "--block-on" in log


def test_review_change_hook_commit_am_does_not_skip_unstaged_when_another_file_is_staged(
    tmp_path,
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    for i in ("1", "2"):
        (repo / "a.py").write_text(f"a = {i}\n")
        (repo / "b.py").write_text(f"b = {i}\n")
        (repo / "README.md").write_text(f"# {i}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", f"rev {i}")

    # Stage harmless README.md while leaving coupled a.py unstaged, then run `git commit -am`
    (repo / "README.md").write_text("# 3\n")
    _git(repo, "add", "README.md")
    (repo / "a.py").write_text("a = 3\n")

    result = runner.invoke(
        app,
        ["review-change-hook", "--repo", str(repo)],
        input=json.dumps({"tool_input": {"command": "git commit -am 'update'"}}),
    )

    assert result.exit_code == 0
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "b.py" in context


def test_hooks_manifest_matches_notebook_edit(repo_root):
    hooks = json.loads((repo_root / "hooks" / "hooks.json").read_text())
    post_matcher = hooks["hooks"]["PostToolUse"][0]["matcher"]
    assert "NotebookEdit" in post_matcher


def test_run_analysis_xray_evaluates_at_requested_rev_not_head(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "mod.py").write_text("def old_fn():\n    if True:\n        return 1\n")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "v1")
    (repo / "mod.py").write_text("def new_only():\n    if True:\n        return 2\n")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "v2")

    at_v1 = run_analysis(repo, days=30, include_ci=False, xray_top=1, rev="HEAD~1")
    mod = next(f for f in at_v1.files if f.path == "mod.py")
    assert [fn.name for fn in mod.functions] == ["old_fn"]


def test_omitted_action_kinds_round_trip_and_surface_in_blocking_hook(tmp_path):
    from black_box_unlock.git.changes import StagedChange
    from black_box_unlock.review import ChangeReview, ChangeReviewRequest, run_change_review
    from black_box_unlock.review.hook import evaluate_review_hook

    repo = tmp_path / "repo"
    _init_repo(repo)
    for i in range(2):
        (repo / "a.py").write_text(f"a = {i}\n")
        (repo / "b.py").write_text(f"b = {i}\n")
        _git(repo, "add", "a.py", "b.py")
        _git(repo, "commit", "-m", f"fix: bug {i}")
    (repo / ".bbu.toml").write_text("[profiles.default]\nmax_actions = 1\n")
    (repo / "a.py").write_text("a = 99\n")
    _git(repo, "add", "a.py")

    review = run_change_review(repo, ChangeReviewRequest(selector=StagedChange(), include_ci=False))
    assert isinstance(review, ChangeReview)
    assert review.omitted_actions >= 1
    assert "focus_review" in review.omitted_action_kinds

    round_tripped = ChangeReview.model_validate_json(review.model_dump_json())
    assert round_tripped.all_action_kinds == review.all_action_kinds

    outcome = evaluate_review_hook(
        repo,
        "git commit -m 'x'",
        block_kinds=frozenset({"focus_review"}),
    )
    assert outcome is not None
    assert "focus_review" in outcome.triggered_kinds
    assert "focus_review" in outcome.summary
