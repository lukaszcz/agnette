"""Listing the tests of a compiled entry module and running one of them."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest

from agnette.agl import PipelineDriver, matchcompile
from agnette.agl import lower as lowering
from agnette.agl.modules.roots import RootSet
from agnette.agl.pipeline import DiscoveredSuite
from agnette.agl.program_host import RunResult
from agnette.agl.runtime import test_context
from agnette.agl.runtime.processes import TERMINATION_GRACE, Delivered, ProcessHost
from agnette.agl.testing.discovery import DiscoveredTest
from agnette.agl.typecheck import program as checking
from tests import _zygote
from tests._agl_helpers import agl_roots, doubling_texts
from tests._package_helpers import package_info
from tests._signal_helpers import before_each_poll
from tests.agl.ir_harness import write_companion_file
from tests.agl.isolated_runner import run_callable


def _driver(**settings: object) -> PipelineDriver:
    return PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None, **settings)


@pytest.fixture
def driver() -> PipelineDriver:
    """The one driver of a test: a suite runs on the driver that discovered it."""
    return _driver()


def _discover(
    driver: PipelineDriver,
    directory: Path,
    source: str,
    *,
    roots: RootSet | None = None,
    entry: str = "suite.agl",
) -> DiscoveredSuite:
    path = directory / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    prepared = PipelineDriver.prepare_program(
        source, entry_path=path, roots=agl_roots(directory) if roots is None else roots
    )
    return driver.discover_tests(prepared)


def _test(suite: DiscoveredSuite, *path: str) -> DiscoveredTest:
    [test] = [test for test in suite.tests if test.path == path]
    return test


def _run(
    driver: PipelineDriver,
    suite: DiscoveredSuite,
    directory: Path,
    *path: str,
    case: int | None = None,
    process_environment: dict[str, str] | None = None,
    before_execution: Callable[[], None] | None = None,
) -> RunResult:
    assert suite.diagnostics == ()
    return driver.run_test(
        suite,
        _test(suite, *path),
        case=case,
        context=test_context.TestContext(directory / "blocked"),
        process_environment=process_environment,
        before_execution=before_execution,
    )


_SUITE = """
def helper() -> unit = ()

@test
def second-by-name() -> unit = ()

scope outer

  scope inner
    @test
    @doc("Nested.")
    def nested() -> unit = ()
  end inner

  @test
  @cases(["1h", "5s", "1h"])
  def durations(text-value: text) -> unit = ()
end outer

@test
def first-by-name() -> unit = ()

program def main() -> unit = ()
"""


def test_tests_are_listed_in_source_order_with_paths_docs_and_labels(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    suite = _discover(driver, tmp_path, _SUITE)

    assert suite.diagnostics == ()
    assert [test.path for test in suite.tests] == [
        ("second-by-name",),
        ("outer", "inner", "nested"),
        ("outer", "durations"),
        ("first-by-name",),
    ]
    assert [test.doc for test in suite.tests] == [None, "Nested.", None, None]
    assert [test.case_labels for test in suite.tests] == [None, None, ("1h#1", "5s", "1h#3"), None]
    lines = [test.span.start_line for test in suite.tests]
    assert lines == sorted(lines)


def test_only_the_entry_modules_tests_are_listed(driver: PipelineDriver, tmp_path: Path) -> None:
    (tmp_path / "other.agl").write_text("@test\ndef imported() -> unit = ()\n")

    suite = _discover(driver, tmp_path, "import other\n\n@test\ndef own() -> unit = ()\n")

    assert [test.path for test in suite.tests] == [("own",)]


def test_record_cases_are_labelled_from_their_values(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    source = """
record Case
  name: text
  n: int

enum Color
  | Red
  | Blue

let cases = [Case("one", 1), Case("two\\nlines", 2)]

@test
@cases(cases)
def records(data: Case) -> unit = ()

@test
@cases([Color::Blue])
def colors(color: Color) -> unit = ()
"""

    suite = _discover(driver, tmp_path, source)

    assert _test(suite, "records").case_labels == ("one", "two\\nlines")
    assert _test(suite, "colors").case_labels == ("Color::Blue",)


def test_an_empty_case_array_is_a_diagnostic_at_the_expression(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    source = """let none: array[int] = []

@test
def fine() -> unit = ()

@test
@cases(none)
def empty(n: int) -> unit = ()
"""

    suite = _discover(driver, tmp_path, source)

    assert suite.tests == ()
    [diagnostic] = suite.diagnostics
    assert (diagnostic.line, diagnostic.column) == (7, 8)


@pytest.mark.parametrize(
    "source",
    [
        "@test\ndef broken( -> unit = ()\n",
        "@test\ndef broken() -> unit = missing\n",
        '@test\ndef broken() -> unit = print resource("missing.md")\n',
    ],
    ids=["load", "typecheck", "lowering"],
)
def test_a_file_that_does_not_compile_has_diagnostics_and_no_tests(
    driver: PipelineDriver, tmp_path: Path, source: str
) -> None:
    suite = _discover(driver, tmp_path, source)

    assert suite.tests == ()
    assert suite.diagnostics


# An int constant that fails to convert to the decimal it is used as.
_HUGE = "9" * 1_000_001


def test_a_case_that_fails_to_evaluate_is_a_diagnostic_at_the_expression(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    source = f"""let huge = {_HUGE}
let table = [huge]

