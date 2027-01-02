"""What the isolated runner and the scenario harness must not let pass."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from agnette.core import http as core_http
from tests.agl import isolated_runner
from tests.agl.isolated_runner import run_callable, run_scenario

if TYPE_CHECKING:
    from tests.agl.scenario_harness import CompilationCache


def _fail(workdir: Path) -> None:
    raise AssertionError("boom from the subprocess")


def _skip(workdir: Path) -> None:
    pytest.skip("skipped in the subprocess")


def _try_real_externals(workdir: Path) -> dict[str, str]:
    """Attempt a real agent CLI, HTTP request, and `httpx2` send; report which were refused."""
    import httpx2

    results = {}
    with tempfile.TemporaryDirectory() as directory:
        cli = Path(directory) / "claude"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
        try:
            subprocess.run([str(cli)], check=False)
            results["agent"] = "ran"
        except AssertionError:
            results["agent"] = "refused"
    try:
        core_http.open_session().get("http://example.invalid/")
        results["http"] = "sent"
    except AssertionError:
        results["http"] = "refused"
    try:
        httpx2.HTTPTransport().handle_request(httpx2.Request("GET", "http://example.invalid/"))
        results["httpx2"] = "sent"
    except pytest.fail.Exception:
        results["httpx2"] = "refused"
    return results


@pytest.fixture()
def zygote(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let runs use the worker's zygote, whatever ``AGM_TEST_NO_ZYGOTE`` said."""
    monkeypatch.setattr(isolated_runner, "_zygote_enabled", True)


def test_the_subprocess_refuses_real_agent_clis_and_network_requests(
    tmp_path: Path, zygote: None
) -> None:
    refused = run_callable(_try_real_externals, tmp_path).value
    assert refused == {"agent": "refused", "http": "refused", "httpx2": "refused"}


def test_a_failure_in_the_subprocess_fails_the_caller_with_its_traceback(
    tmp_path: Path, zygote: None
) -> None:
    with pytest.raises(pytest.fail.Exception, match="boom from the subprocess"):
        run_callable(_fail, tmp_path)


def test_a_failing_scenario_reports_the_actual_output(tmp_path: Path) -> None:
    program = tmp_path / "failing.agl"
    program.write_text('program def main() -> unit =\n  print "the actual output"\n')
    sidecar = {"scenarios": [{"name": "mismatch", "expect": {"stdout": "something else\n"}}]}
    program.with_name("failing.scenarios.json").write_text(json.dumps(sidecar))
    with pytest.raises(pytest.fail.Exception, match="the actual output"):
        run_scenario(program, "mismatch", tmp_path)


def test_a_skip_in_the_subprocess_skips_the_caller(tmp_path: Path, zygote: None) -> None:
    with pytest.raises(pytest.skip.Exception, match="skipped in the subprocess"):
        run_callable(_skip, tmp_path)


_FORK_HARNESS_PROGRAM = """\
import std/ps

def child() -> int = 1

def asking() -> text =
  let out: text = exec "echo hi"
  out

program def main(mode: int) -> unit =
  if mode != 1 =>
    print ps::wait(ps::fork(child))
  if mode != 0 =>
    print ps::wait(ps::fork(asking))
"""

_EMPTY_SECTION: dict[str, Any] = {"expect": {}}
_SHELL_SECTION: dict[str, Any] = {"shell": [{"command": "echo hi", "stdout": "hi\n"}], "expect": {}}


def _write_harness_program(directory: Path, source: str, scenarios: list[dict[str, Any]]) -> Path:
    """Write the program *source* and its sidecar of *scenarios* to *directory*."""
    directory.mkdir()
    program = directory / "harness.agl"
    program.write_text(source)
    program.with_name("harness.scenarios.json").write_text(json.dumps({"scenarios": scenarios}))
    return program


def _harness_accepts(
    program: Path,
    scenario: dict[str, Any],
    workdir: Path,
    compilations: CompilationCache,
    *,
    stdout: str = "",
    observe_stderr: bool = False,
) -> bool:
    """Whether the corpus harness passes *scenario* of *program* (run inside the subprocess).

    Observing stderr reads what this process writes to fd 2, as the isolated runner does.
    """
    from tests.agl.scenario_harness import assert_program_scenario

    stderr = isolated_runner.StderrTail(Path("/proc/self/fd/2")) if observe_stderr else None
    with pytest.MonkeyPatch.context() as patch:
        try:
            assert_program_scenario(
                program,
                scenario,
                lambda: stdout,
                workdir,
                patch,
                compilations,
                None if stderr is None else stderr.read,
            )
        except (AssertionError, pytest.fail.Exception):
            return False
    return True


