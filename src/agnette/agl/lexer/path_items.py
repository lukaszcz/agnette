"""Path items: whether an item opening with a header word spells a path or an expression.

An item opening with ``import``, ``use``, ``export``, ``scope`` or ``end`` is a
module header or a region line when it has that word's header shape, and an
expression reading a binding of that name otherwise.  Two passes ask and must
never disagree: the layout filter, which joins no line ending a path item to the
next on a trailing operator (:mod:`agnette.agl.lexer.layout`), and soft-keyword
promotion (:mod:`agnette.agl.lexer.lexer`).  Both read :class:`OpenRegions` with
the item's tokens up to its boundary and its layout level.

The header shapes; where an expression reading is also well-formed, the header
reading stands:

- ``import`` and ``export``: a name follows, beginning a route, so a misspelt
  header is diagnosed as one;
- ``use``: a complete declaration, or a bare route (``use lib``), diagnosed as
  lacking its tail;
- ``scope``: exactly a ``::`` path;
- ``end``: exactly a ``::`` path, while a region is open at the item's layout level.
"""

from __future__ import annotations

from collections.abc import Sequence

from lark.lexer import Token

from agnette.agl.keywords import KW_AS, KW_END, KW_EXPORT, KW_HIDING, KW_IMPORT, KW_SCOPE, KW_USE
from agnette.agl.lexer.operators import scanner_token_type
from agnette.agl.lexer.tokens import (
    COMMA,
    DCOLON,
    END,
    EXPORT,
    IMPORT,
    LBRACE,
    LSQB,
    NAME,
    OP_NAME,
    RBRACE,
    SCOPE,
    SLASH,
    STAR,
    USE,
)

#: Words whose item may spell a path.
PATH_ITEM_WORDS = frozenset({KW_IMPORT, KW_USE, KW_EXPORT, KW_SCOPE, KW_END})

_MEMBER_TYPES = frozenset({NAME, OP_NAME})

_TYPES = {KW_IMPORT: IMPORT, KW_USE: USE, KW_EXPORT: EXPORT, KW_SCOPE: SCOPE, KW_END: END}


class OpenRegions:
    """The layout levels of the open regions, innermost last."""

    def __init__(self) -> None:
        self._levels: list[int] = []

    def item_type(self, item: Sequence[Token], level: int) -> str | None:
        """The type the first token of *item* is promoted to, ``None`` when it stays a name.

        *item* runs from a :data:`PATH_ITEM_WORDS` name at an item start to the
        item's boundary, exclusive; *level* is the item's layout level.
        """
        word, rest = str(item[0]), item[1:]
        if word in (KW_IMPORT, KW_EXPORT):
            is_header = bool(rest) and _kind(rest[0]) == NAME
        elif word == KW_USE:
            is_header = _is_use_header(rest)
        else:
            region_open = bool(self._levels) and self._levels[-1] == level
            is_header = (word == KW_SCOPE or region_open) and _is_scope_path(rest)
        return _TYPES[word] if is_header else None

    def close_item(self, item_type: str | None, level: int) -> None:
        """Record an item of *item_type* ending at *level*: a region line opens or closes one."""
        if item_type == SCOPE:
            self._levels.append(level)
        elif item_type == END:
            self._levels.pop()


def _kind(token: Token) -> str:
    return scanner_token_type(token.type)


def _is_scope_path(tokens: Sequence[Token]) -> bool:
    """Whether *tokens* are exactly a region path: names joined by ``::``.

    A qualifier may be a module route (``a/b::X``), which names no region: the
    line still reads as a region line, so the route is diagnosed there.
    """
    header = _Header(tokens)
    return bool(tokens) and _kind(tokens[0]) == NAME and header.scope_path() and header.done()


