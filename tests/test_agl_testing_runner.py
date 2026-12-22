"""Running tests: one forked process each, scheduled, judged and cleaned up.

The runner forks, so every scenario runs in the isolated runner. Tests synchronize through
FIFOs; a process is known to be gone once a FIFO it held open for writing is at its end.
"""

from __future__ import annotations

import io
import os
import select
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import Diagnostic
from agnette.agl.runtime.process_records import Ended, Failed
from agnette.agl.testing.report import TextReport
from agnette.agl.testing.runner import (
    LoadedFile,
    RunSettings,
    SetupFailure,
    TimedOut,
    Verdict,
    compile_tests,
    run_tests,
)
from agnette.agl.testing.selection import resolve_targets
from agnette.agm.cli_support.exec_roots import prepare_entry_file
from tests.agl.isolated_runner import run_callable

_RUN_TIMEOUT = 90.0
# A test's own limit, for tests that are meant to reach it.
_SHORT = 0.9
_GRACE = 0.2

# Holds the FIFO ``$ALIVE`` open until killed, having said that it does.
_HOLD = 'exec 3>"$ALIVE"; echo up >&3; sleep 30'


# ---------------------------------------------------------------------------
# Scenario (runs inside the isolated subprocess)
# ---------------------------------------------------------------------------


def _load(file: Path, source: str) -> LoadedFile | Sequence[Diagnostic]:
    if file.name.startswith("refused"):
        return (Diagnostic("refused by the host"),)
    prepared = prepare_entry_file(file, source, module_paths=[], no_stdlib=False)
    assert prepared is not None
    return LoadedFile(PipelineDriver(get_sandbox_context=None, resolve_agent_spec=None), prepared)


def _failure(verdict: Verdict) -> list[object] | None:
    match verdict.failure:
        case None:
            return None
        case Ended(exit_code, signal):
            return ["Ended", exit_code, signal]
        case Failed(message):
            return ["Failed", message]
        case TimedOut(seconds):
            return ["TimedOut", seconds]
        case SetupFailure(diagnostics):
            return ["SetupFailure", list(diagnostics)]
        case error:
            return [error.type_name, str(error.fields.get("message")), error.line]


def _drain(fifo: int) -> str:
    """Everything written to *fifo*, once no process holds it open for writing."""
    # A FIFO nobody ever wrote to would not report its end.
    os.close(os.open(f"/proc/self/fd/{fifo}", os.O_WRONLY | os.O_NONBLOCK))
    os.set_blocking(fifo, True)
    data = b""
    while True:
        assert select.select([fifo], [], [], 20)[0], "a process outlived the run"
        if not (chunk := os.read(fifo, 4096)):
            return data.decode()
        data += chunk


def _scenario(
    workdir: Path,
    files: dict[str, str],
    targets: list[str],
    settings: dict[str, Any],
    release: str | None = None,
) -> dict[str, Any]:
    project = workdir / "project"
    for name, source in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.encode("utf-8", errors="surrogateescape"))
    os.chdir(project)
    trees = workdir / "trees"
    trees.mkdir()
    os.environ["TMPDIR"] = str(trees)
    tempfile.tempdir = None
    for name in ("ALIVE", "PING", "PONG"):
        os.mkfifo(workdir / name)
        os.environ[name] = str(workdir / name)
    os.environ["ORDER"] = str(workdir / "order")
    os.environ["RUNNER"] = str(os.getpid())
    alive = os.open(workdir / "ALIVE", os.O_RDONLY | os.O_NONBLOCK)

    compilation = compile_tests(resolve_targets(targets, cwd=project, package_root=project), _load)
    out, err = io.StringIO(), io.StringIO()
    report = TextReport(out, err)
    report.compilation(compilation)
    emitted: list[str] = []

    def emit(verdict: Verdict) -> None:
        report.verdict(verdict)
        emitted.append(verdict.run.test.path[-1])
        if verdict.run.test.path[-1] == release:
            with open(os.environ["PING"], "w") as fifo:
                fifo.write("released")

    interrupted: list[object] = []
    verdicts: tuple[Verdict, ...] = ()
    try:
        verdicts = run_tests(compilation, RunSettings(grace=_GRACE, **settings), emit)
    except KeyboardInterrupt:
        interrupted = ["KeyboardInterrupt"]
    except SystemExit as exc:
        interrupted = ["SystemExit", exc.code]
    else:
        report.summary(compilation, verdicts)
    return {
        "verdicts": {
            verdict.run.test.path[-1]: {
                "status": verdict.status.value,
                "failure": _failure(verdict),
                "blocked": [
                    [r.kind.value, None if r.location is None else r.location.line]
                    for r in verdict.blocked
                ],
                "output": verdict.output,
                "duration": verdict.duration,
            }
            for verdict in verdicts
        },
        "files": [failure.file.name for failure in compilation.failures],
        "emitted": emitted,
        "report": out.getvalue(),
        "interrupted": interrupted,
        # The compiler keeps a cache of its own in TMPDIR.
        "leftovers": [name for name in os.listdir(trees) if name.startswith("agm-test-")],
        "alive": _drain(alive),
    }


