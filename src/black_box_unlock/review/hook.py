"""Claude Code PreToolUse adapter for offline change review before commit or PR creation."""

import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..core.exceptions import BlackBoxUnlockError
from ..git.changes import BaseChange, StagedChange, WorkingTreeChange
from ..git.run import head_oid, run_git
from .models import (
    ActionKind,
    AddOrUpdateTestsAction,
    ChangeReview,
    ChangeReviewRequest,
    CheckCoupledPathsAction,
    FocusReviewAction,
    InspectCIFailuresAction,
    ReviewAction,
)
from .run import run_change_review

HookTrigger = Literal["commit", "pr"]

_SHELL_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n"})
_GIT_VALUE_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
)
_DRY_RUN_OR_HELP_FLAGS = frozenset({"--help", "-h", "--dry-run"})


@dataclass(frozen=True)
class BashReviewTrigger:
    kind: HookTrigger
    explicit_base: str | None = None
    stages_inline: bool = False


@dataclass(frozen=True)
class ReviewHookOutcome:
    summary: str
    triggered_kinds: tuple[ActionKind, ...]


def _split_command_segments(command: str) -> list[list[str]]:
    """Split a shell command into linear token segments without regex backtracking."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()

    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SHELL_SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _git_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    """Return (subcommand, remaining_tokens) for a segment starting with ``git``."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in _GIT_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token, tokens[index + 1 :]
    return None, []


def _extract_pr_base(args: list[str]) -> str | None:
    for index, token in enumerate(args):
        if token in {"--base", "-B"} and index + 1 < len(args):
            return args[index + 1]
        if token.startswith("--base="):
            value = token.split("=", 1)[1]
            return value or None
    return None


def _has_commit_all_flag(args: list[str]) -> bool:
    for token in args:
        if token == "--":
            break
        if token == "--all":
            return True
        if token.startswith("-") and not token.startswith("--") and "a" in token[1:]:
            return True
    return False


def detect_bash_trigger(command: str) -> BashReviewTrigger | None:
    """Detect whether a Bash command is creating a git commit or GitHub PR."""
    stripped = command.strip()
    if not stripped:
        return None

    saw_git_add = False
    for segment in _split_command_segments(stripped):
        # Skip leading environment assignments (e.g. FOO=1 git commit ...)
        start = 0
        while start < len(segment) and "=" in segment[start] and not segment[start].startswith("-"):
            start += 1
        cmd = segment[start:]
        if not cmd:
            continue
        if any(token in _DRY_RUN_OR_HELP_FLAGS for token in cmd[1:]):
            continue
        if cmd[:3] == ["gh", "pr", "create"]:
            return BashReviewTrigger(kind="pr", explicit_base=_extract_pr_base(cmd[3:]))
        if cmd[0] == "git":
            subcmd, rest = _git_subcommand(cmd)
            if subcmd == "add":
                saw_git_add = True
            elif subcmd == "commit":
                return BashReviewTrigger(
                    kind="commit",
                    stages_inline=saw_git_add or _has_commit_all_flag(rest),
                )
    return None


def resolve_pr_base_ref(repo_root: Path, explicit: str | None = None) -> str | None:
    """Resolve the upstream base ref for PR-time review without failing on non-main repos."""
    if explicit:
        return explicit if head_oid(repo_root, explicit) is not None else None
    try:
        sym = run_git(repo_root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]).strip()
    except (subprocess.CalledProcessError, BlackBoxUnlockError):
        sym = ""
    candidates = [ref for ref in (sym, "origin/main", "origin/master", "main", "master") if ref]
    for candidate in dict.fromkeys(candidates):
        if head_oid(repo_root, candidate) is not None:
            return candidate
    return None


def _format_action(action: ReviewAction) -> str:
    if isinstance(action, CheckCoupledPathsAction):
        parts: list[str] = []
        for item in action.evidence:
            shas = ", ".join(sha[:7] for sha in item.recent_shared_commits[:2])
            sha_note = f", recent: {shas}" if shas else ""
            parts.append(
                f"{item.changed_path} -> {item.coupled_path} "
                f"({item.shared_revisions}/{item.changed_path_revisions}, "
                f"{round(item.changed_to_coupled_rate * 100)}%{sha_note})"
            )
        return "Check coupled paths: " + "; ".join(parts)
    if isinstance(action, AddOrUpdateTestsAction):
        sources = ", ".join(action.evidence.source_paths[:3])
        if action.evidence.related_test_paths:
            tests = ", ".join(action.evidence.related_test_paths[:3])
            return f"Check tests for {sources} (untouched related tests: {tests})"
        return f"Confirm tests cover changed source files: {sources}"
    if isinstance(action, FocusReviewAction):
        parts = [
            f"{item.path} ({item.bugfix_commits} bugfix commits)" for item in action.evidence[:3]
        ]
        return "Focus review: " + "; ".join(parts)
    if isinstance(action, InspectCIFailuresAction):
        runs = ", ".join(f"{item.workflow_name}#{item.run_id}" for item in action.evidence[:3])
        return f"Inspect recent failed CI runs: {runs}"
    return action.message


def evaluate_review_hook(
    repo_root: Path,
    command: str,
) -> ReviewHookOutcome | None:
    """Run an offline change review for a commit/PR Bash command; return None when clean or N/A."""
    trigger = detect_bash_trigger(command)
    if trigger is None:
        return None

    review: ChangeReview | None = None
    if trigger.kind == "pr":
        base_ref = resolve_pr_base_ref(repo_root, trigger.explicit_base)
        if base_ref is None:
            return None
        result = run_change_review(
            repo_root,
            ChangeReviewRequest(
                selector=BaseChange(base_ref=base_ref, include_untracked=False),
                include_ci=False,
            ),
        )
        if isinstance(result, ChangeReview):
            review = result
    else:
        staged = run_change_review(
            repo_root,
            ChangeReviewRequest(selector=StagedChange(), include_ci=False),
        )
        if isinstance(staged, ChangeReview):
            review = staged
        elif trigger.stages_inline:
            working = run_change_review(
                repo_root,
                ChangeReviewRequest(selector=WorkingTreeChange(), include_ci=False),
            )
            if isinstance(working, ChangeReview):
                review = working

    if review is None or not review.actions:
        return None

    lines = [_format_action(action) for action in review.actions]
    return ReviewHookOutcome(
        summary="bbu review-change: " + " | ".join(lines),
        triggered_kinds=review.all_action_kinds,
    )
