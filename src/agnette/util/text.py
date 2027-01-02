"""Shared text helpers for AgM.

This is a small, dependency-free leaf module so that *both* the lexer
(``agnette.agl.lexer.scanner``) and lowering/runtime diagnostics
can share the universal-newline normalization without either depending on the
other (the eval pass must never import the lexer — see ``agl/CLAUDE.md``).
The prose helpers are here for the same reason: every help surface that
summarizes authored documentation — the ``agm`` overview, a command group's
listing, ``agm pkg info`` — renders it identically without depending on each
other.
"""

from __future__ import annotations

import json
import textwrap
from collections.abc import Callable, Iterable
from itertools import chain, islice

from agnette.util.unicode import visible_text

__all__ = [
    "character_name",
    "close_names",
    "first_paragraph",
    "index_out_of_range",
    "keys_clause",
    "format_description_column",
    "keep_indented_paragraphs",
    "matching_candidates",
    "name_clause",
    "normalize_newlines",
    "one_of",
    "quoted",
    "with_known_names",
]

#: Columns of blank left margin every listed entry carries, and the gap
#: separating an entry's name from its description.
_INDENT = 2
_GAP = 2


def normalize_newlines(text: str) -> str:
    """Convert CRLF and lone CR line endings to LF (universal-newline style).

    Every ``\\r\\n`` and every lone ``\\r`` becomes a single ``\\n``.  The
    scanner normalizes its source at entry; span offsets index into this
    normalized text, so the evaluator must normalize identically before slicing
    source by offset.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def sentence_case(text: str) -> str:
    """*text* with its first character capitalized, as messages begin."""
    return text[:1].upper() + text[1:]


def error_clause(sentence: str) -> str:
    """Return *sentence* as it reads after ``error: ``: uncapitalized, without its period."""
    return f"{sentence[:1].lower()}{sentence[1:].removesuffix('.')}"


def counted(count: int, noun: str) -> str:
    """Spell *count* of a regular English *noun*: ``1 argument``, ``2 arguments``."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def one_of(alternatives: Iterable[str]) -> str:
    """Spell the non-empty *alternatives* of an expectation: ``a``, ``a or b``, ``a, b or c``."""
    *rest, last = alternatives
    return " or ".join(filter(None, (", ".join(rest), last)))


def keys_clause(container: str, count: int, keys: Iterable[str]) -> str:
    """Return the clause, led by ``; ``, listing the *count* rendered *keys* of *container*.

    Empty for more than twelve keys, of which none is rendered; a long key is cut short.
    """
    if count > _LISTED_KEYS:
        return ""
    listed = ", ".join(bounded(key, limit=_LISTED_KEY_LENGTH) for key in keys)
    return f"; the {container} has {listed}" if listed else f"; the {container} is empty"


def index_out_of_range(kind: str, index: int, length: int, *, last: int | None = None) -> str:
    """Say that *index* misses a *kind* of *length*, and which indexes it has.

    *last* is the highest valid index, by default that of the last element.
    """
    highest = length - 1 if last is None else last
    valid = f"; valid indexes are {-length} to {highest}" if highest >= 0 else ""
    return f"{kind} index {index} out of range for length {length}{valid}"


def character_name(ch: str) -> str:
    """Name *ch* for a diagnostic: quoted if it prints as itself, else by code point."""
    return f"'{ch}'" if ch.isprintable() and not ch.isspace() else f"U+{ord(ch):04X}"


def quoted(text: str) -> str:
    """Single-quote *text* for a diagnostic, spelling each unprintable character ``<U+XXXX>``."""
    return "'" + "".join(ch if ch.isprintable() else f"<U+{ord(ch):04X}>" for ch in text) + "'"


def first_paragraph(text: str) -> str:
    """Return *text*'s opening paragraph as one line.

    Lines up to the first blank one join with single spaces, so prose wrapped
    across source lines reads as a whole sentence where a listing has room for
    one line only. Returns the empty text when *text* holds no prose.
    """
    paragraph: list[str] = []
    for line in normalize_newlines(text).split("\n"):
        stripped = line.strip()
        if not stripped:
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    return " ".join(paragraph)


#: Click's marker line: the paragraph it opens is printed without rewrapping.
_CLICK_VERBATIM = "\b"


def keep_indented_paragraphs(text: str) -> str:
    """Return authored help *text* for Click, keeping every indented block's layout.

    Click rewraps each paragraph of help text into one flowing block. A
    paragraph holding an indented line — an example, a list, a table — is
    opened with Click's verbatim marker so it prints as written, while prose
    still wraps to the terminal. The text's common indentation is removed first.
    Idempotent: a paragraph already opened with the marker is left as it is.
    """
    paragraphs: list[list[str]] = [[]]
    for line in textwrap.dedent(normalize_newlines(text)).split("\n"):
        if line.strip():
            paragraphs[-1].append(line)
        elif paragraphs[-1]:
            paragraphs.append([])
    return "\n\n".join(
        "\n".join(
            [_CLICK_VERBATIM, *lines]
            if lines[0] != _CLICK_VERBATIM and any(line[:1].isspace() for line in lines)
            else lines
        )
        for lines in paragraphs
        if lines
    )