def _run(
    tmp_path: Path,
    files: dict[str, str],
    *targets: str,
    jobs: int = 4,
    timeout: float = 60.0,
    fail_fast: bool = False,
    release: str | None = None,
) -> dict[str, Any]:
    args = {
        "files": files,
        "targets": list(targets) or list(files),
        "settings": {"jobs": jobs, "timeout": timeout, "fail_fast": fail_fast},
        "release": release,
    }
    result: dict[str, Any] = run_callable(_scenario, tmp_path, args, timeout=_RUN_TIMEOUT).value
    assert result["leftovers"] == []
    return result


def _statuses(result: dict[str, Any]) -> dict[str, str]:
    return {name: verdict["status"] for name, verdict in result["verdicts"].items()}


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


_OUTCOMES = """import std/os
import std/ps
import std/test::*

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; sleep 30')

@test
def passes() -> unit = ()

@test
def raises() -> unit =
  assert(false, "wrong")

@test
def exits-zero() -> unit =
  let _ = ps::fork(hold)
  let _ = exec("cat \\"$PONG\\"")
  os::exit(0)

@test
def exits-nonzero() -> unit =
  os::exit(3)

@test
def is-killed() -> unit =
  print "before the signal"
  let _ = exec("kill -KILL $PPID")
"""


def test_only_a_returning_test_passes(tmp_path: Path) -> None:
    result = _run(tmp_path, {"suite.agl": _OUTCOMES})

    assert _statuses(result) == {
        "passes": "passed",
        "raises": "failed",
        "exits-zero": "failed",
        "exits-nonzero": "failed",
        "is-killed": "failed",
    }
    failures = {name: verdict["failure"] for name, verdict in result["verdicts"].items()}
    assert failures["passes"] is None
    assert failures["raises"] == ["AssertionError", "wrong", 13]
    # The process exit, not an error of it: the session's teardown ran on the way out.
    assert failures["exits-zero"] == ["Ended", 0, None]
    assert result["alive"] == "up\n"
    assert failures["exits-nonzero"] == ["Ended", 3, None]
    assert failures["is-killed"] == ["Ended", None, 9]
    assert "before the signal" in result["verdicts"]["is-killed"]["output"]


def test_a_test_that_overruns_is_ended_with_the_processes_it_started(tmp_path: Path) -> None:
    source = f"""import std/ps

def hold() -> unit =
  let _ = exec('{_HOLD}')

@test
def hangs() -> unit =
  print "started"
  let _ = ps::fork(hold)
  hold()

@test
def passes() -> unit = ()
"""

    result = _run(tmp_path, {"suite.agl": source}, timeout=_SHORT)

    assert _statuses(result) == {"hangs": "failed", "passes": "passed"}
    hangs = result["verdicts"]["hangs"]
    assert hangs["failure"] == ["TimedOut", _SHORT]
    assert hangs["duration"] >= _SHORT
    assert "started" in hangs["output"]
    # Both started, and both are gone.
    assert result["alive"] == "up\nup\n"


def test_a_passing_test_leaves_nothing_in_its_process_group(tmp_path: Path) -> None:
    # The companion's process stays in the test's process group and keeps running.
    command = 'exec 3>"$ALIVE"; echo up >&3; echo ready; exec >/dev/null; sleep 30'
    companion = f"""import subprocess

def start() -> None:
    process = subprocess.Popen(["sh", "-c", {command!r}], stdout=subprocess.PIPE)
    process.stdout.readline()
"""
    source = """extern def start() -> unit

@test
def leaves-a-process() -> unit = start()
"""

    result = _run(tmp_path, {"suite.agl": source, "suite.py": companion}, "suite.agl")

    assert _statuses(result) == {"leaves-a-process": "passed"}
    assert result["alive"] == "up\n"