@test
@cases(table)
def big(n: decimal) -> unit = ()
"""

    suite = _discover(driver, tmp_path, source)

    assert suite.tests == ()
    [diagnostic] = suite.diagnostics
    assert (diagnostic.line, diagnostic.column) == (5, 8)


def test_a_passing_test_runs(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _discover(driver, tmp_path, '@test\ndef says() -> unit = print "ran"\n')

    result = _run(driver, suite, tmp_path, "says")

    assert result.ok
    assert capsys.readouterr().out == "ran\n"


def test_a_raising_test_reports_the_error_at_its_absolute_location(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    source = """import std/test::assert

@test
def fails() -> unit =
  assert(false, "nope")
"""
    suite = _discover(driver, tmp_path, source)

    result = _run(driver, suite, tmp_path, "fails")

    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == "AssertionError"
    assert result.error.fields["message"] == "nope"
    assert result.error.source == str(tmp_path / "suite.agl")
    assert result.error.line == 5


def test_only_the_selected_case_runs(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = """let base = 10

scope s
  @test
  @cases([base, 20, 30])
  def show(n: decimal) -> unit = print n
end s
"""
    suite = _discover(driver, tmp_path, source)

    for case in (0, 2):
        assert _run(driver, suite, tmp_path, "s", "show", case=case).ok

    assert capsys.readouterr().out == "10\n30\n"


@pytest.mark.parametrize("cases", ['["[%{t64}]"]', "table"])
def test_a_case_reads_constants_that_each_name_the_previous_one_twice(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str], cases: str
) -> None:
    source = f"""{doubling_texts()}
let table = named
let named = ["[%{{t64}}]"]

@test
@cases({cases})
def show(line: text) -> unit = print line
"""
    suite = _discover(driver, tmp_path, source)

    assert _run(driver, suite, tmp_path, "show", case=0).ok
    assert capsys.readouterr().out == "[]\n"


def test_each_run_initializes_the_module_afresh(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = """var count = 0

def bump() -> unit =
  count := count + 1
  print count

@test
def bumps() -> unit = bump()
"""
    suite = _discover(driver, tmp_path, source)

    assert _run(driver, suite, tmp_path, "bumps").ok
    assert _run(driver, suite, tmp_path, "bumps").ok

    assert capsys.readouterr().out == "1\n1\n"


def test_a_run_has_the_declared_settings_whatever_the_driver_has(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = """import std/config

def depth(n: int) -> int = if n == 0 => 0 else => depth(n - 1)

@test
def settings() -> unit =
  print depth(5)
  print std/config::strict-json
  print std/config::timeout
"""
    driver = _driver(default_strict_json=True, shell_exec_timeout=3.0, default_call_depth_limit=2)
    suite = _discover(driver, tmp_path, source)

    assert _run(driver, suite, tmp_path, "settings").ok

    assert capsys.readouterr().out == "0\nfalse\nOption::None\n"


def test_params_keep_their_defaults(
    driver: PipelineDriver,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "pkg"
    (root / "src").mkdir(parents=True)
    (root / "package.toml").write_text(
        '[package]\nname = "pkg"\nversion = "1.0.0"\n\n[config]\ncount = 5\nlimit = 6\n'
    )
    source = """@param @opt-env("SUITE_COUNT") let count: int = 1
def bounded(@param limit: int = 2) -> int = limit

@test
def defaults() -> unit =
  print count
  print bounded()
"""
    monkeypatch.setenv("SUITE_COUNT", "7")
    suite = _discover(
        driver,
        root,
        source,
        entry="tests/suite.agl",
        roots=replace(agl_roots(), packages=(package_info(root),)),
    )

    assert _run(driver, suite, tmp_path, "defaults", process_environment={"SUITE_COUNT": "8"}).ok

    assert capsys.readouterr().out == "1\n2\n"


def test_the_process_environment_reaches_the_program(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = """import std/env

