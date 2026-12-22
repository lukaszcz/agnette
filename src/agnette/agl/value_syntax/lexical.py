"""AgL literal lexical rules: text escapes, numbers, and template hole openers.

Pure functions over ``(source, offset)`` shared by the frontend scanner and the
value-syntax reader, so both scan literals identically. The reverse direction
lives here too: :func:`quote_text` and :func:`scalar_text` spell a value back
as the literal it came from, so every producer of AgL surface text — value
rendering, template interpolation, compile-time constant folding — agrees on
one spelling.
"""

from __future__ import annotations

import decimal
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Final

from agnette.agl.value_syntax.errors import ValueSyntaxError
from agnette.util.decimal import strip_trailing_zeros
from agnette.util.ident import IDENT_STOP, is_identifier_start
from agnette.util.interp import INTERP_TRIGGER
from agnette.util.text import character_name

# Each pair is (escape character, decoded literal character).  The pairs are
# bijective, so the encoder below can be derived from the same declaration.
_ESCAPE_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ('"', '"'),
    ("\\", "\\"),
    ("b", "\b"),
    ("f", "\f"),
    ("n", "\n"),
    ("r", "\r"),
    ("t", "\t"),
    (INTERP_TRIGGER, INTERP_TRIGGER),
)

# AgL accepts these JSON escape spellings but never emits them.
_DECODE_ONLY_ESCAPES: Final[tuple[tuple[str, str], ...]] = (("'", "'"), ("/", "/"))

ESCAPE_DECODE: Final[Mapping[str, str]] = dict((*_ESCAPE_PAIRS, *_DECODE_ONLY_ESCAPES))
ESCAPE_ENCODE: Final[Mapping[str, str]] = {
    literal: f"\\{escaped}" for escaped, literal in _ESCAPE_PAIRS
}

_QUOTE_MARK: Final[str] = "!"
QUOTED_EXPRESSION_OPEN: Final[str] = f"{INTERP_TRIGGER}{_QUOTE_MARK}{{"
_ENVIRONMENT_MARK: Final[str] = "${"

_HEX_DIGITS: Final[str] = "0123456789abcdefABCDEF"


def escape_interpolation_triggers(quoted: str) -> str:
    """Escape ``%`` in already-quoted string text for value syntax.

    Every hole opener starts with ``%``. A double-quoted JSON string and an AgL
    text literal share every other escape, so this is the only step turning one
    into the other.
    """
    return quoted.replace(INTERP_TRIGGER, ESCAPE_ENCODE[INTERP_TRIGGER])


def _escape_control(character: str) -> str:
    return ESCAPE_ENCODE.get(character) or f"\\u{ord(character):04x}"


def escape_controls(value: str) -> str:
    """Return *value* on one line, escaped as in a text literal.

    Only control characters (C0, DEL, C1) and the line and paragraph separators
    are escaped.
    """
    return "".join(
        _escape_control(character)
        if character < " " or "\x7f" <= character <= "\x9f" or character in "\u2028\u2029"
        else character
        for character in value
    )


def quote_text(value: str) -> str:
    """Return *value* as a double-quoted AgL text-literal surface form."""
    out: list[str] = []
    for character in value:
        if character < " ":
            out.append(_escape_control(character))
        elif character != INTERP_TRIGGER:
            out.append(ESCAPE_ENCODE.get(character, character))
        else:
            out.append(character)
    return f'"{escape_interpolation_triggers("".join(out))}"'