def _is_use_header(tokens: Sequence[Token]) -> bool:
    """Whether *tokens*, those after ``use``, are a declaration or a bare route.

    Every ``::`` is attached to the token after it and, unless it anchors the
    target in the current module, to the one before.  A current-module target
    with no further ``::`` needs an alias: ``use ::x`` alone declares nothing.
    """
    for position, token in enumerate(tokens):
        if _kind(token) == DCOLON and not (
            position + 1 < len(tokens)
            and token.end_pos == tokens[position + 1].start_pos
            and (position == 0 or tokens[position - 1].end_pos == token.start_pos)
        ):
            return False
    header = _Header(tokens)
    if header.take(DCOLON):
        if sum(_kind(token) in (DCOLON, KW_AS) for token in tokens) == 1:
            return False
        complete = header.use_tail()
    elif header.route():
        if header.done():
            return _kind(tokens[0]) == NAME
        complete = (header.take(DCOLON) and header.use_tail()) or (
            header.at(KW_AS) and header.alias()
        )
    else:
        return False
    return complete and header.hiding()


class _Header:
    """A cursor over the tokens of a path, one method per grammar rule.

    A method that reads its rule advances past it and returns ``True``; one that
    does not returns ``False``, possibly having advanced.
    """

    def __init__(self, tokens: Sequence[Token]) -> None:
        self._tokens = tokens
        self._index = 0

    def done(self) -> bool:
        return self._index == len(self._tokens)

    def at(self, *kinds: str, offset: int = 0) -> bool:
        index = self._index + offset
        return index < len(self._tokens) and _kind(self._tokens[index]) in kinds

    def take(self, *kinds: str) -> bool:
        if not self.at(*kinds):
            return False
        self._index += 1
        return True

    def _attached(self, offset: int) -> bool:
        """Whether the token at *offset* touches the one after it."""
        index = self._index + offset
        return self._tokens[index].end_pos == self._tokens[index + 1].start_pos

    def route(self) -> bool:
        """``[/]NAME (/NAME)*``, every pair attached."""
        if self.at(SLASH) and self.at(NAME, offset=1) and self._attached(0):
            self._index += 1
        if not self.take(NAME):
            return False
        while self.at(SLASH) and self.at(NAME, offset=1):
            if not (self._attached(-1) and self._attached(0)):
                break
            self._index += 2
        return True

    def scope_path(self) -> bool:
        """``(route ::)* NAME``, the ``::`` attached or not."""
        while True:
            start = self._index
            if not (self.route() and self.take(DCOLON)):
                self._index = start
                return self.take(NAME)

    def qualifiers(self) -> None:
        """Any qualifiers (``a::``, ``a/b::``), each a route attached to its ``::``."""
        while True:
            start = self._index
            if not (self.route() and self.at(DCOLON) and not self.at(LSQB, offset=1)):
                self._index = start
                return
            self._index += 1

    def member(self) -> bool:
        """A member name after any qualifiers."""
        self.qualifiers()
        return self.take(*_MEMBER_TYPES)

    def alias(self) -> bool:
        """An optional ``as name``."""
        return not self.take(KW_AS) or self.take(*_MEMBER_TYPES)

    def _brace_entries(self) -> bool:
        """``entry, …}`` after a ``{``, a trailing comma allowed."""
        while not self.take(RBRACE):
            entry = self.take(STAR) or self._braces_or_member()
            if not entry or not (self.take(COMMA) or self.at(RBRACE)):
                return False
        return True

    def use_tail(self) -> bool:
        """The target after a route's ``::``: a member, ``*`` or a member list."""
        self.qualifiers()
        return self.take(STAR) or self._braces_or_member()

    def _braces_or_member(self) -> bool:
        """A member list, or a member with an optional alias."""
        if self.take(LBRACE):
            return self._brace_entries()
        return self.member() and self.alias()

    def hiding(self) -> bool:
        """An optional ``hiding`` clause ending the header."""
        if self.done():
            return True
        if not (self.at(NAME) and str(self._tokens[self._index]) == KW_HIDING):
            return False
        self._index += 1
        while self.member():
            if self.done():
                return True
            if not self.take(COMMA):
                return False
        return False
