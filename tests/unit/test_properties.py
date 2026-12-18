"""Property-based tests for span extraction and the validation statistics."""

import keyword

import pytest
from hypothesis import assume, event, given, settings
from hypothesis import strategies as st

from black_box_unlock.spans import (
    SPAN_LANGUAGES,
    FunctionSpan,
    brace_spans,
    indentation_spans,
    python_spans,
    span_at,
    spans_for_language,
)
from black_box_unlock.validation import permutation_p, score_ranking, spearman_rho

PROPERTY = settings(max_examples=150, deadline=None)

identifiers = st.from_regex(r"[a-z][a-z0-9_]{0,7}", fullmatch=True).filter(
    lambda name: not keyword.iskeyword(name)
)


# --- Python: the indentation fallback against the ast oracle -----------------


@st.composite
def python_modules(draw, depth: int = 0, indent: str = "") -> list[str]:
    """Generate a module of nested defs and classes with simple bodies."""
    lines: list[str] = []
    for _ in range(draw(st.integers(min_value=1, max_value=3))):
        kind = draw(st.sampled_from(["stmt", "def", "def", "class"] if depth < 3 else ["stmt"]))
        if kind == "stmt":
            lines.append(f"{indent}{draw(identifiers)} = {draw(st.integers(0, 99))}")
            continue
        keyword = "class" if kind == "class" else draw(st.sampled_from(["def", "async def"]))
        signature = "" if kind == "class" else "()"
        lines.append(f"{indent}{keyword} {draw(identifiers)}{signature}:")
        lines.extend(draw(python_modules(depth=depth + 1, indent=indent + "    ")))
        if draw(st.booleans()):
            lines.append("")
    return lines


@PROPERTY
@given(python_modules())
def test_indentation_spans_match_ast_on_parseable_python(lines):
    source = "\n".join(lines) + "\n"
    expected = sorted(
        (s.start, s.end, s.name.split(".")[-1].split("#")[0]) for s in python_spans(source)
    )
    assert sorted((s.start, s.end, s.name) for s in indentation_spans(source)) == expected


# --- Brace languages: spans known by construction ----------------------------

FUNCTION_LINE = {
    "javascript": "function {name}() {{",
    "golang": "func {name}() {{",
    "rust": "fn {name}() {{",
    "kotlin": "fun {name}() {{",
    "swift": "func {name}() {{",
    "php": "function {name}() {{",
    "clike": "void {name}() {{",
}

# Braces and comment markers inside strings and comments must not move a span.
payload = st.text(alphabet="{}()/;* abc", max_size=12)


@st.composite
def noise_lines(draw) -> str:
    text = draw(payload)
    return draw(
        st.sampled_from(
            [
                f'x = "{text}";',
                f"// {text}",
                # No "/" inside, so the payload cannot close the comment early.
                f"/* {text.replace('/', '')} */",
                "y = 1;",
            ]
        )
    )


@st.composite
def brace_sources(draw):
    language = draw(st.sampled_from(sorted(FUNCTION_LINE)))
    lines: list[str] = []
    expected: list[tuple[int, int]] = []
    in_class = language == "clike"
    if in_class:
        lines.append("class Box {")
    for _ in range(draw(st.integers(min_value=1, max_value=4))):
        lines.extend(draw(st.lists(noise_lines(), max_size=2)))
        start = len(lines) + 1
        # The prefix keeps names clear of every language's keywords.
        name = "fn_" + draw(identifiers)
        lines.append(FUNCTION_LINE[language].format(name=name))
        lines.extend("    " + line for line in draw(st.lists(noise_lines(), max_size=4)))
        lines.append("}")
        expected.append((start, len(lines)))
    if in_class:
        lines.append("}")
    return language, "\n".join(lines) + "\n", expected


@PROPERTY
@given(brace_sources())
def test_brace_spans_ignore_braces_in_strings_and_comments(case):
    language, source, expected = case
    assert [(s.start, s.end) for s in brace_spans(source, language)] == expected


# --- Every scanner: robust on arbitrary text ---------------------------------

non_python = sorted(set(SPAN_LANGUAGES.values()) - {"python"})


# Lines of declaration openers, closers and delimiters mixed with random text,
# so the scanners find spans whose bounds the test can check.
DELIMITER_LINES = ["}", "end", "def g():", "class C {", '"{', "/* {", "*/ }", "// }", "# {"]


