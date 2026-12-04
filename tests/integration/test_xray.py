"""Integration tests for xray_file against a real synthetic repository."""

import subprocess
from unittest.mock import patch

import pytest

from black_box_unlock.core.exceptions import NotAGitRepoError
from black_box_unlock.git.run import batch_cat_file
from black_box_unlock.git.xray import xray_file

ALPHA_V1 = "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n"
ALPHA_V2 = "def alpha():\n    x = 1\n    return x\n\n\ndef beta():\n    return 2\n"
ALPHA_V3 = "def alpha():\n    x = 2\n    return x\n\n\ndef beta():\n    return 2\n"
BETA_V2 = "def alpha():\n    x = 2\n    return x\n\n\ndef beta():\n    y = 5\n    return y\n"


def _run(args: list[str], cwd) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def xray_repo(tmp_path):
    _run(["git", "init", "-b", "main"], tmp_path)
    _run(["git", "config", "user.email", "t@example.com"], tmp_path)
    _run(["git", "config", "user.name", "Tester"], tmp_path)
    mod = tmp_path / "mod.py"
    for i, content in enumerate([ALPHA_V1, ALPHA_V2, ALPHA_V3, BETA_V2]):
        mod.write_text(content)
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", f"step {i}"], tmp_path)
    return tmp_path


class TestXrayFile:
    def test_per_function_revision_counts(self, xray_repo):
        result = xray_file(xray_repo, "mod.py", days=365)
        by_name = {f.name: f for f in result.functions}
        assert by_name["alpha"].revisions == 3  # creation + two edits
        assert by_name["beta"].revisions == 2  # creation + one edit

    def test_complexity_and_score_from_current_snapshot(self, xray_repo):
        result = xray_file(xray_repo, "mod.py", days=365)
        alpha = next(f for f in result.functions if f.name == "alpha")
        assert alpha.complexity == 2.0  # two indented lines in final alpha
        assert alpha.hotspot_score == 6.0
        assert alpha.start_line == 1 and alpha.end_line == 3

    def test_sorted_by_score_descending(self, xray_repo):
        result = xray_file(xray_repo, "mod.py", days=365)
        scores = [f.hotspot_score for f in result.functions]
        assert scores == sorted(scores, reverse=True)

    def test_scores_use_committed_snapshot(self, xray_repo):
        expected = xray_file(xray_repo, "mod.py")
        (xray_repo / "mod.py").write_text("# uncommitted content")
        assert xray_file(xray_repo, "mod.py") == expected

    def test_revision_cap(self, xray_repo):
        result = xray_file(xray_repo, "mod.py", days=365, rev_cap=2)
        assert result.revisions_analyzed == 2
        assert result.revision_cap_hit is True

    def test_no_history_returns_empty(self, xray_repo):
        result = xray_file(xray_repo, "missing.py", days=365)
        assert result.functions == [] and result.revisions_analyzed == 0

    def test_not_a_repo_raises(self, tmp_path):
        with pytest.raises(NotAGitRepoError):
            xray_file(tmp_path / "nowhere", "mod.py")

    def test_vanished_function_excluded(self, xray_repo):
        mod = xray_repo / "mod.py"
        mod.write_text("def alpha():\n    x = 2\n    return x\n")  # beta deleted
        _run(["git", "add", "."], xray_repo)
        _run(["git", "commit", "-m", "drop beta"], xray_repo)
        result = xray_file(xray_repo, "mod.py", days=365)
        assert "beta" not in {f.name for f in result.functions}


class TestShow:
    def _head(self, repo) -> str:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        )
        return out.stdout.strip()

    def test_absent_and_invalid_specs_are_omitted_by_batch_cat_file(self, xray_repo):
        """Missing paths and invalid revisions are cleanly omitted by batch_cat_file."""
        head = self._head(xray_repo)
        blobs = batch_cat_file(
            xray_repo,
            [f"{head}:mod.py", f"{head}:never_existed.py", "zzzzzz:mod.py"],
        )
        assert f"{head}:mod.py" in blobs
        assert f"{head}:never_existed.py" not in blobs
        assert "zzzzzz:mod.py" not in blobs

    def test_xray_batches_snapshot_reads_in_one_cat_file_call(self, xray_repo):
        """xray_file fetches revision blobs in one batch_cat_file call instead of N git show calls."""
        with patch("black_box_unlock.git.xray.batch_cat_file", wraps=batch_cat_file) as batch_spy:
            result = xray_file(xray_repo, "mod.py", days=365)

        assert result.revisions_analyzed == 4
        assert batch_spy.call_count == 1
        specs = batch_spy.call_args.args[1]
        assert len(specs) >= 4


