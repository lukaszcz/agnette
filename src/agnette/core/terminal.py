"""The width AgM's help wraps to; stdlib ``os`` and ``sys`` only, as every help request asks it."""

from __future__ import annotations

import os
import sys

#: The narrowest and widest help AgM renders, whatever the terminal reports: wide help grows
#: unreadable, and a very narrow one leaves no room for a description column.
_NARROWEST, _WIDEST = 40, 80


def help_width() -> int:
    """Return the column count help wraps to: the terminal's width, clamped.

    ``COLUMNS`` overrides the terminal, exactly as :func:`shutil.get_terminal_size` reads
    both for Click-rendered help, which Click clamps to the same widest width.
    """
    try:
        columns = int(os.environ["COLUMNS"])
    except (KeyError, ValueError):
        columns = 0
    if columns <= 0:
        stream = sys.__stdout__
        try:
            columns = 0 if stream is None else os.get_terminal_size(stream.fileno()).columns
        except (ValueError, OSError):
            # Closed, detached, or no terminal.
            pass
        columns = columns if columns > 0 else _WIDEST
    return max(min(columns, _WIDEST), _NARROWEST)
