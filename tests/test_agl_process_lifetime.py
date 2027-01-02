"""Process lifetime in AgL hosts: runs settle or terminate forked children, REPL entries scope them.

Every scenario runs in the isolated runner (a single-threaded subprocess), because the process
host refuses to fork otherwise. A subprocess is costly, so a test runs a whole family of scenarios
in one.
Companions fork through ``agl.runtime.processes``; a child announces its end on fd 1, so the
captured output shows what ended and in which order.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agnette.agl import PipelineDriver
from agnette.agl.program_host import ArgumentPreflightFailure
from agnette.agl.runtime.sessions import AgentDispatcherSessionHost
from agnette.core.process import terminating_signals_exit
from tests._agl_helpers import (
    agl_roots,
    declared_value,
    host_values,
    preflight_arguments,
    repl_session_with_root,
    run_inline_code,
)
from tests._signal_helpers import before_each_poll
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.isolated_runner import run_callable

_LIBRARY_AGL = """\
@extern-name("spawn_sleeper")
extern def spawn(tag: text) -> text

@extern-name("spawn_finisher")
extern def finisher(tag: text) -> text

@extern-name("spawn_stubborn")
extern def stubborn() -> text

@extern-name("spawn_marker")
extern def marker(path: text) -> text

@extern-name("spawn_failure")
extern def failing(path: text) -> text

@extern-name("spawn_nested_failure")
extern def nested-failure(path: text) -> unit

@extern-name("spawn_stateful_child")
extern def spawn-stateful() -> unit

@extern-name("fork_noisy_hook")
extern def fork-noisy() -> unit

@extern-name("consume_outcome")
extern def consume(id: text) -> unit

@extern-name("detach_process")
extern def detach(id: text) -> unit

@extern-name("record_id")
extern def save-id(id: text, path: text) -> unit

@extern-name("touch_state")
extern def touch() -> unit

@extern-name("forked_state")
extern def fork-state() -> text

@extern-name("interrupt_run")
extern def interrupt() -> unit

@extern-name("signal_self")
extern def signal-self(number: int) -> unit

@extern-name("sigint_when_blocked")
extern def sigint-when-blocked() -> unit
"""

_LIBRARY_PY = """\
import os
import signal
import subprocess
import sys
import time

from agl import runtime
from tests._proc_helpers import signal_when_sleeping_script, sleep_until_signalled
from tests.agl.programs.externs.process_host import forked_state


def _say(text):
    os.write(1, (text + "\\n").encode())


def _boom():
    raise RuntimeError("child failed")


def spawn_sleeper(tag):
    # Returns once the child is inside its `try`, so a termination reaches it there.
    ready, announce = os.pipe()

    def child():
        try:
            os.write(announce, b"r")
            sleep_until_signalled()
        finally:
            _say(f"{tag} terminated")
        return b""

    info = runtime.processes.fork(child, ())
    os.close(announce)
    os.read(ready, 1)
    os.close(ready)
    return info.id


def spawn_stubborn():
    # Returns once the child ignores SIGTERM, so only a SIGKILL ends it.
    ready, announce = os.pipe()

    def child():
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.write(announce, b"r")
        while True:
            time.sleep(60)

    info = runtime.processes.fork(child, ())
    os.close(announce)
    os.read(ready, 1)
    os.close(ready)
    return info.id


def spawn_finisher(tag):
    def child():
        time.sleep(0.1)
        _say(f"{tag} finished")
        return b""

    return runtime.processes.fork(child, ()).id


def spawn_marker(path):
    def child():
        time.sleep(0.2)
        open(path, "w").close()
        return b""

    return runtime.processes.fork(child, ()).id


def spawn_failure(path):
    info = runtime.processes.fork(_boom, ())
    with open(path, "a") as pids:
        pids.write(f"{info.pid}\\n")
    return info.id


def spawn_nested_failure(path):
    # The child forks a failing grandchild of its own and never consumes it.
    host = runtime.processes

    def child():
        with open(path, "a") as pids:
            pids.write(f"{os.getpid()}\\n{host.fork(_boom, ()).pid}\\n")
        return b""

    host.outcome(host.fork(child, ()).id)


def spawn_stateful_child():
    host = runtime.processes

    def child():
        runtime.state("own", lambda: 1, lambda value: _say("child state closed"))
        return b""

    host.outcome(host.fork(child, ()).id)


