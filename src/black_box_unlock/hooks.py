"""Claude Code hook stdin/stdout framing and repository resolution."""

import json
from pathlib import Path

from .core.exceptions import NotAGitRepoError
from .git.run import repo_toplevel, resolve_repo_root


def print_hook_context(warnings: list[str], *, event_name: str = "PostToolUse") -> None:
    """Print Claude Code hook context for warnings; print nothing when there are none."""
    if warnings:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event_name,
                        "additionalContext": " ".join(warnings),
                    }
                }
            )
        )


def parse_hook_payload(raw_stdin: str) -> tuple[dict[str, object], object] | None:
    """Parse a Claude hook JSON payload into ``(tool_input, cwd)`` or ``None`` if N/A."""
    payload = json.loads(raw_stdin)
    if not isinstance(payload, dict):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    return tool_input, payload.get("cwd")


def _enclosing_repo_for_path(raw_path: str) -> Path | None:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return None
    probe = candidate.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.exists():
        return None
    try:
        return resolve_repo_root(probe)
    except NotAGitRepoError:
        return None


def resolve_hook_repo_root(
    repo: Path,
    *,
    raw_path: str | None = None,
    payload_cwd: object = None,
) -> Path:
    """Resolve the repository root for a Claude hook payload.

    Prefer the edited absolute path's enclosing repository when ``--repo`` is at
    its default (handling linked worktrees and multi-repo workspaces), then
    ``payload.cwd``, then ``--repo``, falling back to ``raw_path``'s repo only
    if an explicit ``--repo`` is not a git repository (without probing twice).
    """
    enclosing_checked = False
    enclosing: Path | None = None

    def _enclosing() -> Path | None:
        nonlocal enclosing_checked, enclosing
        if not enclosing_checked:
            enclosing_checked = True
            enclosing = _enclosing_repo_for_path(raw_path) if raw_path else None
        return enclosing

    if repo == Path("."):
        if (from_path := _enclosing()) is not None:
            return from_path
        if isinstance(payload_cwd, str) and payload_cwd:
            try:
                return resolve_repo_root(Path(payload_cwd))
            except NotAGitRepoError:
                pass
    try:
        return repo_toplevel(repo.resolve())
    except NotAGitRepoError:
        if (from_path := _enclosing()) is not None:
            return from_path
        raise
