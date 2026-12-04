"""Function span extraction: Python AST plus zero-dependency multi-language scanners."""

import ast
import re
from dataclasses import dataclass

_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)")
_TAB_SIZE = 4

SPAN_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
    ".mts": "javascript",
    ".cts": "javascript",
    ".go": "golang",
    ".rs": "rust",
    ".rb": "ruby",
    ".java": "clike",
    ".cs": "clike",
    ".dart": "clike",
    ".kt": "kotlin",
    ".swift": "swift",
    ".php": "php",
}

_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "elif",
        "for",
        "foreach",
        "while",
        "do",
        "switch",
        "case",
        "default",
        "catch",
        "try",
        "finally",
        "with",
        "return",
        "throw",
        "new",
        "delete",
        "typeof",
        "sizeof",
        "void",
        "await",
        "yield",
        "match",
        "loop",
        "select",
        "lock",
        "using",
        "synchronized",
        "super",
        "this",
        "class",
        "interface",
        "struct",
        "enum",
        "trait",
        "impl",
        "namespace",
        "package",
        "import",
        "export",
        "type",
        "where",
        "assert",
    }
)


@dataclass(frozen=True)
class _BraceRule:
    pattern: re.Pattern[str]
    name_group: int = 1
    fallback_name_group: int | None = None
    receiver_group: int | None = None
    accessor_group: int | None = None
    use_container_prefix: bool = True
    requires_container: bool = False
    reject_control_keywords: bool = False
    arrow_body: bool = False


@dataclass(frozen=True)
class _BraceLanguageSpec:
    container_re: re.Pattern[str] | None
    rules: tuple[_BraceRule, ...]


_BRACE_SPECS: dict[str, _BraceLanguageSpec] = {
    "javascript": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)\b"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\("
                )
            ),
            _BraceRule(
                re.compile(
                    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>"
                ),
                arrow_body=True,
            ),
            _BraceRule(
                re.compile(
                    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?function\b"
                )
            ),
            _BraceRule(
                re.compile(
                    r"^\s*(?:(?:public|private|protected|static|readonly|override|async)\s+)*(?:(get|set)\s+)?([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::[^{;]+)?\{"
                ),
                name_group=2,
                accessor_group=1,
                requires_container=True,
                reject_control_keywords=True,
            ),
        ),
    ),
    "golang": _BraceLanguageSpec(
        container_re=None,
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*func\s+(?:\(\s*\w*\s*\*?([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\("
                ),
                name_group=2,
                receiver_group=1,
                use_container_prefix=False,
            ),
        ),
    ),
    "rust": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:[A-Za-z_][\w:<>]*\s+for\s+)?([A-Za-z_]\w*)"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+(?:\"[^\"]*\"\s+)?)?fn\s+([A-Za-z_]\w*)\b"
                )
            ),
        ),
    ),
    "kotlin": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:(?:public|private|protected|internal|open|abstract|sealed|data|inner|enum|final)\s+)*(?:class|object|interface)\s+([A-Za-z_]\w*)\b"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:(?:public|private|protected|internal|override|open|final|suspend|inline|tailrec|operator|infix|external|actual|expect)\s+)*fun\s+(?:<[^>]*>\s+)?(?:([A-Za-z_]\w*)\.)?([A-Za-z_]\w*)\s*\("
                ),
                name_group=2,
                receiver_group=1,
            ),
        ),
    ),
    "swift": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:(?:public|private|fileprivate|internal|open|final)\s+)*(?:class|struct|enum|actor|extension|protocol)\s+([A-Za-z_]\w*)\b"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:(?:public|private|fileprivate|internal|open|static|class|override|mutating|nonmutating|final|async)\s+)*(?:func\s+([A-Za-z_]\w*)|(init)\b)"
                ),
                fallback_name_group=2,
            ),
        ),
    ),
    "php": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:(?:abstract|final|readonly)\s+)*(?:class|trait|interface|enum)\s+([A-Za-z_]\w*)\b"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+&?([A-Za-z_]\w*)\s*\("
                )
            ),
        ),
    ),
    "clike": _BraceLanguageSpec(
        container_re=re.compile(
            r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|sealed|partial|readonly|mixin|base)\s+)*(?:class|struct|interface|record|enum|extension)\s+([A-Za-z_]\w*)\b"
        ),
        rules=(
            _BraceRule(
                re.compile(
                    r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|virtual|override|async|extern|sealed|partial|synchronized|native|inline|const|factory|get|set)\s+)*"
                    r"(?:[A-Za-z_][\w<>,.\[\]?*\s&]*\s+)?([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\("
                ),
                reject_control_keywords=True,
            ),
        ),
    ),
}