def fork_noisy_hook():
    # A fork hook leaves unterminated output in the stdout buffer.
    def hook(value):
        sys.stdout.write("hook ran;")
        return value

    runtime.state("noisy", lambda: 1, lambda value: None, fork=hook)
    host = runtime.processes
    host.outcome(host.fork(lambda: b"", ()).id)
    sys.stdout.write("\\n")


def consume_outcome(id):
    runtime.processes.outcome(id)


def detach_process(id):
    runtime.processes.detach(id)


def record_id(id, path):
    with open(path, "w") as file:
        file.write(id)


def touch_state():
    runtime.state("touched", lambda: 1, lambda value: _say("state closed"))


def interrupt_run():
    raise KeyboardInterrupt


def signal_self(number):
    os.kill(os.getpid(), number)
    time.sleep(5)


_senders = []


def sigint_when_blocked():
    # An outside process (not one of the host's children) interrupts this one once it is blocked.
    script = signal_when_sleeping_script(os.getpid(), 2)
    _senders.append(subprocess.Popen(["sh", "-c", script]))
"""


class _MarkingSessions(AgentDispatcherSessionHost):
    """Announces its cleanup in the owning process, and in forked children if *in_children*."""

    def __init__(self, in_children: bool = False) -> None:
        super().__init__(None)
        self._owner = os.getpid()
        self._in_children = in_children
        self.announce = True

    def close_all(self) -> None:
        owner = os.getpid() == self._owner
        if self.announce and (owner or self._in_children):
            os.write(1, (b"" if owner else b"child ") + b"sessions closed\n")
        super().close_all()


def _write_library(workdir: Path) -> None:
    (workdir / "procs.agl").write_text(_LIBRARY_AGL)
    (workdir / "procs.py").write_text(_LIBRARY_PY)


def _begin_case(name: str) -> None:
    """Start the output of scenario *name* in the shared stdout."""
    os.write(1, f"=={name}==\n".encode())


def _wait_for(path: Path) -> bool:
    deadline = time.monotonic() + DEADLOCK_TIMEOUT
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return path.exists()


@dataclass(frozen=True)
class _Scenarios:
    """What one isolated run returned for each scenario, and the output it produced."""

    results: dict[str, Any]
    output: dict[str, str]


def _run_scenarios(function: Callable[[Path], dict[str, Any]], workdir: Path) -> _Scenarios:
    """Run all the scenarios of *function* in one isolated run."""
    run = run_callable(function, workdir)
    sections = re.split(r"^==(\w+)==\n", run.stdout, flags=re.MULTILINE)
    return _Scenarios(run.value, dict(zip(sections[1::2], sections[2::2], strict=True)))


def _rejected_readings(workdir: Path) -> dict[str, bool]:
    _write_library(workdir)
    source = """\
import procs::*
record Tag
  text: text
instance Parse[Tag]
  def parse(source, origin) =
    let _ = spawn("reader child")
    raise CastError(message = "bad", source-type = "text", target-type = "Tag", raw = source)
