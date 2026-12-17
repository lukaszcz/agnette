"""The per-test CPU accounting behind the suite's cost budget (``tests/_durations.py``)."""

from __future__ import annotations

from collections.abc import Callable, Generator
from types import SimpleNamespace
from typing import cast

import pytest

from tests import _durations


@pytest.fixture()
def spend(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Replace the CPU clock by one that advances only when called."""
    clock = [0.0]
    monkeypatch.setattr(_durations, "cpu_seconds", lambda: clock[0])
    monkeypatch.setattr(_durations, "_session_setup", 0.0)

    def advance(seconds: float) -> None:
        clock[0] += seconds

    return advance


def _setting_up(scope: str) -> Generator[None, None, None]:
    return _durations.pytest_fixture_setup(SimpleNamespace(scope=scope))


def _finish(setup: Generator[None, None, None]) -> None:
    with pytest.raises(StopIteration):
        next(setup)


@pytest.mark.parametrize(
    ("scope", "charged"), [("session", 0.0), ("module", 5.0), ("function", 5.0)]
)
def test_only_session_scoped_fixture_setup_is_charged_to_no_test(
    spend: Callable[[float], None], scope: str, charged: float
) -> None:
    """Regression: the first test of a worker was charged the worker's start-up."""
    setup = _setting_up(scope)
    next(setup)
    spend(5.0)
    _finish(setup)

    assert _durations.chargeable_cpu_seconds() == charged


def test_session_setup_within_session_setup_is_taken_out_once(
    spend: Callable[[float], None],
) -> None:
    outer = _setting_up("session")
    next(outer)
    inner = _setting_up("session")
    next(inner)
    spend(2.0)
    _finish(inner)
    spend(3.0)
    _finish(outer)
    spend(1.0)

    assert _durations.chargeable_cpu_seconds() == 1.0


def test_the_accounting_sees_fixture_setup_of_the_session_node(
    request: pytest.FixtureRequest,
) -> None:
    """Regression: as conftest hooks of this directory it missed session-scoped fixtures."""
    session_hooks = request.session.ihook.pytest_fixture_setup.get_hookimpls()
    assert _durations in [hook.plugin for hook in session_hooks]


class _Reporter:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_sep(self, sep: str, title: str) -> None:
        self.lines.append(title)

    def write_line(self, line: str) -> None:
        self.lines.append(line)


def _session(reporter: _Reporter) -> SimpleNamespace:
    plugins = SimpleNamespace(get_plugin=lambda name: reporter)
    return SimpleNamespace(config=SimpleNamespace(pluginmanager=plugins), exitstatus=0)


@pytest.mark.parametrize(
    ("budget", "fails"), [("2", True), ("3", False), ("", False), ("not-a-number", False)]
)
def test_the_budget_fails_the_session_exactly_when_a_test_overruns_it(
    monkeypatch: pytest.MonkeyPatch, budget: str, fails: bool
) -> None:
    monkeypatch.setenv(_durations.BUDGET_ENV, budget)
    monkeypatch.delenv(_durations.REPORT_TOP_ENV, raising=False)
    reporter = _Reporter()
    session = _session(reporter)

    _durations._enforce(
        cast(pytest.Session, session), {"tests/a.py::cheap": 1.0, "tests/b.py::dear": 3.0}
    )

    assert session.exitstatus == (pytest.ExitCode.TESTS_FAILED if fails else 0)
    assert any("tests/b.py::dear" in line for line in reporter.lines) is fails
    assert not any("tests/a.py::cheap" in line for line in reporter.lines)
