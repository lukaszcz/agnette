"""A per-test cost budget that does not track how busy the machine is.

Wall-clock duration is useless as a suite-wide quality gate here.  ``just
test`` runs under ``-n auto``, which on this project's hardware means one
worker per core: every test's wall time then includes the time it spent
descheduled while its siblings ran, so the same test can report 0.3s alone
and 3s in a full run.  A wall-clock threshold would fail or pass according
to the load average, which is exactly the flakiness the testing guidelines
forbid.

What a test actually costs is CPU time, and ``os.times`` reports it for the
worker process *and* for the subprocesses it reaped -- which matters here,
because a large part of the suite drives ``git``, fake runner scripts and
real ``agm`` invocations.  Time spent descheduled is not in that number, so
it can be enforced.  It is steadier than wall time, not constant: on a
machine whose cores are all busy the same work costs up to about twice the
CPU seconds (SMT siblings share a core, and the clock frequency drops), so a
budget needs that much headroom over the quiet cost it is calibrated against.

A test is charged what it would cost wherever it ran:

- A process the worker did not reap itself charges its cost here explicitly,
  so how an invocation was launched never changes what it is measured to cost.
- Session-scoped fixture setup (the worker's start-up, several CPU seconds of
  compilation) is charged to no test: the first test a worker runs triggers
  it, and which test that is depends on scheduling.

Set ``AGM_TEST_MAX_CPU_SECONDS`` to a budget and the session fails, listing
every test that overran it.  Leave it unset (the default) and the accounting
still happens but costs nothing observable; ``AGM_TEST_REPORT_TOP`` prints
the most expensive tests, which is how the budget gets calibrated.

The numbers are configuration-sensitive too: coverage tracing multiplies
them.  A budget is therefore meaningful only against a stated configuration
-- see the ``test-budget`` recipe in the justfile.

The measurements also order the next parallel run: the slow tests are kept in pytest's cache,
and each worker runs its share of them first, so none is left to run alone at the end.
"""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest
from xdist.workermanage import WorkerController

BUDGET_ENV = "AGM_TEST_MAX_CPU_SECONDS"
REPORT_TOP_ENV = "AGM_TEST_REPORT_TOP"

_WORKEROUTPUT_KEY = "agm_test_cpu_seconds"
_WORKERINPUT_KEY = "agm_slow_tests"
_CACHE_KEY = "agm/slow-tests"
_SLOW_SECONDS = 0.5

# nodeid -> CPU seconds, for the tests this process ran.
_costs: dict[str, float] = {}

# CPU seconds burned on this worker's behalf by processes it did not reap
# itself, and so cannot see in ``os.times``.
_external: float = 0.0

# CPU seconds of session-scoped fixture setup, which no test is charged for.
_session_setup: float = 0.0


def charge_external_cpu_seconds(seconds: float) -> None:
    """Charge the running test with CPU burned by a process another parent reaped.

    The preforking launchers (:mod:`tests._zygote`) have the zygote reap their
    children, which takes their cost out of this worker's ``os.times``.
    Reporting it here keeps a test's measured cost the same whichever way its
    invocations were launched.
    """
    global _external
    _external += seconds


def cpu_seconds() -> float:
    """Total CPU seconds burned by this process and on its behalf."""
    times = os.times()
    return times.user + times.system + times.children_user + times.children_system + _external


def chargeable_cpu_seconds() -> float:
    """The part of :func:`cpu_seconds` that tests are charged for."""
    return cpu_seconds() - _session_setup


def _float_env(name: str) -> float | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _slow_tests(config: pytest.Config) -> dict[str, float]:
    """The cost of each slow test, as earlier runs measured it."""
    # Absent when pytest runs without its cache plugin.
    cache: pytest.Cache | None = getattr(config, "cache", None)
    return {} if cache is None else cache.get(_CACHE_KEY, {})


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: WorkerController) -> None:
    """Give every worker the same slow tests: they must all order the suite alike."""
    node.workerinput[_WORKERINPUT_KEY] = _slow_tests(node.config)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deal the slow tests, slowest first, to the front of each worker's share of *items*.

    The ``worksteal`` scheduler cuts the suite into one run of consecutive tests a worker, and
    an idle worker then takes tests from the end of another's.
    """
    worker_input = getattr(config, "workerinput", {})
    costs = worker_input.get(_WORKERINPUT_KEY)
    if not costs:
        return
    slow = sorted(
        (item for item in items if item.nodeid in costs),
        key=lambda item: costs[item.nodeid],
        reverse=True,
    )
    quick = [item for item in items if item.nodeid not in costs]
    workers = worker_input["workercount"]
    ordered: list[pytest.Item] = []
    for worker in range(workers):
        share = (len(items) - len(ordered)) // (workers - worker)
        front = slow[worker::workers]
        taken = max(0, share - len(front))
        ordered += front + quick[:taken]
        del quick[:taken]
    items[:] = ordered + quick


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, None, None]:
    """Charge one test with the CPU its whole setup/call/teardown consumed."""
    before = chargeable_cpu_seconds()
    yield
    _costs[item.nodeid] = chargeable_cpu_seconds() - before


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[object]) -> Generator[None, None, None]:
    """Keep a session-scoped fixture's setup out of the cost of the test that triggers it."""
    global _session_setup
    if fixturedef.scope != "session":
        yield
        return
    # Chargeable time excludes what a session fixture set up within this one already took out.
    before = chargeable_cpu_seconds()
    yield
    _session_setup += chargeable_cpu_seconds() - before


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Hand a worker's measurements to the controller, or enforce the budget."""
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        # An xdist worker: ship the numbers up and let the controller judge.
        workeroutput[_WORKEROUTPUT_KEY] = _costs
        return
    if (cache := getattr(session.config, "cache", None)) is not None:
        costs = {**_slow_tests(session.config), **_costs}
        slow = {nodeid: cost for nodeid, cost in costs.items() if cost >= _SLOW_SECONDS}
        cache.set(_CACHE_KEY, slow)
    _enforce(session, _costs)


def pytest_testnodedown(node: object, error: object) -> None:
    """Collect one finished xdist worker's measurements on the controller."""
    output = getattr(node, "workeroutput", None) or {}
    _costs.update(output.get(_WORKEROUTPUT_KEY, {}))


def _enforce(session: pytest.Session, costs: dict[str, float]) -> None:
    """Report the most expensive tests and fail the session if any overran."""
    if not costs:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    ranked = sorted(costs.items(), key=lambda item: item[1], reverse=True)

    top = _float_env(REPORT_TOP_ENV)
    if top is not None and reporter is not None:
        reporter.write_sep("=", "most expensive tests (CPU seconds)")
        for nodeid, cost in ranked[: int(top)]:
            reporter.write_line(f"{cost:8.2f}s  {nodeid}")

    budget = _float_env(BUDGET_ENV)
    if budget is None:
        return
    overruns = [(nodeid, cost) for nodeid, cost in ranked if cost > budget]
    if not overruns:
        return
    if reporter is not None:
        reporter.write_sep("=", f"tests over the {budget}s CPU budget")
        for nodeid, cost in overruns:
            reporter.write_line(f"{cost:8.2f}s  {nodeid}")
        reporter.write_line(f"{len(overruns)} test(s) exceeded {BUDGET_ENV}={budget}")
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