def test_scripted_forks_are_checked_in_every_process(tmp_path: Path) -> None:
    # The first child makes no calls, the second one runs its scripted shell command.
    scenario = {
        "name": "s",
        "isolated": True,
        "params": {"mode": 2},
        "forks": {"1": _EMPTY_SECTION, "2": _SHELL_SECTION},
        "expect": {},
    }
    program = _write_harness_program(tmp_path / "ok", _FORK_HARNESS_PROGRAM, [scenario])

    run_scenario(program, "s", tmp_path)


_BROKEN_FORKS: dict[str, tuple[int, dict[str, Any]]] = {
    "path-never-forked": (0, {"1": _EMPTY_SECTION, "2": _EMPTY_SECTION}),
    "script-unconsumed": (0, {"1": _SHELL_SECTION}),
    "unscripted-call": (1, {}),
}


def _fork_scripts_accepted(workdir: Path) -> dict[str, bool]:
    """Whether the harness accepts each broken fork script (run inside the subprocess)."""
    scenarios = [
        {"name": name, "params": {"mode": mode}, "forks": forks, "expect": {}}
        for name, (mode, forks) in _BROKEN_FORKS.items()
    ]
    program = _write_harness_program(workdir / "forks", _FORK_HARNESS_PROGRAM, scenarios)
    compilations: CompilationCache = {}
    return {
        scenario["name"]: _harness_accepts(program, scenario, workdir, compilations)
        for scenario in scenarios
    }


def test_a_fork_script_that_is_not_followed_fails_the_scenario(tmp_path: Path) -> None:
    accepted = run_callable(_fork_scripts_accepted, tmp_path).value

    assert accepted == dict.fromkeys(_BROKEN_FORKS, False)


_PROCESS_HARNESS_PROGRAM = """\
import std/ps

exception Boom extends Exception

def failing() -> int = raise Boom(message = "m")

program def main() -> unit =
  print "first"
  let ok = ps::fork(fn() => 1)
  let bad = ps::fork(failing)
  print ps::wait(ok)
"""

_UNCONSUMED = {"kind": "process_unconsumed", "pid": "${root}", "child_pid": "${2}"}
_PROCESS_EXPECT: dict[str, Any] = {
    "stderr": "warning: process forked at <code>:10:13 failed: <Boom>: m\n",
    "stderr_contains": ["forked at <code>:10:13 failed"],
    "stderr_not_contains": [":9:", "${1}"],
    "trace": [
        {"pid": "${root}", "kind": "print", "rendered": "first"},
        {"pid": "${root}", "kind": "fork", "child_pid": "${1}"},
        {"pid": "${root}", "kind": "exit", "child_pid": "${1}", "raised": False},
        {**_UNCONSUMED, "problem": "failed: <Boom>: m"},
    ],
    "trace_absent": [{"kind": "process_unconsumed", "child_pid": "${1}"}],
}
_PROCESS_FORKS: dict[str, Any] = {
    "1": {"expect": {"ends": "settle"}},
    "2": {"expect": {"ends": "terminate"}},
}

# Each variant changes the expectations or the forks of the valid scenario above, and the
# harness must reject it. Only the last one cannot observe stderr.
_BROKEN_PROCESS_VARIANTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "stderr-differs": ({"stderr": "warning: process forked at <code>:9:12 failed: Boom: m\n"}, {}),
    "stderr-misses-fragment": ({"stderr_contains": ["forked at <code>:9:12 failed"]}, {}),
    "stderr-has-fragment": ({"stderr_not_contains": ["Boom"]}, {}),
    "trace-entry-missing": ({"trace": [{**_UNCONSUMED, "problem": "other"}]}, {}),
    "trace-entry-of-other-process": (
        {"trace": [{"pid": "${1}", "kind": "fork", "child_pid": "${2}"}]},
        {},
    ),
    "trace-entry-out-of-order": (
        {
            "trace": [
                {"pid": "${root}", "kind": "exit", "child_pid": "${1}"},
                {"pid": "${root}", "kind": "fork", "child_pid": "${1}"},
            ]
        },
        {},
    ),
    "trace-record-present": ({"trace_absent": [{"kind": "fork", "child_pid": "${1}"}]}, {}),
    "trace-entry-without-pid": ({"trace": [{"kind": "fork"}]}, {}),
    "unknown-process": ({"stderr_contains": ["${3}"]}, {}),
    "wrong-ending": ({}, {"2": {"expect": {"ends": "settle"}}}),
    "stderr-unobserved": ({}, {}),
}