def test_a_file_that_does_not_compile_fails_alone(tmp_path: Path) -> None:
    files = {
        "a_broken.agl": '@test\ndef t() -> unit = 1 + "a"\n',
        "b_empty.agl": "let none: array[int] = []\n\n@test\n@cases(none)\ndef t(n: int) -> "
        "unit = ()\n",
        "c_binary.agl": "@test\ndef t() -> unit = () # \udcff\n",
        "d_good.agl": "@test\ndef good() -> unit = ()\n",
        "refused.agl": "@test\ndef t() -> unit = ()\n",
    }

    result = _run(tmp_path, files)

    assert result["files"] == ["a_broken.agl", "b_empty.agl", "c_binary.agl", "refused.agl"]
    assert _statuses(result) == {"good": "passed"}
    for name in result["files"]:
        assert name in result["report"]
    assert "refused by the host" in result["report"]


def test_a_test_that_cannot_be_set_up_fails(tmp_path: Path) -> None:
    files = {
        "suite.agl": "extern def probe() -> unit\n\n@test\ndef t() -> unit = probe()\n",
        "suite.py": "raise RuntimeError('broken companion')\n",
    }

    result = _run(tmp_path, files, "suite.agl")

    failure = result["verdicts"]["t"]["failure"]
    assert failure[0] == "SetupFailure"
    assert "broken companion" in failure[1][0]
    assert "broken companion" in result["report"]


def test_an_error_of_the_interpreters_process_fails_the_test(tmp_path: Path) -> None:
    files = {
        "suite.agl": "extern def probe() -> unit\n\n@test\ndef t() -> unit = probe()\n",
        "suite.py": "def probe() -> None:\n    raise MemoryError('exhausted')\n",
    }

    result = _run(tmp_path, files, "suite.agl")

    assert _statuses(result) == {"t": "failed"}


# ---------------------------------------------------------------------------
# Output, isolation and effects
# ---------------------------------------------------------------------------


def test_output_is_captured_from_every_writer_in_order(tmp_path: Path) -> None:
    source = """import std/env
import std/os
import std/ps

def shout() -> unit =
  print "from a fork"

@test
def writes() -> unit =
  print "from AgL"
  env::environ.vars["VISUAL"] := "echo from-a-subprocess; : "
  os::edit("note")
  env::environ.vars["VISUAL"] := "echo to-stderr >&2; printf 'bad:\\\\377\\\\n'; : "
  os::edit("note")
  print exec("echo from-exec").stdout
  ps::wait(ps::fork(shout))
"""

    result = _run(tmp_path, {"suite.agl": source})

    output = result["verdicts"]["writes"]["output"]
    expected = ["from AgL", "from-a-subprocess", "to-stderr", "bad:\ufffd", "from-exec"]
    positions = [output.index(part) for part in [*expected, "from a fork"]]
    assert positions == sorted(positions)


def test_each_test_starts_from_fresh_state(tmp_path: Path) -> None:
    body = """  count := count + 1
  assert-eq(count, 1)
  assert-eq(exec("ls -A . \\"$TMPDIR\\" | grep -v : | grep . || true").stdout, "")
  assert-eq(env::environ.vars["TMPDIR"], "%{os::temp-dir()}")
  let _ = exec("touch mine \\"$TMPDIR/mine\\"")
  print os::cwd()
  print os::temp-dir()
"""
    source = f"""import std/env
import std/os
import std/test::*

var count = 0

@test
def first() -> unit =
{body}
@test
def second() -> unit =
{body}"""

    result = _run(tmp_path, {"suite.agl": source}, jobs=1)

    assert _statuses(result) == {"first": "passed", "second": "passed"}, result["report"]
    first, second = (result["verdicts"][n]["output"].split() for n in ("first", "second"))
    assert [Path(path).name for path in first] == ["work", "tmp"]
    assert [Path(path).name for path in second] == ["work", "tmp"]
    assert not set(first) & set(second)