@param let wanted: Tag = Tag("unset")
"""
    (workdir / "tags.agl").write_text(source)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    prepared = PipelineDriver.prepare_program(
        source + "program def main() -> unit =\n  let _ = wanted\n",
        roots=agl_roots(workdir),
        default_stdlib=True,
    )
    discovery = runtime.discover_programs(prepared)
    assert not discovery.diagnostics
    program = discovery.programs[0]
    param = next(p for p in discovery.params_for(program) if p.name == "wanted")
    _begin_case("program")
    result = preflight_arguments(
        runtime, prepared, program, param_values=host_values({param.key: "invalid"})
    )
    program_failed = isinstance(result, ArgumentPreflightFailure) and bool(
        result.result.diagnostics
    )
    session = repl_session_with_root(
        workdir,
        param_seed_resolver=lambda params, loaded: {
            p.key: declared_value("invalid") for p in params if p.name == "wanted"
        },
    )
    _begin_case("repl")
    entry = session.eval_entry("import tags")
    session.close()
    return {"program": program_failed, "repl": not entry.ok and bool(entry.diagnostics)}


def test_rejected_readings_terminate_attached_children(tmp_path: Path) -> None:
    scenarios = _run_scenarios(_rejected_readings, tmp_path)
    assert scenarios.results == {"program": True, "repl": True}
    assert scenarios.output["program"] == "reader child terminated\n"
    assert scenarios.output["repl"] == "reader child terminated\n"


def _trace_records(trace: Path, kind: str) -> list[dict[str, Any]]:
    records = (json.loads(line) for line in trace.read_text().splitlines())
    return [record for record in records if record["kind"] == kind]


# ---------------------------------------------------------------------------
# Runs (the signal handling of ``agm exec``)
# ---------------------------------------------------------------------------


def _run_program(
    workdir: Path, body: str, *, in_children: bool = False, trace_file: Path | None = None
) -> dict[str, Any]:
    """Run *body* as a script importing the library, under the signal handling of ``agm exec``."""
    runtime = PipelineDriver(
        session_host=_MarkingSessions(in_children),
        get_sandbox_context=None,
        resolve_agent_spec=None,
    )
    source = f"import procs::*\nimport std/os\n{body}\n"
    report: dict[str, Any] = {"exit": None, "ok": None, "interrupted": False}
    stderr = io.StringIO()
    try:
        with terminating_signals_exit(), contextlib.redirect_stderr(stderr):
            result = run_inline_code(
                runtime,
                source,
                roots=agl_roots(workdir),
                default_stdlib=True,
                trace_file=trace_file,
            )
        report["ok"] = result.ok
        report["raised"] = result.error is not None
    except SystemExit as exit_request:
        report["exit"] = exit_request.code
    except KeyboardInterrupt:
        report["interrupted"] = True
    report["stderr"] = stderr.getvalue()
    return report


_RUN_END_CLEANUP = "sessions closed\nstate closed\n"

# A program that forks a long sleeper, then ends abnormally in the given way.
_ABNORMAL_ENDS = {
    "raise": ('raise Abort(message = "boom")', {"raised": True}),
    "interrupt": ("interrupt()", {"interrupted": True}),
    "exit": ("os::exit(3)", {"exit": 3}),
    "sigterm": (f"signal-self({int(signal.SIGTERM)})", {"exit": 128 + signal.SIGTERM}),
    "sighup": (f"signal-self({int(signal.SIGHUP)})", {"exit": 128 + signal.SIGHUP}),
}


def _unconsumed_failures(workdir: Path, name: str, trace_file: Path | None) -> dict[str, Any]:
    """Fork two failing children, consume the second one's outcome, and end the run."""
    pids = workdir / f"{name}.pids"
    body = f'let kept = failing("{pids}")\nlet consumed = failing("{pids}")\nconsume(consumed)\n'
    report = _run_program(workdir, body, trace_file=trace_file)
    return {
        "report": report,
        "pids": [int(line) for line in pids.read_text().split()],
        "records": _trace_records(trace_file, "process_unconsumed") if trace_file else [],
        "writer": os.getpid(),
    }


def _run_scenario_family(workdir: Path) -> dict[str, Any]:
    _write_library(workdir)
    survivor = workdir / "survivor"
    plans: dict[str, tuple[str, dict[str, Any]]] = {
        "normal": ('touch()\nlet id = finisher("child")', {}),
        **{
            name: (f'touch()\nlet id = spawn("child")\n{trigger}', {})
            for name, (trigger, _) in _ABNORMAL_ENDS.items()
        },
        "detached": (f'detach(marker("{survivor}"))', {}),
        "child_teardown": ("touch()\nspawn-stateful()", {"in_children": True}),
        "noisy_hook": ("fork-noisy()", {}),
    }
    traces = {"traced": workdir / "trace.jsonl", "untraced": None}
    results: dict[str, Any] = {}
    for name, (body, options) in plans.items():
        _begin_case(name)
        results[name] = _run_program(workdir, body, **options)
    for name, trace in traces.items():
        _begin_case(name)
        results[name] = _unconsumed_failures(workdir, name, trace)
    results["survived"] = _wait_for(survivor)
    return results


