"""The cause text package errors append to a message that already names the operation."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.packages.errors import error_detail


def _decode_failure() -> UnicodeDecodeError:
    with pytest.raises(UnicodeDecodeError) as raised:
        b"\xff".decode("utf-8")
    return raised.value


@pytest.mark.parametrize(
    ("error", "at", "expected"),
    (
        (
            FileNotFoundError(2, "No such file or directory", "/store/a"),
            Path("/store/a"),
            "No such file or directory",
        ),
        (
            FileNotFoundError(2, "No such file or directory", "/store/a"),
            Path("/store"),
            "No such file or directory: /store/a",
        ),
        (PermissionError(13, "Permission denied"), None, "Permission denied"),
        (OSError("broken"), None, "broken"),
        (ValueError("bad value"), None, "bad value"),
    ),
)
def test_error_detail_states_the_cause_without_repeating_the_named_path(
    error: BaseException, at: Path | None, expected: str
) -> None:
    assert error_detail(error, at=at) == expected


def test_error_detail_names_an_undecodable_file() -> None:
    assert error_detail(_decode_failure()) == "file is not valid UTF-8 text"