def format_description_column(entries: Iterable[tuple[str, str]], *, width: int) -> list[str]:
    """Render ``(name, description)`` *entries* as an aligned two-column listing.

    Descriptions start at one column, shared by every entry, and wrap under
    themselves rather than against the left margin. A description is never
    split mid-word, so one narrower than a single word simply overruns
    *width*; an entry without one lists its name alone.
    """
    listing = tuple(entries)
    if not listing:
        return []
    column = _INDENT + max(len(name) for name, _ in listing) + _GAP
    lines: list[str] = []
    for name, description in listing:
        head = f"{' ' * _INDENT}{name.ljust(column - _INDENT - _GAP)}{' ' * _GAP}"
        if not description:
            lines.append(head.rstrip())
            continue
        wrapped = textwrap.wrap(
            description,
            width=max(width - column, 1),
            break_long_words=False,
            break_on_hyphens=False,
        )
        lines.append(head + wrapped[0])
        lines.extend(" " * column + line for line in wrapped[1:])
    return lines


#: Characters of a payload (agent output, command text) a message quotes.
EXCERPT_LIMIT = 200

#: Keys a missing-key message lists at most, and the characters it shows of each.
_LISTED_KEYS = 12
_LISTED_KEY_LENGTH = 60


def _omitted(text: str, limit: int) -> str:
    """Return the note counting what a cut of *text* to *limit* characters drops."""
    return "" if len(text) <= limit else f" ... ({len(text) - limit} more characters)"


def bounded(text: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Return *text* cut to *limit* characters, with the omitted count."""
    return visible_text(text[:limit]) + _omitted(text, limit)


def quoted_excerpt(text: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Return *text* as one JSON string, cut to *limit* characters with the omitted count."""
    return visible_text(json.dumps(text[:limit], ensure_ascii=False)) + _omitted(text, limit)


def quoted_tail(text: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Quote the end of *text* on one line, counting what it drops; empty when *text* is blank.

    The end of a failed process's stderr usually says why it failed.
    """
    text = text.strip()
    if not text:
        return ""
    earlier = len(text) - limit
    cut = "" if earlier <= 0 else f"({earlier} characters before) "
    return f"{cut}{visible_text(json.dumps(text[-limit:], ensure_ascii=False))}"


def matching_candidates(candidates: Iterable[str], prefix: str) -> tuple[str, ...]:
    """Return the *candidates* starting with *prefix* and holding no line break."""
    return tuple(
        candidate
        for candidate in candidates
        if candidate.startswith(prefix) and "\n" not in candidate and "\r" not in candidate
    )


#: Names a message lists before it counts the rest, and the longest name it looks for a match to.
_LISTED_NAMES = 12
#: The most spellings offered for a mistyped name, not counting case and word separators.
_CLOSE_SPELLINGS = 3
_MATCHED_NAME_LENGTH = 64


def _spelling_key(name: str) -> str:
    """Fold the case and word separator, which a mistyped *name* often has wrong."""
    return name.casefold().replace("_", "-")


def close_names(
    name: str, known: Iterable[str], accept: Callable[[str], bool] | None = None
) -> list[str]:
    """Return the *known* names spelled like *name*, closest first; none for an overlong *name*.

    Names differing in case and separators alone come in alphabetical order. Only names that
    *accept* takes count; it is asked of no name spelled otherwise.
    """
    if len(name) > _MATCHED_NAME_LENGTH:
        return []
    from difflib import get_close_matches

    spelled: dict[str, list[str]] = {}
    for candidate in dict.fromkeys(known, ""):
        spelled.setdefault(_spelling_key(candidate), []).append(candidate)
    if not spelled:
        return []
    alike = get_close_matches(_spelling_key(name), list(spelled), n=len(spelled), cutoff=0.7)
    accepted = (sorted(filter(accept, spelled[key])) for key in alike)
    return list(chain.from_iterable(islice(filter(None, accepted), _CLOSE_SPELLINGS)))


def name_clause(name: str, known: Iterable[str], label: str) -> str:
    """Return the clause telling what to write instead of the unknown *name*; empty if none.

    Suggests the *known* names spelled like *name*, or else lists them all after *label*
    (``known fields``), counting those past a dozen.
    """
    names = tuple(dict.fromkeys(known, ""))
    close = close_names(name, names)
    if close:
        return f"did you mean {one_of([quoted(candidate) for candidate in close])}?"
    if not names:
        return ""
    rest = len(names) - _LISTED_NAMES
    more = f" and {rest} more" if rest > 0 else ""
    return f"{label}: {', '.join(map(quoted, names[:_LISTED_NAMES]))}{more}"


def with_known_names(message: str, name: str, known: Iterable[str], label: str) -> str:
    """Return *message* on the unknown *name*, followed by its :func:`name_clause` if any.

    Names of more dot-separated words are listed after the others.
    """

    def words(candidate: str) -> int:
        return candidate.count(".")

    names = sorted(known, key=words)
    return "; ".join(filter(None, (message, name_clause(name, names, label))))
