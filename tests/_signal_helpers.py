"""Deterministic signal timing for tests of interruptible waits."""

from __future__ import annotations

import functools
import operator
import select
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import CodeType
from typing import Any
from unittest import mock

_MONITORING_TOOL = 3


def trip_signal_off_thread(number: signal.Signals) -> None:
    """Deliver *number* to a helper thread, which has finished when this returns.

    Python's C-level handler runs there (and writes the wakeup fd) while the main thread's
    blocking system call is not interrupted: the signal "arrived just before the call". The
    thread takes it even when it inherits a mask that holds it.
    """

    def deliver() -> None:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [number])
        signal.pthread_kill(threading.get_ident(), number)

    thread = threading.Thread(target=deliver)
    thread.start()
    thread.join()


class _TracedPoll:
    """A ``select.poll`` object that runs *before(call_index)* ahead of each ``poll``."""

    def __init__(self, real: select.poll, before: Callable[[int], None], calls: list[None]) -> None:
        self._real = real
        self._before = before
        self._calls = calls

    def register(self, fd: int, events: int) -> None:
        self._real.register(fd, events)

    def unregister(self, fd: int) -> None:
        self._real.unregister(fd)

    def poll(self, timeout: int | None = None) -> list[tuple[int, int]]:
        self._before(len(self._calls))
        self._calls.append(None)
        return self._real.poll(timeout)


def before_each_poll(before: Callable[[int], None]) -> mock._patch[Callable[[], _TracedPoll]]:
    """Run *before(call_index)* ahead of every ``poll`` of every ``select.poll`` object.

    The patch returned is a context manager; its ``start`` lasts for the rest of the process.
    """
    calls: list[None] = []
    real_poll = select.poll
    return mock.patch.object(select, "poll", lambda: _TracedPoll(real_poll(), before, calls))


@contextmanager
def signal_handler(
    number: signal.Signals, handler: Callable[[int, object], None] | signal.Handlers
) -> Iterator[None]:
    """Install *handler* (or a disposition) for *number* (main thread only); restore the old."""
    previous = signal.signal(number, handler)
    try:
        yield
    finally:
        signal.signal(number, previous)


@contextmanager
def monitoring(code: CodeType, callbacks: Mapping[int, Callable[..., Any]]) -> Iterator[None]:
    """Run each callback of *callbacks* (``sys.monitoring`` event → callback) on *code*'s events.

    A real signal sent from a callback has its Python handler run inside the callback, as one
    does inside a coverage tool's: a raising handler raises from the monitored instruction.
    """
    sys.monitoring.use_tool_id(_MONITORING_TOOL, "test signal injection")
    try:
        for event, callback in callbacks.items():
            sys.monitoring.register_callback(_MONITORING_TOOL, event, callback)
        events = functools.reduce(operator.or_, callbacks, 0)
        sys.monitoring.set_local_events(_MONITORING_TOOL, code, events)
        yield
    finally:
        sys.monitoring.set_local_events(_MONITORING_TOOL, code, 0)
        for event in callbacks:
            sys.monitoring.register_callback(_MONITORING_TOOL, event, None)
        sys.monitoring.free_tool_id(_MONITORING_TOOL)