_PROCESS_VARIANTS = {"valid": ({}, {}), **_BROKEN_PROCESS_VARIANTS}


def _process_expectations_accepted(workdir: Path) -> dict[str, bool]:
    """Whether the harness accepts each variant (run inside the subprocess)."""
    scenarios = [
        {
            "name": name,
            "forks": {**_PROCESS_FORKS, **forks},
            "expect": {**_PROCESS_EXPECT, **expect},
        }
        for name, (expect, forks) in _PROCESS_VARIANTS.items()
    ]
    program = _write_harness_program(workdir / "process", _PROCESS_HARNESS_PROGRAM, scenarios)
    compilations: CompilationCache = {}
    return {
        scenario["name"]: _harness_accepts(
            program,
            scenario,
            workdir,
            compilations,
            stdout="first\n1\n",
            observe_stderr=scenario["name"] != "stderr-unobserved",
        )
        for scenario in scenarios
    }


def test_stderr_trace_and_ending_expectations_are_enforced(tmp_path: Path) -> None:
    accepted = run_callable(_process_expectations_accepted, tmp_path).value

    assert accepted == {name: name == "valid" for name in _PROCESS_VARIANTS}


def _write_report(reports: Path, path: str, error: str | None) -> None:
    (reports / f"{path}.json").write_text(json.dumps({"error": error}))


def _write_forked(reports: Path, path: str) -> None:
    (reports / f"{path}.forked").touch()


def test_a_scripted_fork_that_never_happened_fails_without_waiting(tmp_path: Path) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    # Nothing was forked by the root, which is over when the assertion runs.
    started = time.monotonic()
    with pytest.raises(AssertionError):
        assert_forks_reported({"1": _EMPTY_SECTION}, tmp_path, timeout=600.0)
    assert time.monotonic() - started < 60.0


@pytest.mark.parametrize("forker_state", ["reported", "never_forked"])
def test_a_scripted_fork_whose_forker_cannot_fork_any_more_fails_without_waiting(
    tmp_path: Path, forker_state: str
) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    # "1.2" was never forked by "1", which reported or was never forked (as "2" was not).
    if forker_state == "reported":
        _write_forked(tmp_path, "1")
        _write_report(tmp_path, "1", None)
        path = "1.2"
    else:
        path = "2.1"
    started = time.monotonic()
    with pytest.raises(AssertionError):
        assert_forks_reported({path: _EMPTY_SECTION}, tmp_path, timeout=600.0)
    assert time.monotonic() - started < 60.0


def test_a_forked_scripted_process_that_has_not_reported_is_waited_for(tmp_path: Path) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    # "1" is detached and still running, and "1.1" can still be forked by it.
    _write_forked(tmp_path, "1")
    _write_forked(tmp_path, "2")
    _write_report(tmp_path, "2", None)
    _write_forked(tmp_path, "3")

    for sections in ({"1": _EMPTY_SECTION}, {"3": _EMPTY_SECTION}, {"1.1": _EMPTY_SECTION}):
        with pytest.raises(AssertionError, match="never reported"):
            assert_forks_reported(sections, tmp_path, timeout=0.05)


def test_a_scripted_process_that_reported_or_is_still_running_is_not_taken_for_unforked(
    tmp_path: Path,
) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    # A child may report before its forker records the fork.
    _write_report(tmp_path, "1", None)

    assert_forks_reported({"1": _EMPTY_SECTION}, tmp_path, timeout=0.0)


def test_an_unscripted_fork_that_never_reported_does_not_fail_the_scenario(
    tmp_path: Path,
) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    # Fork "1" was terminated before it reported; "2" reported and passed.
    _write_report(tmp_path, "2", None)

    assert_forks_reported({}, tmp_path, timeout=0.0)


def test_a_scripted_fork_that_never_reported_fails_the_scenario(tmp_path: Path) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    _write_forked(tmp_path, "1")
    _write_report(tmp_path, "2", None)

    with pytest.raises(AssertionError):
        assert_forks_reported({"1": _EMPTY_SECTION}, tmp_path, timeout=0.0)


def test_reports_that_exist_are_checked_whether_or_not_the_fork_was_scripted(
    tmp_path: Path,
) -> None:
    from tests.agl.scenario_harness import assert_forks_reported

    _write_report(tmp_path, "1", None)
    _write_report(tmp_path, "2", "unscripted call")

    with pytest.raises(AssertionError):
        assert_forks_reported({"1": _EMPTY_SECTION}, tmp_path, timeout=0.0)
