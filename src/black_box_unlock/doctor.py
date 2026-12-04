"""Shared local environment, repository, configuration, and hook diagnostics."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import guard
from .config import CONFIG_FILE_NAME, load_project_config
from .core.exceptions import BlackBoxUnlockError
from .git.run import resolve_repo_root


def diagnose_repo(repo_path: Path) -> dict[str, Any]:
    """Return structured health and configuration details for ``repo_path``.

    Shared by ``bbu doctor`` and the ``doctor`` MCP tool so CLI users and coding
    agents observe identical environment, config, profile, and hook diagnostics.
    """
    resolved = repo_path.resolve()
    try:
        repo_root: Path | None = resolve_repo_root(resolved)
    except (BlackBoxUnlockError, OSError):
        repo_root = None

    target_root = repo_root or resolved
    try:
        hook_log: Path | None = guard.hook_log_path(target_root)
    except (BlackBoxUnlockError, OSError, subprocess.CalledProcessError):
        hook_log = None
    hook_log_last_line = guard.last_hook_failure(hook_log) if hook_log is not None else None

    config_error: str | None = None
    try:
        config = load_project_config(target_root)
    except BlackBoxUnlockError as error:
        config = None
        config_error = str(error)

    config_file_present = (target_root / CONFIG_FILE_NAME).exists()
    checks = {
        "git": shutil.which("git") is not None,
        "repository": repo_root is not None,
        "bbu": shutil.which("bbu") is not None,
        "bbu_mcp": shutil.which("bbu-mcp") is not None,
        "gh_optional": shutil.which("gh") is not None,
        "config": config is not None,
    }
    return {
        "ok": checks["git"] and checks["repository"] and checks["config"],
        "checks": checks,
        "config": {
            "config_path": CONFIG_FILE_NAME if config_file_present else None,
            "default_profile": config.default_profile if config is not None else None,
            "coupling": config.coupling.model_dump(mode="json") if config is not None else None,
            "profiles": sorted(config.profiles) if config is not None else [],
            "profile_details": (
                {
                    name: overrides.model_dump(mode="json", exclude_none=True)
                    for name, overrides in sorted(config.profiles.items())
                }
                if config is not None
                else {}
            ),
            "path_role_rules": len(config.path_roles) if config is not None else 0,
            "error": config_error,
        },
        "hook_log": {
            "path": str(hook_log) if hook_log is not None else None,
            "last_line": hook_log_last_line,
        },
    }
