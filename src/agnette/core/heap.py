"""Cyclic-GC policy for a short-lived ``agm`` process.

Startup (imports, cached compiler artifacts, static passes) builds a large heap that lives
until exit; every collection while it grows rescans it and finds next to nothing.
"""

from __future__ import annotations

import gc

_deferred = [False]


def defer_collection() -> None:
    """Stop cyclic collection until :func:`resume_collection`."""
    gc.disable()
    _deferred[0] = True


def resume_collection() -> None:
    """Freeze the heap built so far and collect again, if :func:`defer_collection` stopped it.

    Called when evaluation starts, so a long run collects its own cycles without rescanning
    startup's; and before forking a process per test, as the children share the frozen heap.
    """
    if _deferred[0]:
        _deferred[0] = False
        gc.freeze()
        gc.enable()