class TestXrayCoupling:
    def test_cochanging_functions_reported(self, xray_repo):
        # alpha and beta co-changed in the creation commit only (1 shared) -> no pair
        result = xray_file(xray_repo, "mod.py", days=365)
        assert result.coupling == []

        # add two commits touching both functions -> shared=3, pair appears
        mod = xray_repo / "mod.py"
        for marker in ("p1", "p2"):
            content = mod.read_text().replace("x = 2", f"x = 2  # {marker}")
            content = content.replace("y = 5", f"y = 5  # {marker}")
            mod.write_text(content)
            _run(["git", "add", "."], xray_repo)
            _run(["git", "commit", "-m", f"touch both {marker}"], xray_repo)
        result = xray_file(xray_repo, "mod.py", days=365)
        assert len(result.coupling) == 1
        pair = result.coupling[0]
        assert {pair.function_a, pair.function_b} == {"alpha", "beta"}
        assert pair.shared_revisions == 3  # creation + p1 + p2
        assert pair.coupling_ratio == 3 / 4  # beta: 4 revisions, alpha: 5


class TestDeletionAttribution:
    def test_deleting_a_function_does_not_credit_its_neighbour(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        mod = tmp_path / "mod.py"
        mod.write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", "add a and b"], tmp_path)
        mod.write_text("def b():\n    return 2\n")
        _run(["git", "commit", "-am", "delete a"], tmp_path)

        result = xray_file(tmp_path, "mod.py", days=365)

        b = next(f for f in result.functions if f.name == "b")
        assert (b.revisions, b.lines_added, b.lines_deleted) == (1, 2, 0)


class TestUnsupportedLanguage:
    @pytest.fixture
    def zig_repo(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        for i in range(2):
            (tmp_path / "x.zig").write_text(f"pub fn f() usize {{\n    return {i};\n}}\n")
            _run(["git", "add", "."], tmp_path)
            _run(["git", "commit", "-m", f"step {i}"], tmp_path)
        return tmp_path

    def test_xray_file_reports_skip_instead_of_guessing(self, zig_repo):
        result = xray_file(zig_repo, "x.zig", days=365)
        assert result.functions == []
        assert result.skipped == "unsupported language"

    def test_top_hotspot_pass_records_skip(self, zig_repo):
        from black_box_unlock.analysis import run_analysis

        result = run_analysis(zig_repo, days=365, include_ci=False, xray_top=5)
        zig = next(f for f in result.files if f.path == "x.zig")
        assert zig.xray_skipped == "unsupported language"
        assert zig.xray_failed is False
        assert zig.functions == []
        assert result.summary.xrayed_files == 0


class TestUnparseableSnapshot:
    @pytest.fixture
    def deep_repo(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        deep = "1" + "+1" * 50000  # ast.parse hits its recursion limit on this
        for i in range(2):
            (tmp_path / "gen.py").write_text(f"def f():\n    x = {i}\n    return {deep}\n")
            _run(["git", "add", "."], tmp_path)
            _run(["git", "commit", "-m", f"step {i}"], tmp_path)
        return tmp_path

    def test_recursion_error_does_not_abort_xray(self, deep_repo):
        result = xray_file(deep_repo, "gen.py", days=365)
        assert result.revisions_analyzed == 2
        assert [f.name for f in result.functions] == ["f"]
        # the creation hunk has no header context, so only the edit is attributable
        assert result.functions[0].revisions == 1

    def test_unparseable_snapshot_has_explicit_null_score(self, deep_repo):
        f = xray_file(deep_repo, "gen.py", days=365).functions[0]
        assert f.complexity is None
        assert f.hotspot_score is None
        assert f.score_unavailable_reason == "current snapshot could not be parsed"
        dumped = f.model_dump(mode="json")
        assert dumped["hotspot_score"] is None and dumped["complexity"] is None


class TestXrayHardeningAndLanguages:
    def test_git_color_and_noprefix_configs_do_not_break_xray(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        (tmp_path / "old.py").write_text("def handle():\n    return 1\n")
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", "init"], tmp_path)
        _run(["git", "mv", "old.py", "new.py"], tmp_path)
        (tmp_path / "new.py").write_text("def handle():\n    return 2\n")
        _run(["git", "commit", "-am", "rename and edit"], tmp_path)

        _run(["git", "config", "color.ui", "always"], tmp_path)
        _run(["git", "config", "diff.noprefix", "true"], tmp_path)
        result = xray_file(tmp_path, "new.py", days=365)

        assert result.revisions_analyzed == 2
        assert [(f.name, f.revisions) for f in result.functions] == [("handle", 2)]

    def test_empty_file_creation_stops_history_from_deleted_predecessor(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        (tmp_path / "m.py").write_text("def old_fn():\n    return 1\n")
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", "v1"], tmp_path)
        _run(["git", "rm", "m.py"], tmp_path)
        _run(["git", "commit", "-m", "delete"], tmp_path)
        (tmp_path / "m.py").write_text("")
        _run(["git", "add", "m.py"], tmp_path)
        _run(["git", "commit", "-m", "create empty"], tmp_path)
        (tmp_path / "m.py").write_text("def old_fn():\n    return 2\n")
        _run(["git", "commit", "-am", "populate"], tmp_path)

        result = xray_file(tmp_path, "m.py", days=365)

        assert result.revisions_analyzed == 1
        assert [(f.name, f.revisions) for f in result.functions] == [("old_fn", 1)]

    def test_javascript_and_typescript_are_xrayed_via_custom_xfuncname(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        (tmp_path / "app.ts").write_text(
            "export function processOrder(x: number) {\n  return x + 1;\n}\n"
        )
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", "init"], tmp_path)
        (tmp_path / "app.ts").write_text(
            "export function processOrder(x: number) {\n  return x + 2;\n}\n"
        )
        _run(["git", "commit", "-am", "update"], tmp_path)

        result = xray_file(tmp_path, "app.ts", days=365)

        assert result.skipped is None
        assert result.revisions_analyzed == 2
        fn = next(f for f in result.functions if f.name == "processOrder")
        assert (fn.start_line, fn.end_line, fn.revisions) == (1, 3, 2)
        assert fn.complexity == 1.0
        assert fn.hotspot_score == 2.0

    def test_go_and_rust_receive_spans_and_complexity(self, tmp_path):
        _run(["git", "init", "-b", "main"], tmp_path)
        _run(["git", "config", "user.email", "t@example.com"], tmp_path)
        _run(["git", "config", "user.name", "Tester"], tmp_path)
        (tmp_path / "srv.go").write_text(
            "package main\nfunc (s *Server) Handle(x int) int {\n\tif x > 0 {\n\t\treturn x\n\t}\n\treturn 0\n}\n"
        )
        (tmp_path / "lib.rs").write_text(
            "pub struct Engine;\nimpl Engine {\n    pub fn run<'a>(&self, s: &'a str) -> usize {\n        if !s.is_empty() {\n            return s.len();\n        }\n        0\n    }\n}\n"
        )
        _run(["git", "add", "."], tmp_path)
        _run(["git", "commit", "-m", "init"], tmp_path)
        (tmp_path / "srv.go").write_text(
            (tmp_path / "srv.go").read_text().replace("return x", "return x + 1")
        )
        (tmp_path / "lib.rs").write_text(
            (tmp_path / "lib.rs").read_text().replace("s.len()", "s.len() + 1")
        )
        _run(["git", "commit", "-am", "edit"], tmp_path)

        go_fn = xray_file(tmp_path, "srv.go", days=365).functions[0]
        rs_fn = xray_file(tmp_path, "lib.rs", days=365).functions[0]
        assert (go_fn.name, go_fn.start_line, go_fn.end_line, go_fn.revisions) == (
            "Server.Handle",
            2,
            7,
            2,
        )
        assert go_fn.hotspot_score is not None and go_fn.hotspot_score > 0
        assert (rs_fn.name, rs_fn.start_line, rs_fn.end_line, rs_fn.revisions) == (
            "Engine.run",
            3,
            8,
            2,
        )
        assert rs_fn.hotspot_score is not None and rs_fn.hotspot_score > 0