@test
def reads() -> unit = print std/env::environ.get("TMPDIR")
"""
    suite = _discover(driver, tmp_path, source)

    assert _run(driver, suite, tmp_path, "reads", process_environment={"TMPDIR": "/given"}).ok

    assert capsys.readouterr().out == "/given\n"


def test_a_process_environment_that_is_not_text_is_a_diagnostic(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    ran: list[bool] = []
    suite = _discover(driver, tmp_path, "@test\ndef works() -> unit = ()\n")

    result = _run(
        driver,
        suite,
        tmp_path,
        "works",
        process_environment={"BROKEN": "\udcff"},
        before_execution=lambda: ran.append(True),
    )

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "BROKEN" in diagnostic.message
    assert ran == []


def test_the_hook_runs_after_wiring_and_before_the_test(
    driver: PipelineDriver, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_companion_file(
        tmp_path, "suite", 'print("wired")\n\ndef announce():\n    print("running")\n'
    )
    source = "extern def announce() -> unit\n\n@test\ndef runs() -> unit = announce()\n"
    suite = _discover(driver, tmp_path, source)
    assert capsys.readouterr().out == ""

    assert _run(driver, suite, tmp_path, "runs", before_execution=lambda: print("hook")).ok

    assert capsys.readouterr().out == "wired\nhook\nrunning\n"


def test_a_companion_that_does_not_load_is_a_diagnostic(
    driver: PipelineDriver, tmp_path: Path
) -> None:
    write_companion_file(tmp_path, "suite", "raise RuntimeError\n")
    suite = _discover(
        driver, tmp_path, "extern def boom() -> unit\n\n@test\ndef runs() -> unit = ()\n"
    )

    result = _run(driver, suite, tmp_path, "runs", before_execution=lambda: pytest.fail("ran"))

    assert not result.ok
    assert result.diagnostics


def test_a_run_does_not_resolve_agents_as_the_host_does(tmp_path: Path) -> None:
    driver = PipelineDriver(
        resolve_agent_spec=lambda spec: pytest.fail("resolved an agent"),
        resolve_agent_sandbox=lambda spec: pytest.fail("resolved a sandbox"),
        get_sandbox_context=None,
    )
    source = """@test
def opens() -> unit =
  Session::open(AgentCodex()).close()
  Session::default().reset()
"""
    suite = _discover(driver, tmp_path, source)

    assert _run(driver, suite, tmp_path, "opens").ok


def test_running_a_discovered_test_compiles_nothing(
    driver: PipelineDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _discover(driver, tmp_path, "@test\n@cases([1])\ndef runs(n: int) -> unit = ()\n")

    def again(*args: object, **kwargs: object) -> None:
        pytest.fail("a compilation stage ran again")

    monkeypatch.setattr(checking, "check_program", again)
    monkeypatch.setattr(matchcompile, "compile_program_matches", again)
    monkeypatch.setattr(lowering, "lower_program", again)

    assert _run(driver, suite, tmp_path, "runs", case=0).ok


# A forked process that ignores SIGTERM, reports that it does, and never ends by itself.
_LINGERER = """import signal

def linger(ready):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(ready, "w").close()
    signal.pause()

def mark(pid, path):
    with open(path, "w") as f:
        f.write(str(pid))
"""

_LINGERING = """import std/ps
import std/os

extern def linger(ready: text) -> unit
extern def mark(pid: int, path: text) -> unit

def lingers() -> unit = linger("%ready%")

@test
def ends() -> unit =
  let child = ps::fork(lingers)
  let _: text = exec "cat %ready%"
  mark(child.pid, "%pid%")
  %ending%
"""


def _end_with_a_lingering_child(workdir: Path, *, ending: str) -> dict[str, object]:
    """Run a test ending with *ending* while its forked child lives, and report how it went."""
    ready, pid = workdir / "ready", workdir / "pid"
    os.mkfifo(ready)
    write_companion_file(workdir, "suite", _LINGERER)
    source = _LINGERING.replace("%ready%", str(ready)).replace("%pid%", str(pid))
    driver = _driver()
    suite = _discover(driver, workdir, source.replace("%ending%", ending))

    def run() -> bytes:
        exit_code, error = None, None
        # The FIFO confirms the child installed SIG_IGN before the test writes pid.
        # Advance only after that handshake, so setup and scheduler delays do not count.
        now = time.monotonic()
        elapsed = 0.0

        def advance(_call: int) -> None:
            nonlocal elapsed
            if pid.exists():
                elapsed += 0.1

        with mock.patch.object(time, "monotonic", lambda: now + elapsed), before_each_poll(advance):
            try:
                result = driver.run_test(
                    suite,
                    _test(suite, "ends"),
                    context=test_context.TestContext(workdir / "blocked"),
                )
            except SystemExit as exited:
                exit_code = exited.code
            else:
                assert result.error is not None
                error = result.error.type_name
        return json.dumps(
            {
                "exit": exit_code,
                "error": error,
                "within_default_grace": elapsed < TERMINATION_GRACE / 2,
            }
        ).encode()

    host = ProcessHost(grace=0.6)
    process = host.fork(run, ())
    host.settle(process.id)
    outcome = host.outcome(process.id)
    assert isinstance(outcome, Delivered), outcome
    child_pid = int(pid.read_text())
    return {
        **json.loads(outcome.payload),
        "child_runs": child_pid in {live for live, _, _ in _zygote.live_processes()},
    }


@pytest.mark.parametrize(
    ("ending", "exit_code", "error"),
    [("std/os::exit(3)", 3, None), ('raise Abort(message = "stop")', None, "Abort")],
    ids=["exit", "failure"],
)
def test_a_test_that_ends_early_kills_its_processes_after_the_grace_of_its_own(
    tmp_path: Path, ending: str, exit_code: int | None, error: str | None
) -> None:
    report = run_callable(_end_with_a_lingering_child, tmp_path, {"ending": ending}).value

    assert report == {
        "exit": exit_code,
        "error": error,
        "within_default_grace": True,
        "child_runs": False,
    }