_RUBY_CONTAINER_RE = re.compile(r"^\s*(?:class|module)\s+([A-Za-z_][\w:]*)")
_RUBY_DEF_RE = re.compile(r"^\s*def\s+([\w.]+[?!=]?)")
_RUBY_OPEN_RE = re.compile(r"^\s*(?:def|class|module|if|unless|case|while|until|for|begin)\b")
_RUBY_DO_RE = re.compile(r"\bdo\s*(?:\|[^|]*\|)?\s*$")
_RUBY_END_RE = re.compile(r"^\s*end\b")
_RUBY_SINGLE_LINE_END_RE = re.compile(r";\s*end\b|\bend\s*$")


@dataclass(frozen=True)
class FunctionSpan:
    """A function's extent in a source file (1-based, inclusive)."""

    name: str  # qualified: "Class.method", "outer.inner", or "func"
    start: int  # decorator-aware in the ast path
    end: int


class _SpanCollector:
    """Collect function spans while disambiguating duplicate names (#2, #3, ...)."""

    def __init__(self) -> None:
        self.spans: list[FunctionSpan] = []
        self._seen: dict[str, int] = {}

    def add(self, raw_name: str, start: int, end: int) -> str:
        count = self._seen.get(raw_name, 0) + 1
        self._seen[raw_name] = count
        name = raw_name if count == 1 else f"{raw_name}#{count}"
        self.spans.append(FunctionSpan(name, start, end))
        return name


def _python_span_name(node: ast.FunctionDef | ast.AsyncFunctionDef, prefix: str) -> str:
    """Build a qualified name, keeping @prop.setter / @prop.deleter distinct from @property."""
    base = f"{prefix}{node.name}"
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Attribute) and decorator.attr in {"setter", "deleter"}:
            return f"{base}.{decorator.attr}"
    return base


def python_spans(source: str) -> list[FunctionSpan]:
    """Extract exact function spans via ast.

    Raises:
        SyntaxError: If the source does not parse (e.g. Python 2).
    """
    tree = ast.parse(source)
    collector = _SpanCollector()

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                start = child.decorator_list[0].lineno if child.decorator_list else child.lineno
                name = collector.add(
                    _python_span_name(child, prefix), start, child.end_lineno or start
                )
                visit(child, f"{name}.")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return collector.spans


def indentation_spans(source: str) -> list[FunctionSpan]:
    """Detect def boundaries heuristically for source that ast cannot parse.

    Span = def line through the last non-blank line more indented than the def.
    Names are unqualified; decorators are not included in the span.
    """
    lines = source.splitlines()
    spans: list[FunctionSpan] = []
    for i, line in enumerate(lines, 1):
        m = _DEF_RE.match(line)
        if not m:
            continue
        def_indent = _indent_width(line)
        end = i
        for j in range(i + 1, len(lines) + 1):
            text = lines[j - 1]
            if not text.strip():
                continue
            if _indent_width(text) <= def_indent:
                break
            end = j
        spans.append(FunctionSpan(m.group(2), i, end))
    return spans


_NON_NEWLINE = re.compile(r"[^\n]")


