"""Character/style goldens for the REPL prompt lexer, plus its completion quote policy."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import StyleAndTextTuples

from agnette.agl.repl.console import AglCompleter, AglPromptLexer
from agnette.agl.repl.session import ReplSession
from tests._agl_corpus import lexical_corpus_batches


def _styled_lines(source: str) -> list[StyleAndTextTuples]:
    """Return the prompt lexer's fragments for every line of *source*."""
    document = Document(source)
    get_line = AglPromptLexer().lex_document(document)
    return [get_line(line) for line in range(document.line_count)]


@pytest.mark.parametrize("cases", lexical_corpus_batches(), ids=lambda cases: cases[0][0])
def test_parent_corpus_character_styles(cases: tuple[tuple[str, str], ...]) -> None:
    # Captured from 91132ba0, with qualified declaration styles corrected and the last token
    # of an indented block (no newline after it) styled.
    expected = json.loads(Path(__file__).with_name("agl_repl_corpus_styles.json").read_text())
    differences = []
    for name, source in cases:
        lines = _styled_lines(source)
        characters = [[(style, ch) for style, text in line for ch in text] for line in lines]
        signature = hashlib.sha256(json.dumps(characters, ensure_ascii=True).encode()).hexdigest()
        if signature != expected[name]:
            differences.append(name)
    assert not differences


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
