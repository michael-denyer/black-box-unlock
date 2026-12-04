"""Test factories for building typed git-history and result models."""

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from black_box_unlock.core.models import Provenance
from black_box_unlock.git.log import Commit, CommitFile


def isolated_git_env(home: Path) -> dict[str, str]:
    """Return a minimal environment isolated from host global/system gitconfig."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }


def git_run(repo: Path, *args: str) -> str:
    """Run one git command in ``repo`` under an isolated test environment."""
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=isolated_git_env(repo),
    )
    return proc.stdout


def init_git_repo(repo: Path, *, branch: str = "main") -> Path:
    """Create and initialize an isolated git repository at ``repo``."""
    repo.mkdir(parents=True, exist_ok=True)
    git_run(repo, "init", "-b", branch)
    git_run(repo, "config", "user.email", "dev@example.com")
    git_run(repo, "config", "user.name", "Dev")
    return repo


def make_coupled_repo(repo: Path) -> Path:
    """Create a small repo where ``a.py`` and ``b.py`` co-changed in two commits."""
    init_git_repo(repo)
    for i in range(2):
        (repo / "a.py").write_text(f"a = {i}\n")
        (repo / "b.py").write_text(f"b = {i}\n")
        git_run(repo, "add", "a.py", "b.py")
        git_run(repo, "commit", "-m", f"pair {i}")
    return repo


def make_commit(
    paths: list[str] | None = None,
    *,
    sha: str = "",
    timestamp: str = "2026-01-01T00:00:00+00:00",
    author_email: str = "a@x.com",
    message: str = "feat: x",
    files: list[dict] | None = None,
) -> Commit:
    """Build a Commit for tests.

    `paths` is shorthand for files with zero line counts; pass `files` (a list of
    dicts) when a test needs explicit line counts.
    """
    if files is not None:
        file_models = [CommitFile(**f) for f in files]
    else:
        file_models = [CommitFile(path=p) for p in (paths or [])]
    return Commit(
        sha=sha, timestamp=timestamp, author_email=author_email, message=message, files=file_models
    )


def make_provenance() -> Provenance:
    """Build the provenance a hand-assembled AnalysisResult needs."""
    return Provenance(
        head_oid="a" * 40,
        analysed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        days=30,
        include_ci=False,
        shallow_clone=False,
        bbu_version="test",
    )
