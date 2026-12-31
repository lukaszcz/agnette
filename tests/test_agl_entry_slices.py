"""A module's top-level entries are read off its one lex and parse, as scanning each would."""

from __future__ import annotations

from typing import cast

import pytest
from lark.lexer import Token

from agnette.agl.lexer import LexedSource, lex_replay, lex_source
from agnette.agl.lexer.positions import LineIndex, entry_padding
from agnette.agl.parser import entry_slices, parse_program_seeded, parse_program_tree

_SOURCES = {
    "plain": "let a = 1\nlet b = a + 1\nb\n",
    "same-line": "let a = 1; let b = 2\nlet c = a; b\n",
    "indented": "def f(x: int) -> int =\n  let y = x + 1\n  if y > 2 => y else => 0\n\nf(2)\n",
    "attributes": '@!doc("m")\n@!allow("x")\nlet a = 1\ndef g() -> int =\n  a\n',
    "scope": "scope S\n  def q() = 9\n\n  scope T\n    let k = 3\n  end T\nend S\n\nS::q()\n",
    "comments": "let a = 1 # one\n# alone\n\n\nlet b = 2 # two\n",
    "records": "record P\n  x: int\nenum E =\n  | A\n  | B(v: int)\nlet p = P(1)\n",
    "base-indented": "  let a = 1\n  let b = a\n  def f() -> int =\n    b\n",
    "tab": "let a = 1\ndef f() -> int =\n\t1\nlet b = 2\ndef g() -> int =\n\t\t2\n",
    "same-line-tab": "let a = 1; let\tb = 2\nlet c = 3\n",
    "spaced-qualifier": "let a = 1\nlet b = app/config ::x\nlet c = 3\nlet d = a::y\n",
    "text": 'let s = "a {1 + 1} b"\nlet t = $"x {s}"\nlet u = $\n  raw\n  more\n',
}


def _position(token: Token) -> tuple[str, str, int, int, int, int, int | None, int | None]:
    return (
        token.type,
        str(token),
        cast(int, token.start_pos),
        cast(int, token.end_pos),
        cast(int, token.line),
        cast(int, token.column),
        token.end_line,
        token.end_column,
    )


def _parsed(source: str) -> tuple[LexedSource, list[tuple[int, int]]]:
    """The one lex and program parse of *source*, and its entries' ranges as a load has them."""
    lexed = lex_source(source)
    with lex_replay(lexed):
        tree = parse_program_tree(source)
    return lexed, tree.entry_ranges(LineIndex(source))


def _slices(lexed: LexedSource, spans: list[tuple[int, int]]) -> list[LexedSource]:
    """The entries *spans* of *lexed* read off its pass, padded as a load pads them."""
    lines = LineIndex(lexed.text)
    paddings = [entry_padding(lines, start, lexed.base) for start, _ in spans]
    return entry_slices(lexed, spans, lines, paddings)


@pytest.mark.parametrize("name", sorted(_SOURCES))
def test_an_entry_read_off_the_file_is_the_entry_scanned_and_parsed(name: str) -> None:
    source = _SOURCES[name]
    lexed, spans = _parsed(source)

    slices = _slices(lexed, spans)

    assert len(slices) == len(spans)
    for (start, end), read in zip(spans, slices):
        text = source[start:end]
        scanned = lex_source(text)
        assert read.text == text
        assert [
            (t.type, str(t), t.start_pos, t.end_pos, t.line, t.column) for t in read.tokens
        ] == [(t.type, str(t), t.start_pos, t.end_pos, t.line, t.column) for t in scanned.tokens]
        assert read.tab_warnings == scanned.tab_warnings
        assert read.spaced_qualifiers == scanned.spaced_qualifiers
        with lex_replay(read):
            from_slice = parse_program_seeded(text, start_id=5)
        assert repr(from_slice) == repr(parse_program_seeded(text, start_id=5))


