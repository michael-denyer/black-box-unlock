"""Explainable repository path-role classification."""

import re
from functools import lru_cache
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, field_validator

from .core.models import PathRole


class PathRoleRule(BaseModel):
    """One project rule. Rules are evaluated in file order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pattern: str
    role: PathRole

    @field_validator("pattern")
    @classmethod
    def pattern_is_repo_relative(cls, value: str) -> str:
        pattern = value.strip()
        if not pattern:
            raise ValueError("path-role pattern must not be empty")
        if pattern.startswith("/") or "\\" in pattern:
            raise ValueError("path-role pattern must be a POSIX repository-relative glob")
        if ".." in PurePosixPath(pattern).parts:
            raise ValueError("path-role pattern must not traverse outside the repository")
        if "[" in pattern or "]" in pattern:
            raise ValueError("path-role patterns support *, **, and ? but not character classes")
        return pattern

    def matches(self, path: str) -> bool:
        """Return whether this rule matches one Git-style repository path."""
        return _compile_path_glob(self.pattern).fullmatch(path) is not None


class PathRoleClassification(BaseModel):
    """A role plus the rule that selected it."""

    role: PathRole
    rule: str


@lru_cache(maxsize=256)
def _compile_path_glob(pattern: str) -> re.Pattern[str]:
    """Compile a small, path-aware glob.

    ``*`` and ``?`` stay within a path segment. ``**`` crosses directories,
    and ``**/`` also matches zero directories.
    """
    normalized = pattern.rstrip("/")
    if pattern.endswith("/"):
        normalized += "/**"

    expression: list[str] = []
    index = 0
    while index < len(normalized):
        character = normalized[index]
        if character == "*":
            if index + 1 < len(normalized) and normalized[index + 1] == "*":
                index += 2
                if index < len(normalized) and normalized[index] == "/":
                    expression.append("(?:.*/)?")
                    index += 1
                else:
                    expression.append(".*")
                continue
            expression.append("[^/]*")
        elif character == "?":
            expression.append("[^/]")
        else:
            expression.append(re.escape(character))
        index += 1

    body = "".join(expression)
    if "/" not in normalized:
        body = rf"(?:.*/)?{body}"
    return re.compile(body)


_TEST_SEGMENTS = frozenset({"test", "tests", "spec", "specs", "__tests__"})
_TOP_LEVEL_DOC_DIRS = frozenset({"doc", "docs", "documentation"})
_MIGRATION_SEGMENTS = frozenset({"migration", "migrations"})
_GENERATED_SEGMENTS = frozenset({"generated", "vendor", "node_modules"})
_GENERATED_NAMES = frozenset(
    {
        "cargo.lock",
        "composer.lock",
        "flake.lock",
        "gemfile.lock",
        "go.sum",
        "package-lock.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "yarn.lock",
    }
)
_TOP_LEVEL_CONFIG_DIRS = frozenset(
    {
        "config",
        "hooks",
        ".githooks",
        ".claude-plugin",
        ".codex-plugin",
        ".agents",
        ".github",
    }
)
_CONFIG_NAMES = frozenset(
    {
        ".mcp.json",
        "composer.json",
        "dockerfile",
        "jsconfig.json",
        "makefile",
        "mcp.json",
        "package.json",
        "plugin.json",
        "pyproject.toml",
        "tsconfig.json",
    }
)
_TEST_NAMES = frozenset({"conftest.py"})
_TEST_NAME_PATTERN = re.compile(r".*[_.](?:test|tests|spec)\.[^.]+")
_TEST_CLASS_PATTERN = re.compile(
    r".+(?:Test|Tests)\.(?:java|kt|scala|cs|php|swift)|.+Spec\.(?:scala|kt|swift)"
)
_DOC_SUFFIXES = frozenset({".md", ".mdx", ".rst", ".adoc"})
_CONFIG_SUFFIXES = frozenset({".toml", ".yaml", ".yml", ".ini", ".cfg"})
_SOURCE_SUFFIXES = frozenset(
    {
        ".bash",
        ".c",
        ".cc",
        ".cjs",
        ".cpp",
        ".cs",
        ".css",
        ".cts",
        ".dart",
        ".ex",
        ".exs",
        ".go",
        ".htm",
        ".html",
        ".ipynb",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".m",
        ".mjs",
        ".mts",
        ".php",
        ".pl",
        ".py",
        ".rb",
        ".rs",
        ".scala",
        ".scss",
        ".sh",
        ".sql",
        ".svelte",
        ".swift",
        ".ts",
        ".tsx",
        ".vue",
    }
)


def classify_path_role(
    path: str,
    project_rules: tuple[PathRoleRule, ...] = (),
) -> PathRoleClassification:
    """Classify a path with project rules first, then fixed built-ins."""
    for rule in project_rules:
        if rule.matches(path):
            return PathRoleClassification(role=rule.role, rule=f"project:{rule.pattern}")

    candidate = PurePosixPath(path)
    lowered_parts = {part.lower() for part in candidate.parts}
    name = candidate.name.lower()
    top_level_dir = candidate.parts[0].lower() if len(candidate.parts) > 1 else ""
    suffix = candidate.suffix.lower()

    if top_level_dir in _TOP_LEVEL_DOC_DIRS or suffix in _DOC_SUFFIXES:
        return PathRoleClassification(role=PathRole.docs, rule="docs-path")
    if lowered_parts & _TEST_SEGMENTS or name.startswith(("test_", "test.", "spec_")):
        return PathRoleClassification(role=PathRole.test, rule="test-path")
    if lowered_parts & _MIGRATION_SEGMENTS:
        return PathRoleClassification(role=PathRole.migration, rule="migration-path")
    if (
        lowered_parts & _GENERATED_SEGMENTS
        or name in _GENERATED_NAMES
        or suffix in {".lock", ".map"}
        or name.endswith((".min.js", ".min.css"))
    ):
        return PathRoleClassification(role=PathRole.generated, rule="generated-path")
    if (
        top_level_dir in _TOP_LEVEL_CONFIG_DIRS
        or suffix in _CONFIG_SUFFIXES
        or name in _CONFIG_NAMES
    ):
        return PathRoleClassification(role=PathRole.config, rule="config-path")
    if suffix in _SOURCE_SUFFIXES:
        if (
            name in _TEST_NAMES
            or _TEST_NAME_PATTERN.fullmatch(name)
            or _TEST_CLASS_PATTERN.fullmatch(candidate.name)
        ):
            return PathRoleClassification(role=PathRole.test, rule="test-name")
        return PathRoleClassification(role=PathRole.source, rule="source-extension")
    return PathRoleClassification(role=PathRole.other, rule="fallback")
