"""Unit tests for hotspot-vs-bugfix self-validation."""

import hashlib
import subprocess
from unittest.mock import patch

import pytest

from black_box_unlock.core.exceptions import BlackBoxUnlockError, GitToolNotFoundError
from black_box_unlock.validation import (
    _tree_contents,
    permutation_p,
    random_draws,
    score_ranking,
    spearman_rho,
)


class TestTreeContents:
    @patch("black_box_unlock.git.run.subprocess.run")
    def test_missing_git_raises_git_tool_not_found(self, mock_run, tmp_path):
        (tmp_path / ".git").mkdir()
        mock_run.side_effect = FileNotFoundError(2, "No such file or directory", "git")
        with pytest.raises(GitToolNotFoundError):
            _tree_contents(tmp_path, "abc", ["a.py"])

    @patch("black_box_unlock.git.run.subprocess.run")
    def test_failed_cat_file_raises_project_error_with_stderr(self, mock_run, tmp_path):
        (tmp_path / ".git").mkdir()
        mock_run.side_effect = subprocess.CalledProcessError(
            128, ["git"], stderr=b"fatal: not a git repository"
        )
        with pytest.raises(BlackBoxUnlockError, match="not a git repository"):
            _tree_contents(tmp_path, "abc", ["a.py"])

    def test_tree_contents_skips_git_symlinks(self, tmp_path):
        import os

        repo = tmp_path / "repo"
        repo.mkdir()
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "A",
            "GIT_AUTHOR_EMAIL": "a@x.com",
            "GIT_COMMITTER_NAME": "A",
            "GIT_COMMITTER_EMAIL": "a@x.com",
        }
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, env=env)
        (repo / "real.py").write_text("x = 1\n")
        (repo / "link.py").symlink_to("real.py")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, env=env)

        blobs = _tree_contents(repo, "HEAD", ["real.py", "link.py"])
        assert "real.py" in blobs
        assert "link.py" not in blobs


class TestSpearmanRho:
    def test_perfect_monotonic_is_one(self):
        assert spearman_rho([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)

    def test_perfect_inverse_is_minus_one(self):
        assert spearman_rho([1, 2, 3, 4], [40, 30, 20, 10]) == pytest.approx(-1.0)

    def test_nonlinear_monotonic_is_still_one(self):
        # rank correlation ignores scale: x vs x**3 is perfectly monotonic
        assert spearman_rho([1, 2, 3, 4], [1, 8, 27, 64]) == pytest.approx(1.0)

    def test_ties_use_average_ranks(self):
        # ys has a tie; scipy.stats.spearmanr gives 0.9486832980505138 here
        rho = spearman_rho([1, 2, 3, 4], [10, 20, 20, 30])
        assert rho == pytest.approx(0.9486832980505138)

    def test_constant_input_returns_none(self):
        assert spearman_rho([1, 2, 3], [5, 5, 5]) is None

    def test_fewer_than_two_points_returns_none(self):
        assert spearman_rho([1], [2]) is None


class TestRandomDraws:
    def test_seeded_draw_sequence_matches_the_stored_hash(self):
        # The published p-values depend on these 200 orderings. A change to
        # random.shuffle across Python versions, or to the seed or draw count,
        # changes this hash and the docs must be re-derived.
        paths = [f"f{i:02d}.py" for i in range(25)]
        draws = random_draws(paths, {"f03.py": 2, "f17.py": 1})
        digest = hashlib.sha256("\n".join(",".join(d.top_files) for d in draws).encode())
        assert len(draws) == 200
        assert draws[0].top_files == ["f22.py", "f00.py", "f14.py"]
        assert digest.hexdigest() == (
            "13756f9e397567fa7277ca5685d574a51d57e42a0ae613b28571593de85fc02c"
        )


class TestPermutationP:
    def test_counts_draws_at_or_above_observed_with_plus_one_correction(self):
        # one of four draws ties the observed share: (1 + 1) / (4 + 1)
        assert permutation_p(0.5, [0.5, 0.0, 0.0, 0.0]) == pytest.approx(0.4)

    def test_observed_above_every_draw_is_the_floor_not_zero(self):
        assert permutation_p(1.0, [0.0] * 199) == pytest.approx(1 / 200)

    def test_undefined_observed_share_gives_none(self):
        assert permutation_p(None, [0.1, 0.2]) is None


class TestScoreRanking:
    SCORES = {"hot.py": 9.0, "warm.py": 4.0, "cold.py": 1.0, "zero.py": 0.0}

    def test_top_decile_is_the_ceiling_of_ten_percent(self):
        # four files -> ceil(0.4) = 1 top file, which takes 2 of 3 touches
        result = score_ranking(self.SCORES, {"hot.py": 2, "cold.py": 1})
        assert result.top_files == ["hot.py"]
        assert result.top_decile_share == pytest.approx(2 / 3)

    def test_spearman_pairs_scores_with_touches_in_universe_order(self):
        result = score_ranking(self.SCORES, {"hot.py": 3, "warm.py": 2, "cold.py": 1})
        assert result.spearman == pytest.approx(1.0)

    def test_no_touches_yields_none_share(self):
        result = score_ranking(self.SCORES, {})
        assert result.top_decile_share is None

    def test_ties_break_on_path_so_top_files_are_deterministic(self):
        result = score_ranking({"b.py": 1.0, "a.py": 1.0}, {})
        assert result.top_files == ["a.py"]

    def test_boundary_ties_share_the_top_slots_pro_rata(self):
        # twenty files -> two top slots. a.py holds one outright; b.py and c.py
        # tie for the other, so each gets half credit: 2 + (0 + 2) / 2 = 3 of 4.
        # Breaking the tie on path would credit b.py alone and report 2 of 4.
        scores = {"a.py": 9.0, "b.py": 5.0, "c.py": 5.0}
        scores.update({f"z{i}.py": 0.0 for i in range(17)})
        result = score_ranking(scores, {"a.py": 2, "c.py": 2})
        assert result.top_decile_share == pytest.approx(3 / 4)

    def test_all_tied_at_the_boundary_credits_the_average(self):
        # ten files, one slot, all scores equal: the slot takes 1/10 of every touch
        scores = {f"f{i}.py": 1.0 for i in range(10)}
        result = score_ranking(scores, {"f9.py": 5})
        assert result.top_decile_share == pytest.approx(0.1)