def test_a_run_ends_children_before_sessions_and_companion_state(tmp_path: Path) -> None:
    runs = _run_scenarios(_run_scenario_family, tmp_path)
    results, output = runs.results, runs.output

    # A normal end settles the children, an abnormal one terminates them.
    assert results["normal"]["ok"]
    assert output["normal"] == "child finished\n" + _RUN_END_CLEANUP
    for name, (_, expected) in _ABNORMAL_ENDS.items():
        assert {key: results[name][key] for key in expected} == expected, name
        assert output[name] == "child terminated\n" + _RUN_END_CLEANUP, name

    # A detached child survives the run's end.
    assert results["detached"]["ok"]
    assert results["survived"]
    # The child's own state is closed last in the child; the run's sessions, then its state.
    assert output["child_teardown"] == (
        "child sessions closed\nchild state closed\n" + _RUN_END_CLEANUP
    )
    # The child does not repeat output a fork hook left buffered.
    assert output["noisy_hook"] == "hook ran;\nsessions closed\n"

    # An unconsumed failure at a normal end is warned of, and traced if there is a trace.
    for name in ("traced", "untraced"):
        # The warning names the call that forked the kept child (line 3), not the consumed one.
        warned = results[name]["report"]["stderr"]
        assert "process forked at <code>:3:12 " in warned, name
        assert ":4:" not in warned, name
    kept_pid, _ = results["traced"]["pids"]
    [record] = results["traced"]["records"]
    assert record["child_pid"] == kept_pid
    assert record["pid"] == results["traced"]["writer"]


# ---------------------------------------------------------------------------
# REPL sessions
# ---------------------------------------------------------------------------

_IMPORT = "import procs::*"


def _drive_repl(
    workdir: Path, steps: list[str], *, marking: bool = False, trace: Path | None = None
) -> list[bool]:
    """Evaluate the entries among *steps*, recording each one's success.

    Directives act on the session directly: ``!close``, ``!reset``, ``!mark X`` (announce X),
    ``!load PATH`` (record each loaded entry's success), ``!interrupted-reset`` (a reset
    whose wait for the ending processes gets a SIGINT; records whether the interrupt escaped)
    and ``!consume-recorded PATH`` (an entry consuming the process id ``save-id`` wrote to PATH).
    """
    sessions = _MarkingSessions() if marking else None
    session = repl_session_with_root(workdir, session_host=sessions, trace_path=trace)
    outcomes = []
    try:
        for step in steps:
            if step == "!close":
                session.close()
            elif step == "!reset":
                session.reset()
            elif step == "!interrupted-reset":
                interrupts = [signal.SIGINT]

                def interrupt(call: int) -> None:
                    if interrupts:
                        os.kill(os.getpid(), interrupts.pop())

                with before_each_poll(interrupt):
                    try:
                        session.reset()
                        outcomes.append(False)
                    except KeyboardInterrupt:
                        outcomes.append(True)
            elif step.startswith("!load "):
                outcomes.extend(result.ok for result in session.load_file(Path(step[6:])))
            elif step.startswith("!mark "):
                os.write(1, f"--{step.removeprefix('!mark ')}--\n".encode())
            elif step.startswith("!consume-recorded "):
                recorded = Path(step.removeprefix("!consume-recorded ")).read_text()
                outcomes.append(session.eval_entry(f'{_IMPORT}\nconsume("{recorded}")').ok)
            else:
                outcomes.append(session.eval_entry(step).ok)
    finally:
        if sessions is not None:
            sessions.announce = False
        session.close()
    return outcomes


_Plans = dict[str, tuple[list[str], dict[str, Any]]]


def _run_plans(workdir: Path, plans: _Plans) -> dict[str, Any]:
    """Drive each plan in a session of its own; the results are its entries' successes."""
    _write_library(workdir)
    results: dict[str, Any] = {}
    for name, (steps, options) in plans.items():
        _begin_case(name)
        results[name] = _drive_repl(workdir, steps, **options)
    return results


def _entry_scope_family(workdir: Path) -> dict[str, Any]:
    survivor = workdir / "survivor"

    def failing_entry(trigger: str) -> list[str]:
        return [
            _IMPORT,
            'spawn("earlier")',
            f'let failed = spawn("failed")\n{trigger}',
            "!mark after the failed entry",
            "!close",
        ]

    plans: _Plans = {
        "raise": (failing_entry('raise Abort(message = "boom")'), {}),
        "interrupt": (failing_entry("interrupt()"), {}),
        # A SIGINT from another process while the entry waits on its child, as a terminal's Ctrl-C.
        "sigint": (failing_entry("sigint-when-blocked()\nconsume(failed)"), {}),
        "close": (
            [
                _IMPORT,
                "touch()",
                'spawn("one")',
                'spawn("two")',
                f'detach(marker("{survivor}"))',
                "!mark before",
                "!close",
            ],
            {"marking": True},
        ),
        # The first child closes its state at exit; the second entry sets `debug` first, so
        # its child keeps the state. The parent's own state is kept too (`debug` is then on).
        "debug": (
            [_IMPORT, "fork-state()", "import std/config\nstd/config::debug := true\nfork-state()"],
            {},
        ),
    }
    entries = [
        'let kept = spawn("loaded")',
        'def fail() -> unit =\n  let failed = spawn("failed")\n  raise Abort(message = "boom")',
        "fail()",
        'spawn("unreached")',
    ]
    for name in ("plain", "transcript"):
        path = workdir / f"{name}.agl"
        text = "\n".join(entries) + "\n"
        if name == "transcript":
            text = "# agm:repl-transcript:v1\n" + "".join(
                f"# agm:entry:{len(entry)}\n{entry}\n" for entry in entries
            )
        path.write_text(text)
        plans[name] = (
            [
                _IMPORT,
                'spawn("earlier")',
                f"!load {path}",
                "!mark after load",
                "!close",
            ],
            {},
        )
    results = _run_plans(workdir, plans)
    results["survived"] = _wait_for(survivor)
    return results