def _build_mask_pattern(
    *, backticks: bool = False, hash_comments: bool = False, rust_chars: bool = False
) -> re.Pattern[str]:
    parts = [r"//[^\n]*", r"/\*[\s\S]*?(?:\*/|\Z)"]
    if hash_comments:
        parts.append(r"#[^\n]*")
    parts.append(r'"(?:\\[\s\S]|[^"\\])*(?:"|\Z)')
    if backticks:
        parts.append(r"`[^`]*(?:`|\Z)")
    parts.append(r"'(?:\\.|[^'\\])'" if rust_chars else r"'(?:\\[\s\S]|[^'\\\n])*(?:'|\n|\Z)")
    return re.compile("|".join(parts))


_MASK_PATTERNS: dict[tuple[bool, bool, bool], re.Pattern[str]] = {
    (bt, hc, rc): _build_mask_pattern(backticks=bt, hash_comments=hc, rust_chars=rc)
    for bt in (False, True)
    for hc in (False, True)
    for rc in (False, True)
}


def _strip_comments_and_strings(source: str, language: str) -> list[str]:
    """Mask string literals and comments with spaces while keeping line numbers intact."""
    pattern = _MASK_PATTERNS[
        (language in {"javascript", "golang"}, language == "php", language == "rust")
    ]
    return pattern.sub(lambda m: _NON_NEWLINE.sub(" ", m.group(0)), source).splitlines()


def _find_brace_end(stripped: list[str], start_idx: int) -> int | None:
    """Find the 0-based line index of the closing ``}`` for a declaration at ``start_idx``.

    Scans up to 8 lines ahead for the opening ``{``, aborting if a ``;`` appears
    before ``{`` at parenthesis depth 0 (interface signatures or prototypes).
    """
    open_line: int | None = None
    open_col = 0
    paren_depth = 0
    limit = min(len(stripped), start_idx + 8)
    for line_idx in range(start_idx, limit):
        line = stripped[line_idx]
        for col, ch in enumerate(line):
            if ch == "(":
                paren_depth += 1
            elif ch == ")" and paren_depth > 0:
                paren_depth -= 1
            elif ch == ";" and paren_depth == 0:
                return None
            elif ch == "{" and paren_depth == 0:
                open_line = line_idx
                open_col = col
                break
        if open_line is not None:
            break
    if open_line is None:
        return None

    depth = 0
    for line_idx in range(open_line, len(stripped)):
        segment = stripped[line_idx][open_col:] if line_idx == open_line else stripped[line_idx]
        for ch in segment:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return line_idx
    return None


def _find_statement_end(stripped: list[str], start_idx: int) -> int:
    """Find the end line for a single-expression JS/TS arrow function without braces."""
    paren = 0
    bracket = 0
    limit = min(len(stripped), start_idx + 8)
    for line_idx in range(start_idx, limit):
        for ch in stripped[line_idx]:
            if ch == "(":
                paren += 1
            elif ch == ")" and paren > 0:
                paren -= 1
            elif ch == "[":
                bracket += 1
            elif ch == "]" and bracket > 0:
                bracket -= 1
            elif ch == ";" and paren == 0 and bracket == 0:
                return line_idx
    return start_idx


def _match_brace_function(
    line: str, spec: _BraceLanguageSpec, container: str
) -> tuple[str, bool] | None:
    """Return ``(qualified_name, requires_braces)`` if ``line`` declares a function."""
    prefix = f"{container}." if container else ""
    for rule in spec.rules:
        if rule.requires_container and not container:
            continue
        m = rule.pattern.match(line)
        if not m:
            continue
        name = m.group(rule.name_group) or (
            m.group(rule.fallback_name_group) if rule.fallback_name_group is not None else ""
        )
        if not name or (rule.reject_control_keywords and name in _CONTROL_KEYWORDS):
            continue
        receiver = m.group(rule.receiver_group) if rule.receiver_group is not None else None
        owner = f"{receiver}." if receiver else (prefix if rule.use_container_prefix else "")
        accessor = m.group(rule.accessor_group) if rule.accessor_group is not None else None
        suffix = f".{accessor}" if accessor == "set" else ""
        requires_braces = True
        if rule.arrow_body:
            after = line[m.end() :].lstrip()
            requires_braces = after == "" or after.startswith("{")
        return f"{owner}{name}{suffix}", requires_braces
    return None


