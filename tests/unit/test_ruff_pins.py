"""Keep the prek ruff hook and the dev dependency on one ruff version."""

import re

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised by the Python 3.10 CI job
    import tomli as tomllib


def test_prek_ruff_hook_matches_the_pinned_ruff(repo_root):
    """The hook is pinned by SHA, so the version comes from the comment on its rev line."""
    with (repo_root / "pyproject.toml").open("rb") as handle:
        dev = tomllib.load(handle)["project"]["optional-dependencies"]["dev"]
    pinned = [spec.removeprefix("ruff==") for spec in dev if spec.startswith("ruff==")]
    hook = re.findall(
        r'ruff-pre-commit"\nrev = "[0-9a-f]{40}" # v(\S+)', (repo_root / "prek.toml").read_text()
    )

    assert len(pinned) == 1
    assert hook == pinned
