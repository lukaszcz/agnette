"""Shared highlighting test helpers and native-frame cases."""

from agnette.agl.highlight.categories import Category, Span

# Multiline owners that survive several successive rejected children.
SUCCESSIVE_FRAME_CASES = (
    ('"""%{1\ntail %{2\nmore\nend""" let after=3', "more", Category.STRING),
    ("'''%{1\ntail %{let n=2 + '%{3}'} %{4\nmore\nend''' let after=3", "more", Category.STRING),
    ('"""bad\\q\ntail %{2\nmore %{3\nend""" let after=3', "more", Category.STRING),
    ("$ \n  hi %{1\n  tail %{2\n  more\nlet after=3", "more", Category.VERBATIM),
    ("$\t\n\thi %{1\n\ttail %{2\n\tmore\nlet after=3", "more", Category.VERBATIM),
)

# (source, word, category of word) under shared native push/pop frames.
FRAME_CASES = (
    ('"%{ {1: 2} }tail" let x=1', "let", Category.KEYWORD),
    ('"""%{1\ntail""" let x=1', "tail", Category.STRING),
    ('"""bad\\q consumed"""\ntail\\n %{2} %${HOME}\n""" let x=1', "tail", Category.STRING),
    ('"bad\\q\nlet x=1', "let", Category.KEYWORD),
    ("$\n  hi %{1\n  tail\nlet x=1", "tail", Category.VERBATIM),
    *SUCCESSIVE_FRAME_CASES,
)


def character_categories(source: str, spans: list[Span]) -> list[Category]:
    """Expand *spans* to one category per character, asserting a total ordered partition."""
    result: list[Category] = []
    for start, end, category in spans:
        assert start == len(result)
        assert end > start
        result.extend([category] * (end - start))
    assert len(result) == len(source)
    return result
