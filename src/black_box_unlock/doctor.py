"""Shared local environment, repository, configuration, and hook diagnostics."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from . import guard
from .config import CONFIG_FILE_NAME, load_project_config
from .core.exceptions import BlackBoxUnlockError
from .git.run import resolve_repo_root


class DoctorChecks(BaseModel):
    """Availability checks for local CLI tools, repository, and config."""

    git: bool
    repository: bool
    bbu: bool
    bbu_mcp: bool
    gh_optional: bool
    config: bool


class DoctorConfigReport(BaseModel):
    """Summary of ``.bbu.toml`` configuration and available review profiles."""

    config_path: str | None = None
    default_profile: str | None = None
    coupling: dict[str, Any] | None = None
    profiles: list[str] = Field(default_factory=list)
    profile_details: dict[str, dict[str, Any]] = Field(default_factory=dict)
    path_role_rules: int = 0
    error: str | None = None


class DoctorHookLogReport(BaseModel):
    """Location and newest entry of the local hook failure log."""

    path: str | None = None
    last_line: str | None = None


class DoctorReport(BaseModel):
    """Structured local health, config, and hook diagnostics."""

    ok: bool
    checks: DoctorChecks
    config: DoctorConfigReport
    hook_log: DoctorHookLogReport


def diagnose_repo(repo_path: Path) -> DoctorReport:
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
    hook_log: Path | None = None
    if repo_root is not None:
        try:
            hook_log = guard.state_dir(repo_root) / guard.HOOK_LOG_FILENAME
        except (BlackBoxUnlockError, OSError, subprocess.CalledProcessError):
            hook_log = None
    hook_log_last_line = guard.last_hook_failure(hook_log) if hook_log is not None else None

    config_file_present = (target_root / CONFIG_FILE_NAME).exists()
    config_path = CONFIG_FILE_NAME if config_file_present else None
    try:
        config = load_project_config(target_root)
    except BlackBoxUnlockError as error:
        config_report = DoctorConfigReport(config_path=config_path, error=str(error))
        config_ok = False
    else:
        config_report = DoctorConfigReport(
            config_path=config_path,
            default_profile=config.default_profile,
            coupling=config.coupling.model_dump(mode="json"),
            profiles=sorted(config.profiles),
            profile_details={
                name: overrides.model_dump(mode="json", exclude_none=True)
                for name, overrides in sorted(config.profiles.items())
            },
            path_role_rules=len(config.path_roles),
        )
        config_ok = True

    checks = DoctorChecks(
        git=shutil.which("git") is not None,
        repository=repo_root is not None,
        bbu=shutil.which("bbu") is not None,
        bbu_mcp=shutil.which("bbu-mcp") is not None,
        gh_optional=shutil.which("gh") is not None,
        config=config_ok,
    )
    return DoctorReport(
        ok=checks.git and checks.repository and checks.config,
        checks=checks,
        config=config_report,
        hook_log=DoctorHookLogReport(
            path=str(hook_log) if hook_log is not None else None,
            last_line=hook_log_last_line,
        ),
    )
