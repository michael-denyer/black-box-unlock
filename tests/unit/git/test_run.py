"""Tests for the shared git helpers."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from black_box_unlock.core.exceptions import (
    InvalidRevisionError,
    NotAGitRepoError,
    RepositoryPathError,
)
from black_box_unlock.git.run import (
    batch_cat_file,
    head_oid,
    head_paths,
    read_git_blobs,
    relative_to_repo,
    run_git,
    run_git_bytes,
    tree_paths,
    validate_git_rev,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / "link.py").symlink_to("src/a.py")
    return repo


class TestRelativeToRepo:
    def test_relative_and_absolute_spellings_give_one_record(self, repo):
        assert relative_to_repo(repo, "src/a.py") == "src/a.py"
        assert relative_to_repo(repo, str(repo / "src" / "a.py")) == "src/a.py"
        assert relative_to_repo(repo, "src/../src/./a.py") == "src/a.py"

    def test_path_through_a_symlinked_parent_directory_is_accepted(self, repo, tmp_path):
        alias = tmp_path / "alias"
        alias.symlink_to(repo, target_is_directory=True)

        assert relative_to_repo(repo, str(alias / "src" / "a.py")) == "src/a.py"
        assert relative_to_repo(alias, str(repo / "src" / "a.py")) == "src/a.py"

    def test_tracked_symlink_keeps_its_own_path(self, repo):
        assert relative_to_repo(repo, "link.py") == "link.py"

    @pytest.mark.parametrize("path", ["../elsewhere.py", "/definitely/elsewhere.py"])
    def test_path_outside_the_repository_raises(self, repo, path):
        with pytest.raises(RepositoryPathError, match="outside the repository"):
            relative_to_repo(repo, path)

    @pytest.mark.parametrize("path", [".", "src"])
    def test_directory_raises(self, repo, path):
        with pytest.raises(RepositoryPathError, match="is a directory"):
            relative_to_repo(repo, path)


class TestHeadOid:
    def test_unborn_repository_has_no_head(self, repo):
        assert head_oid(repo) is None

    def test_commit_resolves_to_a_full_oid_and_unknown_refs_to_none(self, repo):
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "init")

        oid = head_oid(repo)

        assert oid is not None and len(oid) == 40
        assert head_oid(repo, "nope") is None


class TestRunGitBytes:
    def test_feeds_stdin_and_returns_raw_stdout(self, repo):
        (repo / "src" / "blob.bin").write_bytes(b"\xff\x00raw\n")
        _git(repo, "add", "src/blob.bin")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "blob")

        output = run_git_bytes(repo, ["cat-file", "--batch"], stdin=b"HEAD:src/blob.bin\n")

        header, _, body = output.partition(b"\n")
        assert header.split(b" ")[1:] == [b"blob", b"6"]
        assert body == b"\xff\x00raw\n\n"

    def test_missing_repository_is_refused_before_git_runs(self, tmp_path):
        with pytest.raises(NotAGitRepoError):
            run_git_bytes(tmp_path, ["cat-file", "--batch"])


class TestRevisionOptionInjectionGuard:
    @pytest.mark.parametrize(
        "bad_rev",
        ["--all", "--version", "-n1", "-", "", " HEAD", "HEAD ", "HEAD\x00bad"],
    )
    def test_validate_git_rev_rejects_option_like_and_malformed_revisions(self, bad_rev):
        with pytest.raises(InvalidRevisionError):
            validate_git_rev(bad_rev)

    @pytest.mark.parametrize("bad_rev", ["--version", "--git-dir", "-1"])
    def test_git_helpers_reject_leading_dash_revisions_before_running_git(self, repo, bad_rev):
        with pytest.raises(InvalidRevisionError):
            head_oid(repo, bad_rev)
        with pytest.raises(InvalidRevisionError):
            tree_paths(repo, bad_rev)
        with pytest.raises(InvalidRevisionError):
            head_paths(repo, bad_rev)
        with pytest.raises(InvalidRevisionError):
            read_git_blobs(repo, bad_rev, ["src/a.py"])

    def test_tree_and_head_paths_use_double_dash_without_end_of_options(self, repo):
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "init")

        captured_args: list[list[str]] = []

        def spy_run_git(repo_path: Path, args: list[str], **kwargs):
            captured_args.append(args)
            return run_git(repo_path, args, **kwargs)

        with patch("black_box_unlock.git.run.run_git", side_effect=spy_run_git):
            all_paths, regular_paths = tree_paths(repo, "HEAD")
            listed_head_paths = head_paths(repo, "HEAD")

        assert "src/a.py" in all_paths
        assert "link.py" in all_paths
        assert "src/a.py" in regular_paths
        assert "link.py" not in regular_paths
        assert listed_head_paths == all_paths
        assert len(captured_args) == 2
        for args in captured_args:
            assert args[0] == "ls-tree"
            assert "--end-of-options" not in args
            assert args[-2:] == ["HEAD", "--"]


class TestNewlineSafeBlobBatching:
    def test_read_git_blobs_handles_newline_filename_by_batching_oids(self, repo):
        newline_path = "src/bad\nname.py"
        (repo / "src" / "bad\nname.py").write_text("bad_content = 1\n")
        (repo / "src" / "b.py").write_text("b_content = 2\n")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "init")

        captured_specs: list[list[str]] = []

        def spy_batch(repo_path: Path, specs: list[str], **kwargs):
            captured_specs.append(list(specs))
            return batch_cat_file(repo_path, specs, **kwargs)

        with patch("black_box_unlock.git.run.batch_cat_file", side_effect=spy_batch):
            blobs = read_git_blobs(repo, "HEAD", [newline_path, "src/a.py", "src/b.py"])

        assert blobs == {
            newline_path: "bad_content = 1\n",
            "src/a.py": "x = 1\n",
            "src/b.py": "b_content = 2\n",
        }
        assert len(captured_specs) == 1
        assert all(
            len(spec) in (40, 64) and all(ch in "0123456789abcdef" for ch in spec)
            for spec in captured_specs[0]
        )

        # Also verify index reads (rev == "") and head_paths with a newline filename.
        index_blobs = read_git_blobs(repo, "", [newline_path, "src/b.py"])
        assert index_blobs == {
            newline_path: "bad_content = 1\n",
            "src/b.py": "b_content = 2\n",
        }
        assert newline_path in head_paths(repo, "HEAD")

    def test_batch_cat_file_does_not_shift_responses_on_newline_specs(self, repo):
        newline_path = "src/line1\nline2.py"
        (repo / "src" / "line1\nline2.py").write_text("newline_file = True\n")
        (repo / "src" / "b.py").write_text("other = 2\n")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "init")

        blobs = batch_cat_file(
            repo,
            [
                f"HEAD:{newline_path}",
                "HEAD:src/a.py\nHEAD:src/b.py",
                "HEAD:src/a.py",
                "HEAD:src/b.py",
            ],
        )

        assert blobs[f"HEAD:{newline_path}"][1] == "newline_file = True\n"
        assert "HEAD:src/a.py\nHEAD:src/b.py" not in blobs
        assert blobs["HEAD:src/a.py"][1] == "x = 1\n"
        assert blobs["HEAD:src/b.py"][1] == "other = 2\n"
