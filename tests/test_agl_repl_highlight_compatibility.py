"""Styles of the REPL prompt lexer, plus its completion quote policy."""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import StyleAndTextTuples

from agnette.agl.highlight.categories import Category
from agnette.agl.highlight.lexical import lexical_spans
from agnette.agl.lexer import tokenize_recover
from agnette.agl.repl.console import AglCompleter, AglPromptLexer
from agnette.agl.repl.session import ReplSession
from tests._agl_corpus import lexical_corpus


def _styled_lines(source: str) -> list[StyleAndTextTuples]:
    """Return the prompt lexer's fragments for every line of *source*."""
    document = Document(source)
    get_line = AglPromptLexer().lex_document(document)
    return [get_line(line) for line in range(document.line_count)]


_CODE_STYLES = {
    Category.ATTRIBUTE: "class:agl.attribute",
    Category.BUILTIN_CALL: "class:agl.name",
    Category.COMMENT: "class:agl.comment",
    Category.CONSTRUCTOR: "class:agl.constructor",
    Category.ENV_HOLE: "class:agl.string",
    Category.INTERPOLATION: "class:agl.string",
    Category.KEYWORD: "class:agl.keyword",
    Category.KEYWORD_CONSTANT: "class:agl.keyword",
    Category.MODULE: "class:agl.name",
    Category.NAME: "class:agl.name",
    Category.NUMBER: "class:agl.number",
    Category.OPERATOR: "class:agl.operator",
    Category.OPERATOR_WORD: "class:agl.keyword",
    Category.PLACEHOLDER: "class:agl.operator",
    Category.PUNCTUATION: "class:agl.operator",
    Category.TEXT: "",
    Category.TYPE: "class:agl.type",
}
_LITERALS = {Category.STRING, Category.STRING_ESCAPE, Category.VERBATIM}


def _unexpected_styles(source: str) -> set[tuple[int, str, str]]:
    """The line, category and style of every character of *source* the prompt styles wrongly.

    Code reads in its category's style. A literal does on the line it starts on, and may be
    plain on later ones.
    """
    lines = [[style for style, text, *_ in line for _ in text] for line in _styled_lines(source)]
    styles = list(itertools.chain.from_iterable([*line, ""] for line in lines))[:-1]
    assert len(styles) == len(source)
    wrong = set()
    for start, end, category in lexical_spans(source):
        for offset in range(start, end):
            style = styles[offset]
            allowed = (
                {"class:agl.string", ""} if category in _LITERALS else {_CODE_STYLES[category]}
            )
            if source[offset] != "\n" and style not in allowed:
                wrong.add((source.count("\n", 0, offset) + 1, category.value, style))
    return wrong


def test_the_prompt_styles_programs_by_the_shared_highlighting() -> None:
    """The documentation shows every construct, but for a few added here."""
    sources = {name: source for name, source in lexical_corpus() if name.startswith("docs/")}
    sources["the rest"] = (
        'builtin def f(x: bool) -> bool\nlet b = true and false or true\nlet h = "%!${HOME}"\n'
    )
    unexpected = {
        name: wrong
        for name, source in sources.items()
        if not tokenize_recover(source)[1] and (wrong := _unexpected_styles(source))
    }
    assert unexpected == {}


def test_exact_fragment_goldens() -> None:
    expected = json.loads(Path(__file__).with_name("agl_repl_highlighting.json").read_text())
    for source, lines in expected.items():
        actual = _styled_lines(source)
        assert [[list(fragment) for fragment in line] for line in actual] == lines


@pytest.mark.parametrize(
    "source",
    [
        '"""\n  a%{x}b\n  c\n"""',
        "ask $\n  a%{x}b\n  c\n",
        "let x = 1\r\nlet y = 2\r",
        "let x = 1\n\nlet y = 2",
    ],
)
def test_multiline_fragments_preserve_every_character(source: str) -> None:
    lines = _styled_lines(source)
    assert "\n".join("".join(text for _, text in line) for line in lines) == source


def test_the_last_token_of_an_indented_block_is_styled() -> None:
    (*_, last_line) = _styled_lines("def f() -> int =\n  g(1)")

    assert last_line[-1] == ("class:agl.operator", ")")


def test_an_entry_with_an_error_stays_plain_although_it_ends_in_an_open_literal() -> None:
    lines = _styled_lines('"bad\\q"\nask $')

    assert [
        ("".join(text for _, text in line), {style for style, _ in line}) for line in lines
    ] == [
        ('"bad\\q"', {""}),
        ("ask $", {""}),
    ]


@pytest.mark.parametrize(
    ("source", "complete"),
    [
        ('ask $ "le', False),
        ('"bad\n#"\nle', True),
        ('"bad\n# still literal\nle', False),
        ('# "ignored"\nle', True),
        ('"%{\'unfinished}" le', True),
    ],
)
def test_completion_keeps_raw_quote_policy(source: str, complete: bool) -> None:
    completer = AglCompleter(ReplSession())
    completions = [c.text for c in completer.get_completions(Document(source), CompleteEvent())]
    assert ("let" in completions) == complete


@pytest.mark.parametrize(
    ("source", "line", "expected"),
    [
        ('"""\nabc\n"""', 1, [("", "abc")]),
        ('"""abc\ndef\nghi"""', 1, [("", "def")]),
        ("ask $\n  abc\n  def\n", 2, [("", "  def")]),
    ],
)
def test_multiline_token_is_only_presented_on_its_starting_line(
    source: str, line: int, expected: list[tuple[str, str]]
) -> None:
    assert _styled_lines(source)[line] == expected
