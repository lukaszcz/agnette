"""Tests for ``$NAME`` environment references in text."""

from __future__ import annotations

import pytest

from agnette.util.env_refs import escape_env_refs, expand_env_refs

_VARIABLES = {"DIR": "/proj", "EMPTY": "", "NESTED": "$DIR", "A_1": "one"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("plain", "plain"),
        ("$DIR/notes/*.md", "/proj/notes/*.md"),
        ("${DIR}ect/$A_1", "/project/one"),
        ("$DIR$DIR", "/proj/proj"),
        ("[$EMPTY]", "[]"),
        ("$NESTED", "$DIR"),
        ("$MISSING/${MISSING}", "$MISSING/${MISSING}"),
        ("$DIRECTORY", "$DIRECTORY"),
        (r"\$DIR \${DIR} \$MISSING", "$DIR ${DIR} $MISSING"),
        (r"^a$ $5 $$ ${DIR:-x} ${DIR \$5", r"^a$ $5 $$ ${DIR:-x} ${DIR \$5"),
    ],
)
def test_expand_env_refs(text: str, expected: str) -> None:
    assert expand_env_refs(text, _VARIABLES) == expected


@pytest.mark.parametrize("text", ["plain", "feat/$DIR", "${DIR}$DIR", r"\$DIR", "$MISSING", "$5"])
def test_escaped_text_expands_to_itself(text: str) -> None:
    assert expand_env_refs(escape_env_refs(text), _VARIABLES) == text
