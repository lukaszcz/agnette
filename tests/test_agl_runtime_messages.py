"""The shared wording helpers of runtime error messages."""

from __future__ import annotations

import json
from pathlib import Path

from agnette.agl.runtime.messages import (
    bounded,
    counted,
    os_error_text,
    quoted_excerpt,
    stderr_note,
)


def test_short_payload_is_quoted_whole() -> None:
    text = 'say "hi"\nnow'
    assert json.loads(quoted_excerpt(text)) == text


def test_long_payload_is_cut_and_counts_what_it_drops() -> None:
    excerpt = quoted_excerpt("ab" * 300, limit=10)
    quoted, _, note = excerpt.partition(" ... ")
    assert json.loads(quoted) == "ab" * 5
    assert "590" in note


def test_bounded_keeps_short_text_and_cuts_long_text() -> None:
    assert bounded("short", limit=10) == "short"
    assert bounded("x" * 30, limit=10).startswith("x" * 10 + " ")


def test_os_error_text_names_the_reason_and_path_without_errno_or_repr() -> None:
    path = Path("/nonexistent/dir")
    try:
        path.joinpath("file").read_text()
    except OSError as error:
        text = os_error_text(error)
    assert "/nonexistent/dir/file" in text
    assert "Errno" not in text and "PosixPath" not in text


def test_os_error_text_without_a_path_is_the_reason() -> None:
    assert os_error_text(OSError("disk on fire")) == "disk on fire"


def test_counted_agrees_in_number() -> None:
    assert counted(1, "attempt") == "1 attempt"
    assert counted(3, "attempt") == "3 attempts"


def test_stderr_note_quotes_the_end_of_stderr_on_one_line() -> None:
    assert stderr_note("  \n") == ""
    assert stderr_note("a\nb\n") == '; stderr: "a\\nb"'
    long = stderr_note("x" * 300 + "end", limit=10)
    assert long.endswith('"xxxxxxxend"')
    assert "293" in long
