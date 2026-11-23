"""A signal handler on a coverage lock's holder thread can take the lock again."""

from __future__ import annotations

import os
import signal
import threading
from types import SimpleNamespace

import coverage
import pytest

from tests._coverage_locks import make_coverage_locks_reentrant


def _poll() -> None:
    """A call: a point at which CPython runs a pending signal handler."""


def test_a_handler_interrupting_the_lock_holder_takes_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracer = SimpleNamespace(lock=threading.Lock())
    collector = SimpleNamespace(data_lock=threading.Lock(), tracers=[tracer])
    current = SimpleNamespace(_collector=collector)
    monkeypatch.setattr(coverage.Coverage, "current", classmethod(lambda cls: current))
    make_coverage_locks_reentrant()
    taken: list[bool] = []

    def handler(*_: object) -> None:
        for lock in (collector.data_lock, tracer.lock):
            taken.append(lock.acquire(timeout=5))
            lock.release()

    previous = signal.signal(signal.SIGUSR1, handler)
    try:
        with collector.data_lock, tracer.lock:
            os.kill(os.getpid(), signal.SIGUSR1)
            _poll()
    finally:
        signal.signal(signal.SIGUSR1, previous)

    assert taken == [True, True]


@pytest.mark.parametrize(
    "current",
    [
        None,
        SimpleNamespace(_collector=None),
        SimpleNamespace(_collector=SimpleNamespace(data_lock=None, tracers=[SimpleNamespace()])),
    ],
)
def test_without_a_lock_to_swap_nothing_changes(
    current: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(coverage.Coverage, "current", classmethod(lambda cls: current))

    make_coverage_locks_reentrant()

    collector = getattr(current, "_collector", None)
    assert getattr(collector, "data_lock", None) is None
    assert not any(hasattr(tracer, "lock") for tracer in getattr(collector, "tracers", []))