@st.composite
def messy_sources(draw):
    language = draw(st.sampled_from(non_python))
    opener = FUNCTION_LINE.get(language, "def f").format(name="f")
    line = st.one_of(
        st.just(opener),
        st.sampled_from(DELIMITER_LINES),
        st.text(max_size=12),
    )
    indented = st.builds(str.__add__, st.sampled_from(["", "    "]), line)
    return language, "\n".join(draw(st.lists(indented, max_size=30)))


@PROPERTY
@given(messy_sources())
def test_scanners_return_spans_inside_the_file_for_any_text(case):
    language, source = case
    line_count = len(source.splitlines())
    spans = [*spans_for_language(language, source), *indentation_spans(source)]
    event(f"spans found: {bool(spans)}")
    for span in spans:
        assert 1 <= span.start <= span.end <= line_count


@PROPERTY
@given(
    st.lists(st.tuples(st.integers(1, 50), st.integers(0, 20)), max_size=8),
    st.integers(-5, 80),
)
def test_span_at_returns_a_smallest_containing_span(ranges, line):
    spans = [FunctionSpan(f"f{i}", start, start + width) for i, (start, width) in enumerate(ranges)]
    containing = [s for s in spans if s.start <= line <= s.end]
    found = span_at(spans, line)
    if not containing:
        assert found is None
    else:
        assert found in containing
        assert found.end - found.start == min(s.end - s.start for s in containing)


# --- Validation statistics ---------------------------------------------------

values = st.lists(st.floats(-1e6, 1e6, allow_nan=False), min_size=2, max_size=40)


@PROPERTY
@given(st.data())
def test_spearman_matches_the_closed_form_without_ties(data):
    xs = data.draw(st.lists(st.integers(-1000, 1000), min_size=2, max_size=40, unique=True))
    ys = data.draw(
        st.lists(st.integers(-1000, 1000), min_size=len(xs), max_size=len(xs), unique=True)
    )
    n = len(xs)
    rank = lambda v: {x: i + 1 for i, x in enumerate(sorted(v))}  # noqa: E731
    rx, ry = rank(xs), rank(ys)
    d2 = sum((rx[x] - ry[y]) ** 2 for x, y in zip(xs, ys, strict=True))
    expected = 1 - 6 * d2 / (n * (n * n - 1))
    assert spearman_rho([float(x) for x in xs], [float(y) for y in ys]) == pytest.approx(expected)


@PROPERTY
@given(st.data())
def test_spearman_is_bounded_symmetric_and_rank_based(data):
    xs = data.draw(values)
    ys = data.draw(
        st.lists(st.floats(-1e6, 1e6, allow_nan=False), min_size=len(xs), max_size=len(xs))
    )
    rho = spearman_rho(xs, ys)
    assume(rho is not None)
    assert -1 - 1e-9 <= rho <= 1 + 1e-9
    assert spearman_rho(ys, xs) == pytest.approx(rho)
    assert spearman_rho(xs, [-y for y in ys]) == pytest.approx(-rho)
    # Doubling is exact in binary floats, so it keeps every rank and rho cannot change.
    assert spearman_rho([x * 2 for x in xs], ys) == rho


@st.composite
def rankings(draw):
    n = draw(st.integers(min_value=1, max_value=40))
    paths = [f"f{i}.py" for i in range(n)]
    scores = {p: float(draw(st.integers(0, 4))) for p in paths}
    touches = {p: draw(st.integers(0, 5)) for p in paths}
    return scores, touches


@PROPERTY
@given(rankings(), st.randoms())
def test_top_decile_share_ignores_path_names(ranking, rng):
    scores, touches = ranking
    names = list(scores)
    renamed = dict(zip(names, rng.sample(names, len(names)), strict=True))
    result = score_ranking(scores, touches)
    relabeled = score_ranking(
        {renamed[p]: s for p, s in scores.items()}, {renamed[p]: t for p, t in touches.items()}
    )
    if result.top_decile_share is None:
        assert sum(touches.values()) == 0
        assert relabeled.top_decile_share is None
    else:
        assert 0 <= result.top_decile_share <= 1 + 1e-12
        assert relabeled.top_decile_share == pytest.approx(result.top_decile_share)


@PROPERTY
@given(
    st.lists(st.floats(0, 1), min_size=1, max_size=50),
    st.floats(0, 1),
    st.floats(0, 1),
)
def test_permutation_p_is_a_valid_one_sided_p_value(draws, a, b):
    low, high = sorted((a, b))
    p_low, p_high = permutation_p(low, draws), permutation_p(high, draws)
    assert 0 < p_high <= p_low <= 1
    assert p_high >= 1 / (len(draws) + 1)
