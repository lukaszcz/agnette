"""Shared native frames retain multiline owners, not rejected children."""

import pytest

from agnette.agl.highlight.agl_grammar import AGL_GRAMMAR
from agnette.agl.highlight.categories import Category
from agnette.agl.highlight.grammar_eval import evaluate
from tests._highlight_helpers import FRAME_CASES, character_categories


@pytest.mark.parametrize("source, word, category", FRAME_CASES)
def test_multiline_owner_survives_child_recovery(
    source: str, word: str, category: Category
) -> None:
    colors = character_categories(source, evaluate(AGL_GRAMMAR, source))
    start = source.index(word)
    assert colors[start : start + len(word)] == [category] * len(word)
    final = source.rfind("let")
    if final >= 0:
        assert colors[final : final + 3] == [Category.KEYWORD] * 3
