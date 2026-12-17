"""Host-session ownership, teardown, and active-run routing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agnette.agl.runtime.host_session import HostSession
from agnette.agl.runtime.processes import Delivered, Disposition, ProcessInfo
from agnette.agl.runtime.sessions import AgentDispatcherSessionHost
from agnette.core.cleanup import notes_of
from tests.agl.isolated_runner import run_callable


class _FailingSessions(AgentDispatcherSessionHost):
    def close_all(self) -> None:
        raise RuntimeError("sessions")


def test_a_failing_session_close_still_closes_state_and_propagates() -> None:
    host = HostSession(_FailingSessions(None), fallback_debug=lambda: False)
    closed: list[object] = []
    host.state.get_or_create("value", object, close=closed.append)

    with pytest.raises(RuntimeError):
        host.close(Disposition.SETTLE)
    assert len(closed) == 1


def test_owned_preserves_the_primary_error_over_a_cleanup_failure() -> None:
    host = HostSession(_FailingSessions(None), fallback_debug=lambda: False)
    primary = ValueError("run")

    with pytest.raises(ValueError) as caught, host.owned():
        raise primary
    assert caught.value is primary
    assert notes_of(primary)


class _Run:
    def __init__(self, debug: bool) -> None:
        self.debug = debug
        self.reports: list[tuple[ProcessInfo, str]] = []

    def report_unconsumed(self, info: ProcessInfo, problem: str) -> None:
        self.reports.append((info, problem))


def _serving_routes(workdir: Path) -> dict[str, Any]:
    host = HostSession(AgentDispatcherSessionHost(None), fallback_debug=lambda: False)
    outer, inner = _Run(True), _Run(False)
    assert not host.debug()
    with host.serving(outer):
        assert host.debug()
        with pytest.raises(ValueError), host.serving(inner):
            assert not host.debug()
            host.processes.fork(lambda: Delivered(b"", failure="inner"), ())
            host.processes.end(Disposition.SETTLE)
            raise ValueError("restore")
        assert host.debug()
        host.processes.fork(lambda: Delivered(b"", failure="outer"), ())
        host.processes.end(Disposition.SETTLE)
    assert not host.debug()
    host.close(Disposition.TERMINATE)
    return {"outer": [p for _, p in outer.reports], "inner": [p for _, p in inner.reports]}


def test_serving_routes_reports_and_restores_debug_after_exit(tmp_path: Path) -> None:
    assert run_callable(_serving_routes, tmp_path).value == {
        "outer": ["failed: outer"],
        "inner": ["failed: inner"],
    }


def test_owned_cleanup_honors_the_final_active_debug_setting() -> None:
    host = HostSession(AgentDispatcherSessionHost(None), fallback_debug=lambda: False)
    run = _Run(False)
    closed: list[object] = []
    host.state.get_or_create("debug", object, close=closed.append, keep_in_debug=True)
    with host.serving(run), host.owned():
        run.debug = True
    assert not closed


def test_owned_propagates_cleanup_failure_after_a_successful_body() -> None:
    host = HostSession(AgentDispatcherSessionHost(None), fallback_debug=lambda: False)
    error = RuntimeError("cleanup")

    def fail(value: object) -> None:
        raise error

    host.state.get_or_create("value", object, close=fail)
    with pytest.raises(RuntimeError) as caught, host.owned():
        pass
    assert caught.value is error
