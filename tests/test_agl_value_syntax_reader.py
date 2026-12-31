"""Tests for the AgL value-syntax reader: `agnette.agl.value_syntax.reader.read_value`."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agnette.agl.value_syntax.errors import ValueSyntaxError
from agnette.agl.value_syntax.nodes import (
    ArrayNode,
    BoolNode,
    CtorNode,
    DecimalNode,
    DictEntry,
    DictNode,
    IntNode,
    NullNode,
    TextNode,
    ValueArg,
)
from agnette.agl.value_syntax.reader import read_ctor_head, read_value

# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


def test_reads_int() -> None:
    node = read_value("42")
    assert node == IntNode(42, 0, 2)


def test_reads_negative_int() -> None:
    node = read_value("-7")
    assert node == IntNode(-7, 0, 2)


def test_reads_negative_decimal() -> None:
    node = read_value("-1.5")
    assert node == DecimalNode(Decimal("-1.5"), 0, 4)


def test_decimal_value_is_decimal_instance() -> None:
    node = read_value("3.25")
    assert isinstance(node, DecimalNode)
    assert node.value == Decimal("3.25")


@pytest.mark.parametrize(("source", "expected"), (("true", True), ("false", False)))
def test_reads_bool(source: str, expected: bool) -> None:
    node = read_value(source)
    assert node == BoolNode(expected, 0, len(source))


def test_reads_null() -> None:
    node = read_value("null")
    assert node == NullNode(0, 4)


@pytest.mark.parametrize("quote", ('"', "'"))
def test_reads_text_in_either_quote_style(quote: str) -> None:
    source = f"{quote}hello{quote}"
    node = read_value(source)
    assert node == TextNode("hello", 0, len(source))


def test_reads_text_escapes() -> None:
    node = read_value(r'"café \n \%{x} \%${X} ${x}"')
    assert isinstance(node, TextNode)
    assert node.value == "café \n %{x} %${X} ${x}"


@pytest.mark.parametrize(
    ("escaped", "value"),
    [
        ("\\uD83D\\uDE00", "\U0001f600"),
        ("\\uD800\\uDC00", "\U00010000"),
        ("\\uDBFF\\uDFFF", "\U0010ffff"),
        ("\\uD7FF", "\ud7ff"),
        ("\\uE000", "\ue000"),
    ],
    ids=["pair", "first-pair", "last-pair", "before-surrogates", "after-surrogates"],
)
def test_reads_an_escaped_character_around_the_surrogate_range(escaped: str, value: str) -> None:
    assert read_value(f'"{escaped}"') == TextNode(value, 0, len(escaped) + 2)


def test_array_with_trailing_comma_and_nesting() -> None:
    node = read_value("[1, [2, 3], 4,]")
    assert isinstance(node, ArrayNode)
    assert node.items[0] == IntNode(1, 1, 2)
    assert isinstance(node.items[1], ArrayNode)
    assert node.items[1].items == (IntNode(2, 5, 6), IntNode(3, 8, 9))
    assert node.items[2] == IntNode(4, 12, 13)


def test_empty_array() -> None:
    assert read_value("[]") == ArrayNode((), 0, 2)


def test_dict_with_quoted_text_keys_and_trailing_comma() -> None:
    node = read_value("{\"a\": 1, 'b': 2,}")
    assert isinstance(node, DictNode)
    assert [entry.key for entry in node.entries] == [TextNode("a", 1, 4), TextNode("b", 9, 12)]
    assert [entry.value for entry in node.entries] == [IntNode(1, 6, 7), IntNode(2, 14, 15)]


def test_dict_with_scalar_keys() -> None:
    node = read_value("{1: 0, -2: 0, 1.5: 0, true: 0}")
    assert isinstance(node, DictNode)
    k1, k2, k3, k4 = (entry.key for entry in node.entries)
    assert isinstance(k1, IntNode) and k1.value == 1
    assert isinstance(k2, IntNode) and k2.value == -2
    assert isinstance(k3, DecimalNode) and k3.value == Decimal("1.5")
    assert isinstance(k4, BoolNode) and k4.value is True


def test_dict_bare_name_key_is_a_constructor() -> None:
    node = read_value("{Red: 1}")
    assert isinstance(node, DictNode)
    assert node.entries[0].key == CtorNode(None, "Red", None, 1, 4)


def test_dict_qualified_and_record_constructor_keys() -> None:
    node = read_value("{Color::Red: 1, Point(x = 1, y = 2): 2}")
    assert isinstance(node, DictNode)
    first, second = (entry.key for entry in node.entries)
    assert isinstance(first, CtorNode)
    assert (first.qualifier, first.name, first.args) == ("Color", "Red", None)
    assert isinstance(second, CtorNode)
    assert second.name == "Point"
    assert second.args is not None
    assert len(second.args) == 2


def test_dict_nested_dict_values() -> None:
    node = read_value('{1: {"a": {2: 3}}}')
    assert isinstance(node, DictNode)
    inner = node.entries[0].value
    assert isinstance(inner, DictNode)
    assert inner.entries[0].key == TextNode("a", 5, 8)
    assert inner.entries[0].value == DictNode(
        (DictEntry(IntNode(2, 11, 12), IntNode(3, 14, 15), 11, 15),), 10, 16
    )


def test_empty_dict() -> None:
    assert read_value("{}") == DictNode((), 0, 2)


def test_bare_ctor_has_no_args() -> None:
    node = read_value("Circle")
    assert node == CtorNode(None, "Circle", None, 0, 6)


def test_empty_call_has_empty_args_tuple() -> None:
    node = read_value("Circle()")
    assert isinstance(node, CtorNode)
    assert node.args == ()


def test_positional_named_and_mixed_args() -> None:
    node = read_value("Circle(1, radius = 2)")
    assert isinstance(node, CtorNode)
    assert node.args is not None
    assert len(node.args) == 2
    assert node.args[0] == ValueArg(None, IntNode(1, 7, 8), 7, 8)
    assert node.args[1].name == "radius"
    assert node.args[1].value == IntNode(2, 19, 20)


def test_qualified_ctor() -> None:
    node = read_value("Shape::Rect(1, height = 2)")
    assert isinstance(node, CtorNode)
    assert node.qualifier == "Shape"
    assert node.name == "Rect"
    assert node.args is not None
    assert len(node.args) == 2


@pytest.mark.parametrize("name", ("ask-prompt", "do-it-now?", "exec$", "ask$"))
def test_ctor_names_with_hyphen_question_mark_and_dollar(name: str) -> None:
    node = read_value(name)
    assert node == CtorNode(None, name, None, 0, len(name))


def test_surrounding_whitespace_and_newlines_are_allowed() -> None:
    node = read_value("\n  \t 42 \n\t ")
    assert node == IntNode(42, 5, 7)


def test_nested_ctor_arguments() -> None:
    node = read_value("Line(from = Point(0, 0), to = Point(1, 1))")
    assert isinstance(node, CtorNode)
    assert node.args is not None
    assert isinstance(node.args[0].value, CtorNode)
    assert node.args[0].value.name == "Point"


def test_dict_without_trailing_comma() -> None:
    node = read_value('{"a": 1}')
    assert node == DictNode((DictEntry(TextNode("a", 1, 4), IntNode(1, 6, 7), 1, 7),), 0, 8)


def test_bare_dollar_brace_is_literal_text() -> None:
    """`${NAME}` without the `%` prefix is ordinary text."""
    node = read_value('"${HOME}"')
    assert node == TextNode("${HOME}", 0, 9)


@pytest.mark.parametrize("text", ["%${}", "%$", "%$HOME", "%${HOME }", "%${HOME"])
def test_malformed_environment_opener_is_literal_text(text: str) -> None:
    """`%${` only opens a hole when followed by `NAME}`; otherwise it is literal."""
    node = read_value(f'"{text}"')
    assert node == TextNode(text, 0, len(text) + 2)


@pytest.mark.parametrize("text", ["%!{x}", "%!${HOME}", "a %!{1}", "%!${HOME} b"])
def test_quoted_hole_openers_are_rejected_in_values(text: str) -> None:
    with pytest.raises(ValueSyntaxError, match="interpolation"):
        read_value(f'"{text}"')


@pytest.mark.parametrize("text", ["%!", "%!x", "%! {x}", "%!$", "%!${}", "%!${HOME"])
def test_malformed_quoted_opener_is_literal_value_text(text: str) -> None:
    assert read_value(f'"{text}"') == TextNode(text, 0, len(text) + 2)


def test_args_with_trailing_comma() -> None:
    node = read_value("Circle(1,)")
    assert isinstance(node, CtorNode)
    assert node.args == (ValueArg(None, IntNode(1, 7, 8), 7, 8),)


def test_positional_ctor_argument_without_equals() -> None:
    node = read_value("Wrap(Point)")
    assert isinstance(node, CtorNode)
    assert node.args is not None
    assert node.args[0].name is None
    assert node.args[0].value == CtorNode(None, "Point", None, 5, 10)


def test_whitespace_after_minus_is_insignificant() -> None:
    assert read_value("- 5") == IntNode(-5, 0, 3)


@pytest.mark.parametrize("source", ("Shape :: Rect", "Shape ::Rect", "Shape:: Rect"))
def test_whitespace_around_double_colon_is_insignificant(source: str) -> None:
    node = read_value(source)
    assert isinstance(node, CtorNode)
    assert node.qualifier == "Shape"
    assert node.name == "Rect"


def test_carriage_return_is_whitespace_between_tokens() -> None:
    node = read_value("[1,\r2]")
    assert isinstance(node, ArrayNode)
    assert node.items == (IntNode(1, 1, 2), IntNode(2, 4, 5))


@pytest.mark.parametrize("ch", ("\x0b", "\xa0", " "))
def test_exotic_space_like_characters_outside_text_are_errors(ch: str) -> None:
    with pytest.raises(ValueSyntaxError):
        read_value(f"{ch}5")


def test_raw_carriage_return_inside_text_is_an_error() -> None:
    with pytest.raises(ValueSyntaxError):
        read_value('"a\rb"')


def test_unterminated_dict_after_trailing_comma_has_in_range_offsets() -> None:
    source = '{"a": 1,'
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(source)
    error = exc_info.value
    assert 0 <= error.start <= error.end <= len(source)


@pytest.mark.own_thread
def test_deeply_nested_array_raises_value_syntax_error_not_recursion_error() -> None:
    source = "[" * 5000
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(source)
    error = exc_info.value
    assert 0 <= error.start <= error.end <= len(source)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    (
        '"unterminated',
        '"line one\nline two"',
        '"%{x}"',
        '"%${HOME}"',
        r'"\q"',
        r'"\${x}"',
        "if",
        "-",
        "-x",
        "[1 2]",
        '{"a": 1 "b": 2}',
        "1 2",
        "Shape::",
        "",
        "[1, 2",
        '{"a": 1',
        "Circle(1",
        "Circle(x",
        '"\\',
        '"\\u12',
        r'"\uXXXX"',
        '"\\uD800x"',
        '"\\uDC00x"',
        '"\\uDC00\\uD800"',
        '"\\uD800%{1}"',
        '"\\uD800"',
        "@",
        '{"a" 1}',
        "Shape::if",
        "Circle(1 2)",
        "Circle(if = 1)",
        '"%${',
        "{if: 1}",
        "{1 2}",
    ),
    ids=(
        "unterminated-text",
        "newline-in-text",
        "expr-interpolation-in-text",
        "env-interpolation-in-text",
        "unknown-escape",
        "escaped-dollar-brace",
        "keyword-as-ctor",
        "minus-without-digit",
        "minus-followed-by-name",
        "missing-comma-in-array",
        "missing-comma-in-dict",
        "trailing-garbage",
        "dcolon-without-name",
        "empty-input",
        "unclosed-array",
        "unclosed-dict",
        "unclosed-call",
        "unclosed-call-after-a-name",
        "backslash-at-eof-in-text",
        "incomplete-unicode-in-text",
        "invalid-hex-digit-in-text",
        "lone-high-surrogate-escape",
        "lone-low-surrogate-escape",
        "reversed-surrogate-pair-escape",
        "high-surrogate-before-hole",
        "high-surrogate-at-end-of-literal",
        "unexpected-character",
        "dict-missing-colon",
        "qualified-ctor-invalid-member",
        "args-missing-comma",
        "invalid-argument-name",
        "env-opener-at-eof-in-text",
        "dict-key-is-keyword",
        "dict-key-without-colon",
    ),
)
def test_read_value_rejects_malformed_input(source: str) -> None:
    with pytest.raises(ValueSyntaxError):
        read_value(source)


def test_unknown_escape_error_offsets_span_the_escape() -> None:
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(r'"\q"')
    error = exc_info.value
    assert (error.start, error.end) == (1, 3)


def test_lone_surrogate_escape_error_offsets_span_only_that_escape() -> None:
    source = '"\\uD800x"'
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(source)
    error = exc_info.value
    assert source[error.start : error.end] == "\\uD800"


@pytest.mark.parametrize(
    ("source", "got"),
    (
        ("[1 2]", "'2'"),
        ("{1 2}", "'2'"),
        ("{1", "end of input"),
        ("-x", "'x'"),
        ("-", "end of input"),
        ("A::", "end of input"),
        ("A::(", "'('"),
        ("1 x", "'x'"),
        ("", "end of input"),
        ("[1\x0b2]", "U+000B"),
        ("[1 '2]", "'''"),
    ),
)
def test_error_names_what_stood_where_something_else_was_expected(source: str, got: str) -> None:
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(source)
    assert got in exc_info.value.message


@pytest.mark.parametrize(
    ("source", "name"),
    (("\x0b5", "U+000B"), ('"\\u12 4"', "U+0020")),
    ids=("unexpected", "hex-digit"),
)
def test_an_offending_character_is_named_by_code_point_when_it_does_not_print(
    source: str, name: str
) -> None:
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value(source)
    assert name in exc_info.value.message
    assert "\\x" not in exc_info.value.message


def test_trailing_garbage_error_offsets_point_past_the_value() -> None:
    with pytest.raises(ValueSyntaxError) as exc_info:
        read_value("1 2")
    error = exc_info.value
    assert (error.start, error.end) == (2, 3)


# ---------------------------------------------------------------------------
# read_ctor_head
# ---------------------------------------------------------------------------


def test_read_ctor_head_unqualified() -> None:
    assert read_ctor_head("Circle(1)") == (None, "Circle")


def test_read_ctor_head_qualified() -> None:
    assert read_ctor_head("Shape::Square(side = 1)") == ("Shape", "Square")


def test_read_ctor_head_allows_whitespace_around_double_colon_and_before_paren() -> None:
    assert read_ctor_head("Shape :: Square (side = 1)") == ("Shape", "Square")


def test_read_ctor_head_allows_leading_whitespace() -> None:
    assert read_ctor_head("  \n Circle(1)") == (None, "Circle")


def test_read_ctor_head_bare_name() -> None:
    assert read_ctor_head("Circle") == (None, "Circle")
    assert read_ctor_head(" Shape :: Circle ") == ("Shape", "Circle")


def test_read_ctor_head_none_for_name_followed_by_other_text() -> None:
    assert read_ctor_head("Circle --flag") is None


def test_read_ctor_head_none_for_text_not_opening_with_a_name() -> None:
    assert read_ctor_head("(1)") is None


def test_read_ctor_head_none_for_malformed_qualifier_chain() -> None:
    assert read_ctor_head("Shape::(x)") is None
