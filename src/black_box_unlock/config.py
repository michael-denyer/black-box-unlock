"""Load and resolve project-specific review configuration."""

import os
import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .core.exceptions import ConfigurationError
from .core.models import CouplingPolicy
from .path_roles import PathRoleRule

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised by the Python 3.10 CI job
    import tomli as tomllib

CONFIG_FILE_NAME = ".bbu.toml"


class ReviewOverrides(BaseModel):
    """Optional policy values a named profile or a review request supplies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    days: int | None = Field(default=None, ge=1)
    min_coupling: float | None = Field(default=None, ge=0.0, le=1.0)
    min_shared_revisions: int | None = Field(default=None, ge=1)
    include_ci: bool | None = None
    max_actions: int | None = Field(default=None, ge=1, le=3)


class ProjectConfig(BaseModel):
    """Validated contents of one ``.bbu.toml`` file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_profile: str | None = None
    coupling: CouplingPolicy = Field(default_factory=CouplingPolicy)
    path_roles: tuple[PathRoleRule, ...] = ()
    profiles: dict[str, ReviewOverrides] = Field(default_factory=dict)

    @model_validator(mode="after")
    def default_profile_exists(self) -> "ProjectConfig":
        if self.default_profile is not None and self.default_profile not in self.profiles:
            raise ValueError(f"default_profile {self.default_profile!r} is not defined")
        if any(not name.strip() or name != name.strip() for name in self.profiles):
            raise ValueError("profile names must not be empty or padded with whitespace")
        return self


def load_project_config(repo_path: Path) -> ProjectConfig:
    """Parse and validate ``.bbu.toml`` at the external configuration seam."""
    resolved_repo = repo_path.resolve()
    config_path = resolved_repo / CONFIG_FILE_NAME
    if config_path.is_symlink():
        raise ConfigurationError(f"Invalid {CONFIG_FILE_NAME}: symlinks are not allowed")
    if not config_path.exists():
        return ProjectConfig()
    resolved_config = config_path.resolve()
    if not resolved_config.is_relative_to(resolved_repo):
        raise ConfigurationError(
            f"Invalid {CONFIG_FILE_NAME}: resolved path lies outside the repository"
        )
    try:
        fd = os.open(config_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            raw = tomllib.load(handle)
        return ProjectConfig.model_validate(raw)
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise ConfigurationError(f"Invalid {CONFIG_FILE_NAME}: {error}") from error


def resolve_coupling_policy(
    repo_path: Path,
    *,
    min_ratio: float | None = None,
    min_shared_revisions: int | None = None,
    max_changeset_size: int | None = None,
) -> CouplingPolicy:
    """Apply explicit overrides over the ``[coupling]`` table of ``.bbu.toml``.

    Raises:
        ConfigurationError: If ``.bbu.toml`` or an override is invalid.
    """
    base = load_project_config(repo_path).coupling
    try:
        return base.with_overrides(
            min_ratio=min_ratio,
            min_shared_revisions=min_shared_revisions,
            max_changeset_size=max_changeset_size,
        )
    except ValidationError as error:
        raise ConfigurationError(f"Invalid coupling policy: {error}") from error
