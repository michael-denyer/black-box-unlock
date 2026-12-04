"""Claude Code PreToolUse adapter for offline change review before commit or PR creation."""

import re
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

_GIT_COMMIT_RE = re.compile(r"(?:^|[;&|]\s*|\s)git(?:\s+-\S+(?:\s+\S+)?)*\s+commit\b")
_GIT_ADD_RE = re.compile(r"(?:^|[;&|]\s*|\s)git(?:\s+-\S+(?:\s+\S+)?)*\s+add\b")
_GH_PR_CREATE_RE = re.compile(r"(?:^|[;&|]\s*|\s)gh\s+pr\s+create\b")
_DRY_RUN_OR_HELP_RE = re.compile(r"(?:^|\s)(?:--help|-h|--dry-run)(?=\s|$)")
_COMMIT_ALL_FLAG_RE = re.compile(r"(?:^|\s)(?:--all|-[a-zA-Z]*a[a-zA-Z]*)(?=\s|$)")
_PR_BASE_RE = re.compile(r"(?:--base(?:=|\s+)|-B\s+)([^\s;&|]+)")


@dataclass(frozen=True)
class BashReviewTrigger:
    kind: HookTrigger
    explicit_base: str | None = None
    stages_inline: bool = False


@dataclass(frozen=True)
class ReviewHookOutcome:
    summary: str
    triggered_kinds: tuple[ActionKind, ...]


def detect_bash_trigger(command: str) -> BashReviewTrigger | None:
    """Detect whether a Bash command is creating a git commit or GitHub PR."""
    stripped = command.strip()
    if not stripped or _DRY_RUN_OR_HELP_RE.search(stripped):
        return None
    if _GH_PR_CREATE_RE.search(stripped):
        base_match = _PR_BASE_RE.search(stripped)
        explicit_base: str | None = None
        if base_match:
            raw = base_match.group(1)
            try:
                explicit_base = shlex.split(raw)[0]
            except ValueError:
                explicit_base = raw.strip("'\"")
        return BashReviewTrigger(kind="pr", explicit_base=explicit_base)
    if _GIT_COMMIT_RE.search(stripped):
        commit_tail = _GIT_COMMIT_RE.split(stripped, maxsplit=1)[1]
        stages_inline = bool(
            _GIT_ADD_RE.search(stripped) or _COMMIT_ALL_FLAG_RE.search(commit_tail)
        )
        return BashReviewTrigger(kind="commit", stages_inline=stages_inline)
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
