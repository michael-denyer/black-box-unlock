"""Unit tests for X-Ray patch parsing and attribution."""

from unittest.mock import patch

import pytest

from black_box_unlock.core.exceptions import InvalidRevisionError
from black_box_unlock.git.xray import (
    DIFF_DRIVERS,
    HEADER_ONLY_ATTRIBUTION,
    Hunk,
    _attribute_hunk,
    _attributes_content,
    _build_functions,
    _git_patch_log,
    _header_name,
    parse_patch_log,
)
from black_box_unlock.spans import FunctionSpan

PATCH = (
    "\x01aaa111\n"
    "diff --git a/mod.py b/mod.py\n"
    "index 111..222 100644\n"
    "--- a/mod.py\n"
    "+++ b/mod.py\n"
    "@@ -5,2 +5,3 @@ def alpha(a, b):\n"
    "+    x = 1\n"
    "@@ -20 +21,0 @@ def beta():\n"
    "-    gone = 1\n"
    "\x01bbb222\n"
    "diff --git a/mod.py b/mod.py\n"
    "Binary files a/mod.py and b/mod.py differ\n"
)


class TestParsePatchLog:
    def test_parses_commits_and_hunks(self):
        commits = parse_patch_log(PATCH)
        assert len(commits) == 1  # binary-only commit dropped
        assert commits[0].sha == "aaa111"
        assert commits[0].hunks[0] == Hunk(5, 2, 5, 3, "def alpha(a, b):")

    def test_omitted_count_defaults_to_one(self):
        commits = parse_patch_log("\x01c1\n@@ -5 +7 @@ def f():\n")
        h = commits[0].hunks[0]
        assert (h.old_count, h.new_count) == (1, 1)

    def test_deletion_hunk_zero_new_count(self):
        commits = parse_patch_log(PATCH)
        h = commits[0].hunks[1]
        assert h.new_count == 0 and h.old_count == 1

    def test_records_each_sides_path_across_a_rename(self):
        """A removed line that looks like a header after the first hunk does not move the path."""
        commits = parse_patch_log(
            "\x01ccc333\n"
            "diff --git a/old name.py b/new.py\n"
            "similarity index 90%\n"
            "rename from old name.py\n"
            "rename to new.py\n"
            "--- a/old name.py\t\n"
            "+++ b/new.py\n"
            "@@ -3 +2,0 @@ def f():\n"
            "--- a/decoy.py\n"
        )

        assert (commits[0].old_path, commits[0].new_path) == ("old name.py", "new.py")

    def test_new_file_has_no_parent_path(self):
        commits = parse_patch_log("\x01c1\n--- /dev/null\n+++ b/mod.py\n@@ -0,0 +1 @@\n")

        assert (commits[0].old_path, commits[0].new_path) == (None, "mod.py")


class TestAttributeHunk:
    SPANS = [FunctionSpan("alpha", 1, 10), FunctionSpan("beta", 12, 20)]

    def test_added_lines_apportioned_per_line(self):
        # hunk spans the gap: lines 9-13 -> 2 lines alpha, 2 lines beta, line 11 unowned
        hunk = Hunk(9, 5, 9, 5, "")
        out = _attribute_hunk(hunk, self.SPANS, self.SPANS)
        assert out == {"alpha": [2, 2], "beta": [2, 2]}

    def test_deletion_only_hunk_attributed_to_old_span(self):
        hunk = Hunk(15, 3, 14, 0, "")
        out = _attribute_hunk(hunk, self.SPANS, self.SPANS)
        assert out == {"beta": [0, 3]}

    def test_no_spans_falls_back_to_header(self):
        hunk = Hunk(5, 1, 5, 2, "def alpha(a, b):")
        assert _attribute_hunk(hunk, None, None) == {"alpha": [2, 1]}

    def test_line_outside_spans_dropped(self):
        hunk = Hunk(11, 0, 11, 1, "")
        assert _attribute_hunk(hunk, self.SPANS, self.SPANS) == {}


class TestHeaderName:
    def test_extracts_python_def_name(self):
        header = "def fetch_git_history(repo_path: Path) -> dict:"
        assert _header_name(header) == "fetch_git_history"

    def test_non_python_header_kept_trimmed(self):
        header = "func (s *Server) Handle(w http.ResponseWriter) {"
        assert _header_name(header) == header

    def test_empty_header_is_none(self):
        assert _header_name("") is None

    def test_extracts_ruby_singleton_method_names(self):
        assert _header_name("def self.create(x)") == "self.create"
        assert _header_name("def self.delete(y)") == "self.delete"
        assert _header_name("def valid?") == "valid?"


class TestAttributesContent:
    def test_maps_python_go_and_javascript(self):
        content = _attributes_content()
        assert "*.py diff=python" in content
        assert "*.go diff=golang" in content
        assert "*.js diff=javascript" in content
        assert "*.ts diff=javascript" in content
        assert DIFF_DRIVERS[".py"] == "python"
        assert DIFF_DRIVERS[".ts"] == "javascript"


