"""Shared wording of runtime error messages: bounded payloads, OS errors, counts."""

from __future__ import annotations

import json
import os

from agnette.util.unicode import visible_text

__all__ = [
    "EXCERPT_LIMIT",
    "bounded",
    "counted",
    "invalid_value_message",
    "os_error_text",
    "quoted_excerpt",
    "stderr_note",
]

#: Characters of a payload (agent output, command text) a message quotes.
EXCERPT_LIMIT = 200


def _omitted(text: str, limit: int) -> str:
    """Return the note counting what a cut of *text* to *limit* characters drops."""
    return "" if len(text) <= limit else f" ... ({len(text) - limit} more characters)"


def bounded(text: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Return *text* cut to *limit* characters, with the omitted count."""
    return text[:limit] + _omitted(text, limit)


def quoted_excerpt(text: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Return *text* as one JSON string, cut to *limit* characters with the omitted count."""
    return json.dumps(text[:limit], ensure_ascii=False) + _omitted(text, limit)


def stderr_note(stderr: str, *, limit: int = EXCERPT_LIMIT) -> str:
    """Return ``; stderr: "..."`` quoting the end of *stderr*, or nothing when it is blank.

    The end of a failed process's stderr usually says why it failed.
    """
    text = stderr.strip()
    if not text:
        return ""
    earlier = len(text) - limit
    cut = "" if earlier <= 0 else f"({earlier} characters before) "
    return f"; stderr: {cut}{json.dumps(text[-limit:], ensure_ascii=False)}"


def os_error_text(error: OSError) -> str:
    """Return *error*'s reason and path, without the errno or a Python ``repr``."""
    reason = error.strerror or str(error)
    filename: object = error.filename
    if isinstance(filename, (str, bytes, os.PathLike)):
        return f"{reason}: {visible_text(os.fsdecode(filename))}"
    return reason


def invalid_value_message(subject: str, origin: str | None, reason: object) -> str:
    """Word a rejected host or setting value of *subject*, naming its *origin* when known."""
    source = "" if origin is None else f" from {origin}"
    return f"Invalid value for {subject}{source}: {reason}"


def counted(count: int, noun: str) -> str:
    """Return ``"1 attempt"`` / ``"2 attempts"`` for *count* of a regular *noun*."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
