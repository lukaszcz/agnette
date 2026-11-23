"""Make coverage's locks reentrant, so that a signal handler cannot deadlock on one.

Coverage's code-start callback takes non-reentrant locks. A handler that runs while it holds
one (a terminated AgL child's SIGTERM, say) starts code of its own, which re-enters the
callback on the held lock, or raises between an acquire and its ``try``, leaking the lock:
either way the thread's next first-run code object deadlocks. Every process the suite
measures therefore swaps coverage's locks for reentrant ones, which the holder's thread
re-takes. Holding signals while locked would cost a mask change per first-run code object.
Forked children inherit the swapped locks.
"""

from __future__ import annotations

import threading

import coverage


def make_coverage_locks_reentrant() -> None:
    """Swap the running coverage's collector and tracer locks for reentrant ones.

    Call once per process, after coverage has started measuring; without it, does nothing.
    """
    current = coverage.Coverage.current()
    collector = None if current is None else current._collector
    if collector is None:
        return
    if collector.data_lock is not None:
        collector.data_lock = threading.RLock()
    for tracer in collector.tracers:
        if hasattr(tracer, "lock"):
            tracer.lock = threading.RLock()
