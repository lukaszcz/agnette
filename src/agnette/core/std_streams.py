"""Standard streams of a process started without some of them; opens no file for good."""

from __future__ import annotations

import os
import sys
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