def test_an_entry_of_several_items_carries_their_parse() -> None:
    source = "let a = 1; let b = a\nlet c = 3\n"
    lexed, ranges = _parsed(source)

    slices = _slices(lexed, ranges)

    for (start, end), read in zip(ranges, slices):
        text = source[start:end]
        with lex_replay(read):
            from_slice = parse_program_seeded(text, start_id=0)
        assert repr(from_slice) == repr(parse_program_seeded(text, start_id=0))
        assert "start" in read.parses


def test_every_entry_of_a_large_file_is_read_off_it() -> None:
    # Reading the whole file for each entry would overrun the suite's CPU ceiling.
    source = "".join(
        f"def f{i}() -> int =\n\t{i}\nlet q{i} = app/config ::x{i}\n" for i in range(2500)
    )
    lexed, spans = _parsed(source)

    slices = _slices(lexed, spans)

    assert [read.text for read in slices] == [source[start:end] for start, end in spans]
    scanned = lex_source(slices[-1].text)
    assert [_position(token) for token in slices[-1].tokens] == [
        _position(token) for token in scanned.tokens
    ]
    assert slices[-1].spaced_qualifiers == scanned.spaced_qualifiers != ()
    assert slices[-2].tab_warnings == lex_source(slices[-2].text).tab_warnings != ()


@pytest.mark.parametrize(
    ("source", "ranges"),
    [
        (
            "let a = 1\ndef f() -> int =\n  let y = a\n  y + 1\n\nlet b = f()\n",
            [(0, 9), (10, 46), (48, 59)],
        ),
        (
            "let a = 1\ndef f() -> int =\n  case a of\n    | 1 =>\n      2 # note\nlet b = f()\n",
            [(0, 9), (10, 64), (65, 76)],
        ),
    ],
    ids=["newline-after", "comment-last"],
)
def test_an_entry_ending_in_an_indented_block_is_read_without_the_newline_after_it(
    source: str, ranges: list[tuple[int, int]]
) -> None:
    lexed, _ = _parsed(source)

    slices = _slices(lexed, ranges)

    for (start, end), read in zip(ranges, slices):
        text = source[start:end]
        with lex_replay(read):
            from_slice = parse_program_seeded(text, start_id=0)
        assert repr(from_slice) == repr(parse_program_seeded(text, start_id=0))
        assert "start" in read.parses


@pytest.mark.parametrize(
    "entry",
    [
        "def v() -> int =\n  $\n    line one\n    line two\n",
        'def v(n: int) -> int =\n  "a{n}"\n',
        'let v = """\nabc\n"""\n',
        'let v = """\nabc\n""" # c\n',
        "scope S\n  def q() -> int =\n    1\nend S # tail\n",
        "def v() -> int =\n  1 # c\n",
        "let a = 1\n",
        "let a = 1\n# c",
        "let a = 1 # t\n# c",
        "let a = 1; let b = 2\n# c",
        "scope S\n  let q = 1\nend S # t\n\n# c",
    ],
    ids=(
        "verbatim",
        "interpolation",
        "triple-quoted",
        "triple-quoted-comment",
        "scope-end",
        "comment",
        "plain",
        "comment-line",
        "comment-after-item",
        "items-comment-line",
        "scope-end-comment-line",
    ),
)
def test_an_entry_of_a_file_is_always_read_as_scanned_and_parsed(entry: str) -> None:
    source = f"let pre = 0\n{entry}\nlet post = 1\n"
    lexed, ranges = _parsed(source)
    start, end = ranges[1]
    text = source[start:end]

    read = _slices(lexed, ranges)[1]

    assert [_position(t) for t in read.tokens] == [_position(t) for t in lex_source(text).tokens]
    with lex_replay(read):
        from_slice = parse_program_seeded(text, start_id=0)
    assert repr(from_slice) == repr(parse_program_seeded(text, start_id=0))


def test_an_entry_after_a_tab_indented_lines_start_is_read_at_the_columns_scanning_it_gives() -> (
    None
):
    source = "\tlet a = 1\n\tlet b = a\n\tdef f() -> int =\n\t\tb\n"
    lexed, spans = _parsed(source)

    for (start, end), read in zip(spans, _slices(lexed, spans)):
        assert [_position(t) for t in read.tokens] == [
            _position(t) for t in lex_source(source[start:end]).tokens
        ]