def _reset_family(workdir: Path) -> dict[str, Any]:
    pids = workdir / "pids"
    trace = workdir / "trace.jsonl"
    survivor = workdir / "survivor"
    handled = workdir / "handled"
    plans: _Plans = {
        "reset": (
            [
                _IMPORT,
                "touch()",
                'spawn("before")',
                f'detach(marker("{survivor}"))',
                f'let handled = marker("{handled}.done")\nsave-id(handled, "{handled}")',
                "consume(handled)",
                "!reset",
                f"!consume-recorded {handled}",
                "!mark reset done",
                _IMPORT,
                'spawn("after")',
            ],
            {"marking": True},
        ),
        "interrupted_reset": (
            [_IMPORT, "touch()", "stubborn()", "let kept = 1", "!interrupted-reset", "kept"],
            {"marking": True},
        ),
        "nested_failure": ([_IMPORT, f'nested-failure("{pids}")', "!close"], {"trace": trace}),
    }
    results = _run_plans(workdir, plans)
    results["survived"] = _wait_for(survivor)
    results["pids"] = [int(line) for line in pids.read_text().split()]
    results["records"] = _trace_records(trace, "process_unconsumed")
    return results


def test_a_repl_entry_or_close_terminates_only_the_children_it_is_over_for(
    tmp_path: Path,
) -> None:
    sessions = _run_scenarios(_entry_scope_family, tmp_path)
    results, output = sessions.results, sessions.output

    for name in ("raise", "interrupt", "sigint"):
        assert results[name] == [True, True, False], name
        assert output[name] == (
            "failed terminated\n--after the failed entry--\nearlier terminated\n"
        ), name

    for name in ("plain", "transcript"):
        assert results[name] == [True, True, True, True, False], name
        failed, after, *survivors = output[name].splitlines()
        assert (failed, after) == ("failed terminated", "--after load--"), name
        assert sorted(survivors) == ["earlier terminated", "loaded terminated"], name

    # Closing terminates the children of every entry, but for a detached one.
    before, *children, sessions_closed, state_closed = output["close"].splitlines()
    assert before == "--before--"
    assert sorted(children) == ["one terminated", "two terminated"]
    assert (sessions_closed, state_closed) == ("sessions closed", "state closed")
    assert results["survived"]

    # A child carries the companion state hooks and the entry's debug setting.
    assert results["debug"] == [True, True, True]
    assert output["debug"] == "closed parent>child\n"


def test_a_reset_ends_processes_then_sessions_then_state(tmp_path: Path) -> None:
    sessions = _run_scenarios(_reset_family, tmp_path)
    results, output = sessions.results, sessions.output

    # The session stays usable.
    assert results["reset"][-2:] == [True, True]
    assert output["reset"] == (
        "before terminated\n" + _RUN_END_CLEANUP + "--reset done--\nafter terminated\n"
    )
    # The handle of a process is known before, and forgotten after.
    assert results["reset"][5:7] == [True, False]
    # A detached child survives.
    assert results["survived"]

    # An interrupt while the processes end escapes, yet the sessions and companion state closed
    # and the session cleared.
    assert results["interrupted_reset"] == [True, True, True, True, True, False]
    assert output["interrupted_reset"] == _RUN_END_CLEANUP

    # A child traces the failure of a grandchild that nobody consumed.
    child_pid, grandchild_pid = results["pids"]
    [record] = results["records"]
    assert record["child_pid"] == grandchild_pid
    assert record["pid"] == child_pid
