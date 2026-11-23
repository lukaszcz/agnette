"""Keep signal handlers from deadlocking coverage or interrupting its save at ``os._exit``.

Coverage's code-start callback takes non-reentrant locks. A handler that runs while it holds
one (a terminated AgL child's SIGTERM, say) starts code of its own, which re-enters the
callback on the held lock, or raises between an acquire and its ``try``, leaking the lock:
either way the thread's next first-run code object deadlocks. The locks are therefore swapped
for reentrant ones, which the holder's thread re-takes. Holding signals while locked would
cost a mask change per first-run code object.

Coverage's ``_exit`` patch saves the process's data in Python. A handler that ends the process
there (a leaving child re-raising its SIGTERM) leaves a data file coverage cannot combine, so
the save runs with the handled signals held: a signal arriving meanwhile is never taken, and
the process ends with its own exit status. Forked children inherit both guards.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from typing import NoReturn

import coverage

from agnette.core.signals import held_signals


def make_coverage_signal_safe() -> None:
    """Guard the running coverage's locks and its ``os._exit`` save against signal handlers.

    Call once per process, after coverage has started measuring; without it, does nothing.
    """
    current = coverage.Coverage.current()
    collector = None if current is None else current._collector
    if current is None or collector is None:
        return
    if collector.data_lock is not None:
        collector.data_lock = threading.RLock()
    for tracer in collector.tracers:
        if hasattr(tracer, "lock"):
            tracer.lock = threading.RLock()
    if "_exit" in current.config.patch:
        os._exit = _exit_with_signals_held(os._exit)


def _exit_with_signals_held(exit_saving: Callable[[int], NoReturn]) -> Callable[[int], NoReturn]:
    def exit_with_signals_held(status: int) -> NoReturn:
        with held_signals():
            exit_saving(status)

    return exit_with_signals_held
