"""Signal handlers can neither deadlock coverage nor interrupt its save at ``os._exit``."""

from __future__ import annotations

import os
import signal
import threading
from types import SimpleNamespace

import coverage
import pytest

from tests._coverage_signals import make_coverage_signal_safe
from tests._timeouts import DEADLOCK_TIMEOUT


def _poll() -> None:
    """A call: a point at which CPython runs a pending signal handler."""


def _coverage(
    monkeypatch: pytest.MonkeyPatch, *, patch: list[str], tracers: list[object]
) -> SimpleNamespace:
    """Make a stand-in the running coverage; returns its collector."""
    collector = SimpleNamespace(data_lock=threading.Lock(), tracers=tracers)
    current = SimpleNamespace(_collector=collector, config=SimpleNamespace(patch=patch))
    monkeypatch.setattr(coverage.Coverage, "current", classmethod(lambda cls: current))
    return collector


def test_a_handler_interrupting_the_lock_holder_takes_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracer = SimpleNamespace(lock=threading.Lock())
    collector = _coverage(monkeypatch, patch=[], tracers=[tracer, SimpleNamespace()])
    make_coverage_signal_safe()
    taken: list[bool] = []

    def handler(*_: object) -> None:
        for lock in (collector.data_lock, tracer.lock):
            taken.append(lock.acquire(timeout=DEADLOCK_TIMEOUT))
            lock.release()

    previous = signal.signal(signal.SIGUSR1, handler)
    try:
        with collector.data_lock, tracer.lock:
            os.kill(os.getpid(), signal.SIGUSR1)
            _poll()
    finally:
        signal.signal(signal.SIGUSR1, previous)

    assert taken == [True, True]


@pytest.mark.parametrize("patched", [True, False])
def test_the_save_at_exit_runs_with_handled_signals_held(
    monkeypatch: pytest.MonkeyPatch, patched: bool
) -> None:
    held: list[bool] = []

    def exit_saving(status: int) -> None:
        held.append(signal.SIGUSR1 in signal.pthread_sigmask(signal.SIG_BLOCK, []))

    monkeypatch.setattr(os, "_exit", exit_saving)
    _coverage(monkeypatch, patch=["_exit"] if patched else [], tracers=[])
    previous = signal.signal(signal.SIGUSR1, lambda *_: None)
    try:
        make_coverage_signal_safe()
        os._exit(0)
    finally:
        signal.signal(signal.SIGUSR1, previous)

    assert held == [patched]
    assert signal.SIGUSR1 not in signal.pthread_sigmask(signal.SIG_BLOCK, [])


@pytest.mark.parametrize(
    "current",
    [
        None,
        SimpleNamespace(_collector=None),
        SimpleNamespace(
            _collector=SimpleNamespace(data_lock=None, tracers=[SimpleNamespace()]),
            config=SimpleNamespace(patch=[]),
        ),
    ],
)
def test_without_coverage_state_to_guard_nothing_changes(
    current: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(coverage.Coverage, "current", classmethod(lambda cls: current))
    exit_before = os._exit

    make_coverage_signal_safe()

    collector = getattr(current, "_collector", None)
    assert getattr(collector, "data_lock", None) is None
    assert not any(hasattr(tracer, "lock") for tracer in getattr(collector, "tracers", []))
    assert os._exit is exit_before


@pytest.mark.skipif(coverage.Coverage.current() is None, reason="needs measurement")
def test_the_running_coverage_is_guarded() -> None:
    """The stand-ins above mirror real coverage internals; a renamed one would go unguarded."""
    current = coverage.Coverage.current()
    assert current is not None
    collector = current._collector
    assert collector is not None
    rlock = type(threading.RLock())

    assert isinstance(collector.data_lock, rlock)
    assert all(
        isinstance(tracer.lock, rlock) for tracer in collector.tracers if hasattr(tracer, "lock")
    )