def test_a_refused_effect_fails_the_test_even_when_caught(tmp_path: Path) -> None:
    source = """import std/ps

def swallow() -> unit =
  try
    let _ = ask("hi")
  catch BlockedEffectError =>
    ()

@test
def raised() -> unit =
  let _ = ask("hi")

@test
def caught() -> unit = swallow()

@test
def in-a-fork() -> unit = ps::wait(ps::fork(swallow))
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert _statuses(result) == {"raised": "failed", "caught": "failed", "in-a-fork": "failed"}
    verdicts = result["verdicts"]
    assert verdicts["raised"]["failure"][0] == "BlockedEffectError"
    assert verdicts["caught"]["failure"] is None
    assert verdicts["caught"]["blocked"] == [["agent", 5]]
    assert verdicts["in-a-fork"]["blocked"] == [["agent", 5]]


def test_a_packages_companion_is_loaded_and_runs_in_the_working_directory(
    tmp_path: Path,
) -> None:
    files = {
        "package.toml": '[package]\nname = "my-lib"\nversion = "1.0.0"\n',
        "src/where.agl": "extern def where() -> text\n",
        "src/where.py": "import os\n\ndef where() -> str:\n"
        "    return os.path.basename(os.getcwd())\n",
        "tests/where.agl": "import my-lib/where::*\nimport std/test::*\n\n@test\n"
        'def is-isolated() -> unit =\n  assert-eq(where(), "work")\n',
    }

    result = _run(tmp_path, files, ".")

    assert _statuses(result) == {"is-isolated": "passed"}, result["report"]


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


def test_tests_run_together_and_are_reported_in_order(tmp_path: Path) -> None:
    # The first ends only once the second has run.
    source = """@test
def first() -> unit =
  let _ = exec("cat \\"$PING\\"")

@test
def second() -> unit =
  let _ = exec("echo go >\\"$PING\\"")
"""

    result = _run(tmp_path, {"suite.agl": source}, jobs=2)

    assert _statuses(result) == {"first": "passed", "second": "passed"}
    assert result["emitted"] == ["first", "second"]


def test_a_verdict_is_emitted_as_soon_as_those_before_it_are_known(tmp_path: Path) -> None:
    source = """@test
def first() -> unit = ()

@test
def second() -> unit =
  let _ = exec("cat \\"$PING\\"")
"""

    result = _run(tmp_path, {"suite.agl": source}, release="first")

    assert _statuses(result) == {"first": "passed", "second": "passed"}


def test_no_more_tests_than_jobs_run_at_a_time_and_they_start_in_order(tmp_path: Path) -> None:
    case = """@test
def {name}() -> unit =
  let _ = exec("echo start-{name} >>\\"$ORDER\\"; echo end-{name} >>\\"$ORDER\\"")
"""
    check = """@test
def check() -> unit =
  print exec("cat \\"$ORDER\\"").stdout
"""
    source = "\n".join([case.format(name=name) for name in ("c", "a", "b")] + [check])

    result = _run(tmp_path, {"suite.agl": source}, jobs=1)

    assert result["verdicts"]["check"]["output"].split() == [
        "start-c",
        "end-c",
        "start-a",
        "end-a",
        "start-b",
        "end-b",
    ]


def test_fail_fast_terminates_the_running_and_starts_nothing_more(tmp_path: Path) -> None:
    source = f"""import std/test::*

@test
def done-before() -> unit = ()

@test
def running() -> unit =
  let _ = exec('exec 4>"$PONG"; {_HOLD}')

@test
def failing() -> unit =
  let _ = exec("head -n 0 \\"$PONG\\"")
  assert(false)

@test
def never-started() -> unit = ()
"""

    result = _run(tmp_path, {"suite.agl": source}, jobs=2, fail_fast=True)

    assert _statuses(result) == {
        "done-before": "passed",
        "running": "not run",
        "failing": "failed",
        "never-started": "not run",
    }
    assert result["emitted"] == ["done-before", "running", "failing", "never-started"]


def test_fail_fast_counts_a_file_that_does_not_compile(tmp_path: Path) -> None:
    files = {
        "a.agl": "@test\ndef t() -> unit = missing\n",
        "b.agl": "@test\ndef b() -> unit = ()\n",
    }

    result = _run(tmp_path, files, fail_fast=True)

    assert _statuses(result) == {"b": "not run"}
    assert result["files"] == ["a.agl"]


def test_without_fail_fast_every_test_runs(tmp_path: Path) -> None:
    source = "import std/test::*\n\n@test\ndef a() -> unit = assert(false)\n\n@test\n"
    source += "def b() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, jobs=1)

    assert _statuses(result) == {"a": "failed", "b": "passed"}


def test_a_termination_signal_ends_the_tests_and_removes_their_files(tmp_path: Path) -> None:
    source = """@test
def interrupts() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; kill -TERM "$RUNNER"; sleep 30')
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert result["interrupted"] == ["SystemExit", 143]
    assert result["alive"] == "up\n"


def test_an_interrupt_ends_the_tests_and_removes_their_files(tmp_path: Path) -> None:
    source = """@test
def interrupts() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; kill -INT "$RUNNER"; sleep 30')
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert result["interrupted"] == ["KeyboardInterrupt"]
    assert result["alive"] == "up\n"
