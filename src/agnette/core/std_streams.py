"""Standard streams of a process started without some of them; opens no file for good."""

from __future__ import annotations

import io
import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Literal


def open_closed_standard_streams() -> None:
    """Open the null device on each of descriptors 0-2 that is closed, with its ``sys`` stream.

    Otherwise a later ``open`` or pipe takes the number, which children then inherit or
    redirect as a standard stream, and the stream stays ``None``. Call it before importing
    anything else, as an import may open a file for good (``random`` does).
    """
    streams: tuple[tuple[str, Literal["r", "w"]], ...] = (
        ("stdin", "r"),
        ("stdout", "w"),
        ("stderr", "w"),
    )
    for descriptor, (name, mode) in enumerate(streams):
        try:
            os.fstat(descriptor)
        except OSError:
            # The lowest free descriptor, so this one.
            os.open(os.devnull, os.O_RDWR)
            os.set_inheritable(descriptor, True)
            setattr(sys, name, open(descriptor, mode, errors="replace", closefd=False))


def redirect_output(path: str | Path) -> None:
    """Send descriptors 1 and 2, and Python's streams over them, to the end of *path*."""
    sink = os.open(path, os.O_WRONLY | os.O_APPEND)
    for fd in (1, 2):
        os.dup2(sink, fd, inheritable=True)
    if sink in (1, 2):
        os.set_inheritable(sink, True)
    else:
        os.close(sink)
    sys.stdout = _write_through(1, "strict")
    sys.stderr = _write_through(2, "backslashreplace")


def _write_through(fd: int, errors: str) -> io.TextIOWrapper:
    """A text stream that holds nothing back: it keeps order with subprocesses, and survives."""
    raw = io.FileIO(fd, "w", closefd=False)
    return io.TextIOWrapper(raw, encoding="utf-8", errors=errors, write_through=True)