def brace_spans(source: str, language: str) -> list[FunctionSpan]:
    """Extract function spans for brace-delimited languages (JS/TS, Go, Rust, Java, etc.)."""
    spec = _BRACE_SPECS.get(language)
    if spec is None:
        return []
    stripped = _strip_comments_and_strings(source, language)
    collector = _SpanCollector()
    containers: list[tuple[str, int]] = []  # (name, brace_depth_when_opened)
    depth = 0

    for idx, line in enumerate(stripped):
        active_container = containers[-1][0] if containers else ""
        matched_container = False
        if spec.container_re is not None and (cm := spec.container_re.match(line)):
            if "{" in line or (idx + 1 < len(stripped) and "{" in stripped[idx + 1]):
                containers.append((cm.group(1), depth + 1))
                matched_container = True

        if not matched_container:
            found = _match_brace_function(line, spec, active_container)
            if found is not None:
                raw_name, requires_braces = found
                end_idx = (
                    _find_brace_end(stripped, idx)
                    if requires_braces
                    else _find_statement_end(stripped, idx)
                )
                if end_idx is not None:
                    collector.add(raw_name, idx + 1, end_idx + 1)

        depth += line.count("{") - line.count("}")
        if depth < 0:
            depth = 0
        while containers and depth < containers[-1][1]:
            containers.pop()

    return collector.spans


def ruby_spans(source: str) -> list[FunctionSpan]:
    """Extract ``def ... end`` function spans for Ruby files."""
    lines = source.splitlines()
    collector = _SpanCollector()
    containers: list[tuple[str, int]] = []  # (name, block_depth)
    open_defs: list[tuple[str, int, int]] = []  # (raw_name, start_line, block_depth)
    depth = 0

    for lineno, raw_line in enumerate(lines, 1):
        code = raw_line.split("#", 1)[0].rstrip()
        if not code.strip():
            continue

        if _RUBY_END_RE.match(code):
            if open_defs and open_defs[-1][2] == depth:
                raw_name, start, _ = open_defs.pop()
                collector.add(raw_name, start, lineno)
            if containers and containers[-1][1] == depth:
                containers.pop()
            depth = max(0, depth - 1)
            continue

        if cm := _RUBY_CONTAINER_RE.match(code):
            depth += 1
            if _RUBY_SINGLE_LINE_END_RE.search(code):
                depth -= 1
            else:
                containers.append((cm.group(1), depth))
            continue

        if dm := _RUBY_DEF_RE.match(code):
            prefix = ".".join(name for name, _ in containers)
            raw_name = f"{prefix}.{dm.group(1)}" if prefix else dm.group(1)
            # Ruby 3 endless method: `def foo(x) = x + 1` or single-line `def foo; 1; end`.
            if _RUBY_SINGLE_LINE_END_RE.search(code) or re.search(r"\)\s*=(?!=)", code):
                collector.add(raw_name, lineno, lineno)
            else:
                depth += 1
                open_defs.append((raw_name, lineno, depth))
            continue

        if _RUBY_OPEN_RE.match(code) or _RUBY_DO_RE.search(code):
            if not _RUBY_SINGLE_LINE_END_RE.search(code):
                depth += 1

    return collector.spans


def spans_for_language(language: str, source: str) -> list[FunctionSpan]:
    """Extract function spans for a supported ``SPAN_LANGUAGES`` identifier."""
    if language == "python":
        return python_spans(source)
    if language == "ruby":
        return ruby_spans(source)
    return brace_spans(source, language)


def span_at(spans: list[FunctionSpan], line: int) -> FunctionSpan | None:
    """Return the innermost span containing the line, or None."""
    best: FunctionSpan | None = None
    for s in spans:
        if s.start <= line <= s.end and (best is None or s.end - s.start < best.end - best.start):
            best = s
    return best


def _indent_width(line: str) -> int:
    expanded = line.expandtabs(_TAB_SIZE)
    return len(expanded) - len(expanded.lstrip(" "))
