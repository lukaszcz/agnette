"""Tests for the plain-name predicate in `agnette.agl.keywords`."""

from __future__ import annotations

import pytest

from agnette.agl.keywords import is_plain_name


@pytest.mark.parametrize(
    "name", ("radius", "ask-prompt", "do-it-now?", "or", "not", "Circle", "exec$", "ask$")
)
def test_is_plain_name_accepts_ordinary_and_soft_keyword_spellings(name: str) -> None:
    assert is_plain_name(name)


@pytest.mark.parametrize(
    "name", ("if", "let", "catch", "finally", "true", "false", "null", "trait", "instance", "")
)
def test_is_plain_name_rejects_reserved_words(name: str) -> None:
    assert not is_plain_name(name)


@pytest.mark.parametrize("text", ("1abc", "a b", "a::b", "-a", "$"))
def test_is_plain_name_rejects_non_identifiers(text: str) -> None:
    assert not is_plain_name(text)
