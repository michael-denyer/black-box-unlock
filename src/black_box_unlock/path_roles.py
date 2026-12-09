"""Explainable repository path-role classification."""

import re
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from .core.models import PathRole

MAX_PATTERN_LENGTH = 256
MAX_GLOBSTAR_COUNT = 4
MAX_WILDCARD_COUNT = 8

_GlobTokenKind = Literal["lit", "?", "*", "**/", "**"]
_GlobToken = tuple[_GlobTokenKind, str]
_MULTI_STAR_RE = re.compile(r"\*{3,}")
_REPEATED_GLOBSTAR_SLASH_RE = re.compile(r"(?:\*\*/)+")
_TRAILING_GLOBSTAR_PAIR_RE = re.compile(r"(?:\*\*/)+\*\*(?=$|/)")


def _normalize_path_glob(pattern: str) -> str:
    """Normalize trailing slashes and collapse redundant ``**`` / ``**/`` / ``***+`` runs."""
    normalized = pattern.rstrip("/")
    if pattern.endswith("/"):
        normalized += "/**"
    normalized = _MULTI_STAR_RE.sub("**", normalized)
    normalized = _REPEATED_GLOBSTAR_SLASH_RE.sub("**/", normalized)
    normalized = _TRAILING_GLOBSTAR_PAIR_RE.sub("**", normalized)
    return normalized


def _tokenize_path_glob(pattern: str) -> tuple[_GlobToken, ...]:
    """Validate and tokenize a path-role glob into linear-time matcher tokens."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(
            f"path-role pattern exceeds maximum length of {MAX_PATTERN_LENGTH} characters"
        )
    has_slash = "/" in pattern
    normalized = _normalize_path_glob(pattern)

    tokens: list[_GlobToken] = []
    literal: list[str] = []
    globstar_count = 0
    wildcard_count = 0
    index = 0
    while index < len(normalized):
        character = normalized[index]
        if character == "*":
            if literal:
                tokens.append(("lit", "".join(literal)))
                literal.clear()
            if index + 1 < len(normalized) and normalized[index + 1] == "*":
                globstar_count += 1
                wildcard_count += 1
                index += 2
                if index < len(normalized) and normalized[index] == "/":
                    tokens.append(("**/", ""))
                    index += 1
                else:
                    tokens.append(("**", ""))
                continue
            wildcard_count += 1
            tokens.append(("*", ""))
        elif character == "?":
            if literal:
                tokens.append(("lit", "".join(literal)))
                literal.clear()
            wildcard_count += 1
            tokens.append(("?", ""))
        else:
            literal.append(character)
        index += 1
    if literal:
        tokens.append(("lit", "".join(literal)))

    if globstar_count > MAX_GLOBSTAR_COUNT:
        raise ValueError(f"path-role pattern exceeds maximum of {MAX_GLOBSTAR_COUNT} globstars")
    if wildcard_count > MAX_WILDCARD_COUNT:
        raise ValueError(f"path-role pattern exceeds maximum of {MAX_WILDCARD_COUNT} wildcards")

    if not has_slash and not normalized.startswith("**"):
        tokens.insert(0, ("**/", ""))
    return tuple(tokens)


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
        _tokenize_path_glob(pattern)
        return pattern

    def matches(self, path: str) -> bool:
        """Return whether this rule matches one Git-style repository path."""
        return _match_path_glob(_compile_path_glob(self.pattern), path)


class PathRoleClassification(BaseModel):
    """A role plus the rule that selected it."""

    role: PathRole
    rule: str


@lru_cache(maxsize=256)
def _compile_path_glob(pattern: str) -> tuple[_GlobToken, ...]:
    """Compile a small, path-aware glob into bounded tokens for linear-time matching.

    ``*`` and ``?`` stay within a path segment. ``**`` crosses directories,
    and ``**/`` also matches zero directories.
    """
    return _tokenize_path_glob(pattern)


def _match_path_glob(tokens: tuple[_GlobToken, ...], path: str) -> bool:
    """Match ``path`` against ``tokens`` in worst-case polynomial time without regex backtracking."""
    n = len(path)
    all_bits = (1 << (n + 1)) - 1
    states = 1  # bit i set iff prefix path[:i] matched the tokens seen so far
    for kind, value in tokens:
        if not states:
            return False
        if kind == "lit":
            length = len(value)
            nxt = 0
            pending = states
            while pending:
                lsb = pending & -pending
                pos = lsb.bit_length() - 1
                if path.startswith(value, pos):
                    nxt |= 1 << (pos + length)
                pending ^= lsb
            states = nxt
        elif kind == "?":
            nxt = 0
            pending = states
            while pending:
                lsb = pending & -pending
                pos = lsb.bit_length() - 1
                if pos < n and path[pos] != "/":
                    nxt |= 1 << (pos + 1)
                pending ^= lsb
            states = nxt
        elif kind == "*":
            nxt = states
            pending = states
            while pending:
                lsb = pending & -pending
                pos = lsb.bit_length() - 1
                slash = path.find("/", pos)
                end = n if slash == -1 else slash
                nxt |= ((1 << (end - pos + 1)) - 1) << pos
                pending ^= lsb
            states = nxt
        elif kind == "**":
            first = (states & -states).bit_length() - 1
            states = all_bits ^ ((1 << first) - 1)
        else:  # "**/"
            first = (states & -states).bit_length() - 1
            nxt = states
            slash = path.find("/", first)
            while slash != -1:
                nxt |= 1 << (slash + 1)
                slash = path.find("/", slash + 1)
            states = nxt
    return bool(states & (1 << n))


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
    if (
        lowered_parts & _GENERATED_SEGMENTS
        or name in _GENERATED_NAMES
        or suffix in {".lock", ".map"}
        or name.endswith((".min.js", ".min.css"))
    ):
        return PathRoleClassification(role=PathRole.generated, rule="generated-path")
    if lowered_parts & _TEST_SEGMENTS or name.startswith(("test_", "test.", "spec_")):
        return PathRoleClassification(role=PathRole.test, rule="test-path")
    if lowered_parts & _MIGRATION_SEGMENTS:
        return PathRoleClassification(role=PathRole.migration, rule="migration-path")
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
