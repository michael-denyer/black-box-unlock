"""Unit tests for function span extraction."""

import pytest

from black_box_unlock.spans import (
    FunctionSpan,
    brace_spans,
    indentation_spans,
    python_spans,
    ruby_spans,
    span_at,
)

SRC = """\
import os


@decorator
def top(a):
    return a


class Box:
    def method(self):
        def inner():
            return 1
        return inner


async def fetch():
    return 2
"""


class TestPythonSpans:
    def test_decorated_function_span_starts_at_decorator(self):
        spans = {s.name: s for s in python_spans(SRC)}
        assert spans["top"].start == 4  # @decorator line
        assert spans["top"].end == 6

    def test_method_gets_qualified_name(self):
        names = {s.name for s in python_spans(SRC)}
        assert "Box.method" in names

    def test_nested_function_qualified(self):
        names = {s.name for s in python_spans(SRC)}
        assert "Box.method.inner" in names

    def test_async_def_included(self):
        names = {s.name for s in python_spans(SRC)}
        assert "fetch" in names

    def test_syntax_error_raises(self):
        with pytest.raises(SyntaxError):
            python_spans("def broken(:\n")

    def test_property_getter_setter_and_deleter_stay_distinct(self):
        src = (
            "class Box:\n"
            "    @property\n"
            "    def val(self):\n"
            "        return self._v\n\n"
            "    @val.setter\n"
            "    def val(self, v):\n"
            "        self._v = v\n\n"
            "    @val.deleter\n"
            "    def val(self):\n"
            "        del self._v\n"
        )
        spans = {s.name: (s.start, s.end) for s in python_spans(src)}
        assert spans == {
            "Box.val": (2, 4),
            "Box.val.setter": (6, 8),
            "Box.val.deleter": (10, 12),
        }


class TestSpanAt:
    def test_innermost_span_wins(self):
        spans = python_spans(SRC)
        hit = span_at(spans, 11)  # inside inner()
        assert hit is not None and hit.name == "Box.method.inner"

    def test_line_outside_all_spans_returns_none(self):
        assert span_at(python_spans(SRC), 1) is None  # import line


class TestIndentationSpans:
    def test_finds_defs_with_block_extent(self):
        spans = {s.name: s for s in indentation_spans(SRC)}
        assert spans["top"].start == 5  # def line (no decorator awareness in fallback)
        assert spans["top"].end == 6
        assert "method" in spans  # unqualified in fallback

    def test_works_on_python2_print(self):
        src = "def f():\n    print 'hi'\n"
        spans = indentation_spans(src)
        assert spans[0] == FunctionSpan("f", 1, 2)


class TestMultiLanguageSpans:
    def test_javascript_and_typescript_functions_arrows_and_methods(self):
        src = (
            "export class OrderService {\n"
            "  async process(id: string): Promise<number> {\n"
            '    const fake = "} not a closing brace";\n'
            "    return id.length;\n"
            "  }\n"
            "}\n"
            "export const double = (x: number) => {\n"
            "  return x * 2;\n"
            "};\n"
            "const fmt = (v: number) => `${v}`;\n"
        )
        spans = {s.name: (s.start, s.end) for s in brace_spans(src, "javascript")}
        assert spans == {
            "OrderService.process": (2, 5),
            "double": (7, 9),
            "fmt": (10, 10),
        }

    def test_go_functions_and_receiver_methods(self):
        src = (
            "package main\n"
            "func (s *Server) Handle(x int) int {\n"
            "\treturn x + 1\n"
            "}\n"
            "func helper(y int) int {\n"
            "\treturn y\n"
            "}\n"
        )
        spans = {s.name: (s.start, s.end) for s in brace_spans(src, "golang")}
        assert spans == {"Server.Handle": (2, 4), "helper": (5, 7)}

    def test_rust_impl_methods_with_lifetimes(self):
        src = (
            "pub struct Engine;\n"
            "impl Engine {\n"
            "    pub fn run<'a>(&self, s: &'a str) -> usize {\n"
            "        s.len()\n"
            "    }\n"
            "}\n"
        )
        spans = {s.name: (s.start, s.end) for s in brace_spans(src, "rust")}
        assert spans == {"Engine.run": (3, 5)}

    def test_ruby_class_and_singleton_methods(self):
        src = (
            "class Svc\n"
            "  def self.create(x)\n"
            "    if x > 0\n"
            "      x + 1\n"
            "    end\n"
            "  end\n"
            "  def valid?\n"
            "    true\n"
            "  end\n"
            "end\n"
        )
        spans = {s.name: (s.start, s.end) for s in ruby_spans(src)}
        assert spans == {"Svc.self.create": (2, 6), "Svc.valid?": (7, 9)}

    def test_escaped_newline_in_single_quoted_string_preserves_line_numbers(self):
        source = "const s = 'hello\\\nworld';\nfunction after() {\n  return 1;\n}\n"
        spans = {s.name: (s.start, s.end) for s in brace_spans(source, "javascript")}
        assert spans == {"after": (3, 5)}