def scalar_text(value: int | decimal.Decimal | bool) -> str:
    """Return an int, decimal, or bool as its plain (unquoted) AgL spelling.

    A decimal drops trailing zeros without falling back to scientific
    notation, which AgL surface syntax does not spell. Rendering is
    context-free (:func:`~agnette.util.decimal.strip_trailing_zeros`), so it
    never rounds and never raises, however many significant digits *value*
    carries.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, decimal.Decimal):
        return format(strip_trailing_zeros(value), "f")
    return str(value)


def is_ascii_digit(ch: str) -> bool:
    """Return True iff *ch* is an ASCII digit (``0``-``9``)."""
    return "0" <= ch <= "9"


def _read_hex4(source: str, offset: int, pos: int) -> tuple[int, int]:
    """Read the 4 hex digits of a ``\\uXXXX`` escape at *pos*; return (value, end).

    *offset* is the escape's backslash, used only to anchor the raised span.
    """
    digits = ""
    for _ in range(4):
        if pos >= len(source):
            raise ValueSyntaxError("incomplete \\uXXXX escape", offset, pos)
        digit = source[pos]
        pos += 1
        if digit not in _HEX_DIGITS:
            raise ValueSyntaxError(
                f"invalid hex digit {character_name(digit)} in \\uXXXX escape", offset, pos
            )
        digits += digit
    return int(digits, 16), pos


def _try_low_surrogate(source: str, pos: int) -> tuple[int, int] | None:
    """Return (value, end) if a low-surrogate ``\\uXXXX`` escape starts at *pos*.

    Returns None for anything else (no ``\\u``, malformed digits, or a code
    point outside DC00-DFFF), without raising: the caller decides what that
    means for the escape it is completing.
    """
    if not source.startswith("\\u", pos):
        return None
    digits = source[pos + 2 : pos + 6]
    if len(digits) != 4 or any(digit not in _HEX_DIGITS for digit in digits):
        return None
    value = int(digits, 16)
    if not 0xDC00 <= value <= 0xDFFF:
        return None
    return value, pos + 6


def decode_escape(source: str, offset: int) -> tuple[str, int]:
    """Decode the backslash escape at *offset* in *source*.

    *offset* indexes the backslash. Returns (decoded text, offset just past the
    escape): an entry of the escape table or ``\\uXXXX``. ``\\uXXXX`` denotes a
    Unicode scalar value; an astral character is written as an adjacent UTF-16
    surrogate pair of two ``\\uXXXX`` escapes, as in JSON, and the pair decodes
    to one character with the offset landing just past both escapes.

    Raises :class:`ValueSyntaxError` for end-of-input after the backslash, an
    incomplete or invalid ``\\uXXXX``, an unknown escape, or a surrogate
    escape that is not part of such a pair (a high escape not immediately
    followed by a low one, or a low escape on its own).
    """
    pos = offset + 1
    if pos >= len(source):
        raise ValueSyntaxError("unexpected end of input after backslash", offset, pos)
    ch = source[pos]
    pos += 1
    if ch in ESCAPE_DECODE:
        return ESCAPE_DECODE[ch], pos
    if ch == "u":
        hi, pos = _read_hex4(source, offset, pos)
        if 0xDC00 <= hi <= 0xDFFF:
            raise ValueSyntaxError(f"lone low surrogate escape \\u{hi:04x}", offset, pos)
        if 0xD800 <= hi <= 0xDBFF:
            pair = _try_low_surrogate(source, pos)
            if pair is None:
                raise ValueSyntaxError(
                    f"high surrogate escape \\u{hi:04x} must be followed by a low "
                    "surrogate \\uXXXX escape",
                    offset,
                    pos,
                )
            lo, pos = pair
            return chr(0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)), pos
        return chr(hi), pos
    raise ValueSyntaxError(f"unknown escape sequence '\\{ch}'", offset, pos)


def scan_number(source: str, offset: int) -> tuple[bool, int]:
    """Scan ``[0-9]+`` or ``[0-9]+.[0-9]+`` (ASCII only) at *offset*.

    *offset* indexes the first digit. Returns (is_decimal, end offset).
    """
    end = offset
    while end < len(source) and is_ascii_digit(source[end]):
        end += 1
    if (
        end < len(source)
        and source[end] == "."
        and end + 1 < len(source)
        and is_ascii_digit(source[end + 1])
    ):
        end += 1
        while end < len(source) and is_ascii_digit(source[end]):
            end += 1
        return True, end
    return False, end


def scan_name(source: str, offset: int) -> int | None:
    """Return the end offset of the identifier starting at *offset*.

    Returns None if *offset* is not an identifier start.
    """
    if offset >= len(source) or not is_identifier_start(source[offset]):
        return None
    return identifier_end(source, offset)


def identifier_end(source: str, offset: int) -> int:
    """Return the end offset of the identifier known to start at *offset*."""
    end = offset + 1
    while end < len(source) and source[end] not in IDENT_STOP:
        end += 1
    return end


class HoleKind(Enum):
    """The kinds of template hole an opener can start.

    The quoted kinds shell-quote the rendered value of the hole they open.
    """

    EXPRESSION = "expression"
    ENVIRONMENT = "environment"
    QUOTED_EXPRESSION = "quoted-expression"
    QUOTED_ENVIRONMENT = "quoted-environment"


@dataclass(frozen=True, slots=True)
class HoleOpener:
    """A recognized template hole opener.

    ``length`` is the opener's width and ``value`` the text of the token that
    stands for it. An expression hole's opener ends at its ``{`` and ``value``
    is the opener spelling. An environment hole is complete at its opener:
    ``length`` covers the whole ``%${NAME}`` spelling and ``value`` is ``NAME``.
    """

    kind: HoleKind
    length: int
    value: str


def hole_opener(source: str, offset: int) -> HoleOpener | None:
    """Return the hole opener starting at *offset*, or None for ordinary text.

    Every opener starts with ``%``, optionally followed by ``!`` to quote. A
    ``%`` that begins no complete opener, such as ``%$`` without a valid
    ``{NAME}`` or ``%!`` without a hole, is ordinary text.
    """
    if not source.startswith(INTERP_TRIGGER, offset):
        return None
    quoted = source.startswith(_QUOTE_MARK, offset + len(INTERP_TRIGGER))
    body = offset + len(INTERP_TRIGGER) + (len(_QUOTE_MARK) if quoted else 0)
    if source.startswith("{", body):
        kind = HoleKind.QUOTED_EXPRESSION if quoted else HoleKind.EXPRESSION
        length = body + 1 - offset
        return HoleOpener(kind, length, source[offset : offset + length])
    return _environment_opener(source, offset, body, quoted)


def _environment_opener(source: str, offset: int, body: int, quoted: bool) -> HoleOpener | None:
    """Return the ``%${NAME}`` or ``%!${NAME}`` hole whose ``$`` is at *body*, if well formed."""
    if not source.startswith(_ENVIRONMENT_MARK, body):
        return None
    start = body + len(_ENVIRONMENT_MARK)
    end = scan_name(source, start)
    if end is None or source[end : end + 1] != "}":
        return None
    kind = HoleKind.QUOTED_ENVIRONMENT if quoted else HoleKind.ENVIRONMENT
    return HoleOpener(kind, end + 1 - offset, source[start:end])


__all__ = [
    "HoleKind",
    "HoleOpener",
    "QUOTED_EXPRESSION_OPEN",
    "decode_escape",
    "escape_controls",
    "hole_opener",
    "identifier_end",
    "is_ascii_digit",
    "quote_text",
    "scalar_text",
    "scan_name",
    "scan_number",
]