class TestFunctionCouplingPairs:
    TOUCHED = {
        "alpha": {"c1", "c2", "c3", "c4"},
        "beta": {"c1", "c2", "c3"},
        "gamma": {"c4"},
        "vanished": {"c1", "c2"},
    }

    def test_pair_with_shared_revisions_and_ratio(self):
        from black_box_unlock.git.xray import _function_coupling

        pairs = _function_coupling(self.TOUCHED, {"alpha", "beta", "gamma"}, min_ratio=0.3)
        assert len(pairs) == 1
        p = pairs[0]
        assert (p.function_a, p.function_b) == ("alpha", "beta")
        assert p.shared_revisions == 3
        assert p.coupling_ratio == 1.0  # 3 / min(4, 3)

    def test_single_shared_revision_filtered(self):
        from black_box_unlock.git.xray import _function_coupling

        # alpha & gamma share only c4 -> below the floor of 2
        pairs = _function_coupling(self.TOUCHED, {"alpha", "gamma"}, min_ratio=0.0)
        assert pairs == []

    def test_threshold_filters_low_ratios(self):
        from black_box_unlock.git.xray import _function_coupling

        touched = {"a": {f"c{i}" for i in range(10)}, "b": {"c0", "c1", "c99x", "c98x"}}
        # shared=2, min revs=4 -> ratio 0.5
        assert _function_coupling(touched, {"a", "b"}, min_ratio=0.6) == []
        assert len(_function_coupling(touched, {"a", "b"}, min_ratio=0.5)) == 1

    def test_universe_restriction_excludes_vanished(self):
        from black_box_unlock.git.xray import _function_coupling

        # vanished shares 2 commits with alpha and beta but is not in the universe
        pairs = _function_coupling(self.TOUCHED, {"alpha", "beta"}, min_ratio=0.3)
        names = {p.function_a for p in pairs} | {p.function_b for p in pairs}
        assert "vanished" not in names

    def test_deterministic_order(self):
        from black_box_unlock.git.xray import _function_coupling

        touched = {
            "a": {"c1", "c2"},
            "b": {"c1", "c2"},
            "x": {"c3", "c4"},
            "y": {"c3", "c4"},
        }
        pairs = _function_coupling(touched, {"a", "b", "x", "y"}, min_ratio=0.3)
        assert [(p.function_a, p.function_b) for p in pairs] == [("a", "b"), ("x", "y")]


class TestAttributeHunkParentSide:
    OLD = [FunctionSpan("a", 1, 2), FunctionSpan("b", 5, 6)]
    NEW = [FunctionSpan("b", 1, 2)]

    def test_deleted_function_gets_the_deletion(self):
        hunk = Hunk(1, 4, 0, 0, "")
        assert _attribute_hunk(hunk, self.NEW, self.OLD) == {"a": [0, 2]}

    def test_deleted_lines_use_old_numbering_added_lines_use_new(self):
        hunk = Hunk(2, 1, 2, 2, "")
        new = [FunctionSpan("a", 1, 3)]
        old = [FunctionSpan("a", 1, 2)]
        assert _attribute_hunk(hunk, new, old) == {"a": [2, 1]}

    def test_unparseable_child_falls_back_to_header_for_added_lines(self):
        hunk = Hunk(1, 1, 1, 2, "def a():")
        assert _attribute_hunk(hunk, None, self.OLD) == {"a": [2, 1]}

    def test_unparseable_parent_falls_back_to_header_for_deleted_lines(self):
        hunk = Hunk(1, 2, 1, 1, "def b():")
        assert _attribute_hunk(hunk, self.NEW, None) == {"b": [1, 2]}

    def test_parsed_but_empty_spans_do_not_fall_back(self):
        hunk = Hunk(1, 1, 1, 1, "def a():")
        assert _attribute_hunk(hunk, [], []) == {}


class TestBuildFunctions:
    def test_header_only_attribution_has_no_complexity_or_score(self, tmp_path):
        """A language without span attribution gets null, never a misleading zero."""
        functions = _build_functions(
            tmp_path, "main.go", False, {"func main": [3, 1]}, {"func main": {"a", "b"}}
        )

        (main,) = functions
        assert main.revisions == 2
        assert main.complexity is None
        assert main.hotspot_score is None
        assert main.score_unavailable_reason == HEADER_ONLY_ATTRIBUTION


@patch("black_box_unlock.git.xray.run_git")
def test_git_patch_log_rejects_leading_dash_rev(mock_git, tmp_path):
    with pytest.raises(InvalidRevisionError):
        _git_patch_log(tmp_path, "src/a.py", 30, rev="--all", use_diff_drivers=False)

    mock_git.assert_not_called()
