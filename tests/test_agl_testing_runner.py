"""Running tests: one forked process each, scheduled, judged and cleaned up.

The runner forks, so every scenario runs in the isolated runner. Tests synchronize through
FIFOs; a process is known to be gone once a FIFO it held open for writing is at its end.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import re
import select
import shutil
import signal
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import Diagnostic
from agnette.agl.pipeline import ParsedEntry
from agnette.agl.runtime.process_records import Ended, Failed
from agnette.agl.runtime.processes import TERMINATION_GRACE
from agnette.agl.testing.report import TextReport
from agnette.agl.testing.runner import (
    LoadedFile,
    Reported,
    RunSettings,
    TimedOut,
    Verdict,
    compile_tests,
    run_tests,
)
from agnette.agl.testing.selection import resolve_targets
from agnette.agm.cli_support.exec_roots import prepare_entry_file
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK
from tests.agl.isolated_runner import run_callable


def test_unselected_table_does_not_load_companions(tmp_path: Path) -> None:
    run_callable(_unselected_table_does_not_load_companions, tmp_path)


def _unselected_table_does_not_load_companions(tmp_path: Path) -> None:
    (tmp_path / "suite.agl").write_text("""extern def unused() -> unit

record Item
  value: int

instance Show[Item]
  def show(self) = "%{self.value}"

@test
@cases([Item(1)])
def table(item: Item) -> unit = ()

@test
def selected() -> unit = ()
""")
    (tmp_path / "suite.py").write_text('raise ImportError("unrelated")\n')
    targets = resolve_targets(["suite.agl::selected"], cwd=tmp_path, package_root=None)
    compilation = compile_tests(targets, _load)
    assert not compilation.failures
    assert [test.test.path for test in compilation.selection.tests] == [("selected",)]


# Every test's limit. A test meant to overrun it does so by the clock jumping past it.
_LIMIT = 60.0

# Holds the FIFO ``$ALIVE`` open until killed, having said that it does.
_HOLD = f'exec 3>"$ALIVE"; echo up >&3; sleep {OUTLIVES_DEADLOCK}'


# ---------------------------------------------------------------------------
# Scenario (runs inside the isolated subprocess)
# ---------------------------------------------------------------------------


def _load(file: Path, parsed: ParsedEntry) -> LoadedFile | Sequence[Diagnostic]:
    if file.name.startswith("refused"):
        return (Diagnostic("refused by the host"),)
    prepared = prepare_entry_file(file, parsed.source, module_paths=[], no_stdlib=False)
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
        case Reported(text):
            return ["Reported", text]


def _drain(fifo: int) -> str:
    """Everything written to *fifo*, once no process holds it open for writing."""
    # A FIFO nobody ever wrote to would not report its end.
    os.close(os.open(f"/proc/self/fd/{fifo}", os.O_WRONLY | os.O_NONBLOCK))
    os.set_blocking(fifo, True)
    data = b""
    while True:
        assert select.select([fifo], [], [], DEADLOCK_TIMEOUT)[0], "a process outlived the run"
        if not (chunk := os.read(fifo, 4096)):
            return data.decode()
        data += chunk


def _jump_clock(alive: int, announcements: int, seen: list[bytes], jumps: int) -> None:
    """Make this process's monotonic clock jump by the limit once *alive* said ``up`` so often.

    The limit is covered in *jumps* equal steps, one per last announcements.
    """
    real = time.monotonic
    runner = os.getpid()
    offset = 0.0

    def clock() -> float:
        nonlocal offset
        if os.getpid() == runner and offset < _LIMIT:
            with contextlib.suppress(BlockingIOError):
                seen.append(os.read(alive, 4096))
            said = b"".join(seen).count(b"up\n")
            offset = _LIMIT / jumps * max(0, said - announcements + jumps)
        return real() + offset

    time.monotonic = clock


def _fall_behind() -> None:
    """Return once a child has exited unreaped, with the clock past every running test's limit."""
    os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT)
    real = time.monotonic
    time.monotonic = lambda: real() + _LIMIT


def _interrupt_removal() -> None:
    """Send this process SIGTERM as it starts removing a tree."""
    remove = shutil.rmtree

    def rmtree(*args: Any, **kwargs: Any) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        remove(*args, **kwargs)

    shutil.rmtree = rmtree


def _keep_work_directories() -> None:
    """Fail the removal of every ``work`` directory, as if something kept writing into it."""
    remove = os.rmdir

    def rmdir(path: str, *, dir_fd: int | None = None) -> None:
        if os.path.basename(path) == "work":
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        remove(path, dir_fd=dir_fd)

    os.rmdir = rmdir


def _break_the_interpreter() -> None:
    """Make every run of a test raise an internal error."""

    def run_test(*args: object, **kwargs: object) -> None:
        raise ValueError("broken inside")

    setattr(PipelineDriver, "run_test", run_test)


def _scenario(
    workdir: Path,
    files: dict[str, str],
    targets: list[str],
    settings: dict[str, Any],
    release: str | None = None,
    overrun_after: int | None = None,
    jumps: int = 1,
    stall: str | None = None,
    invoked_from: str | None = None,
    sabotage: str | None = None,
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
    for name in ("ALIVE", "PING", "PONG", "HOLD"):
        os.mkfifo(workdir / name)
        os.environ[name] = str(workdir / name)
    os.environ["ORDER"] = str(workdir / "order")
    os.environ["RUNNER"] = str(os.getpid())
    alive = os.open(workdir / "ALIVE", os.O_RDONLY | os.O_NONBLOCK)
    # Processes reading a line of ``$HOLD`` stay until the run is over.
    hold = os.open(workdir / "HOLD", os.O_RDWR)
    seen: list[bytes] = []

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
        if verdict.run.test.path[-1] == stall:
            _fall_behind()

    if invoked_from is not None:
        invoked = workdir / invoked_from
        invoked.mkdir()
        os.environ["INVOKED"] = str(invoked)
        os.chdir(invoked)
    if overrun_after is not None:
        _jump_clock(alive, overrun_after, seen, jumps)
    if sabotage == "interrupt-removal":
        _interrupt_removal()
    elif sabotage == "keep-work":
        _keep_work_directories()
    elif sabotage == "old-pwd":
        os.environ["OLDPWD"] = str(workdir)
    elif sabotage == "internal-error":
        _break_the_interpreter()
    interrupted: list[object] = []
    verdicts: tuple[Verdict, ...] = ()
    try:
        verdicts = run_tests(compilation, RunSettings(**settings), emit)
    except KeyboardInterrupt:
        interrupted = ["KeyboardInterrupt"]
    except SystemExit as exc:
        interrupted = ["SystemExit", exc.code]
    else:
        report.summary(compilation, verdicts)
    os.write(hold, b"released\n" * 8)
    order = workdir / "order"
    return {
        "verdicts": {
            verdict.run.test.path[-1]: {
                "status": verdict.status.value,
                "failure": _failure(verdict),
                "blocked": [
                    [r["kind"], None if r["location"] is None else r["location"]["line"]]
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
        "alive": b"".join(seen).decode() + _drain(alive),
        "order": order.read_text() if order.exists() else "",
    }


def _run(
    tmp_path: Path,
    files: dict[str, str],
    *targets: str,
    jobs: int = 4,
    fail_fast: bool = False,
    show_output: bool = False,
    grace: float = TERMINATION_GRACE,
    release: str | None = None,
    overrun_after: int | None = None,
    jumps: int = 1,
    stall: str | None = None,
    invoked_from: str | None = None,
    sabotage: str | None = None,
) -> dict[str, Any]:
    args = {
        "files": files,
        "targets": list(targets) or list(files),
        "settings": {
            "jobs": jobs,
            "timeout": _LIMIT,
            "fail_fast": fail_fast,
            "show_output": show_output,
            "grace": grace,
        },
        "release": release,
        "overrun_after": overrun_after,
        "jumps": jumps,
        "stall": stall,
        "invoked_from": invoked_from,
        "sabotage": sabotage,
    }
    result: dict[str, Any] = run_callable(_scenario, tmp_path, args, timeout=DEADLOCK_TIMEOUT).value
    if sabotage != "keep-work":
        assert result["leftovers"] == []
    return result


def _statuses(result: dict[str, Any]) -> dict[str, str]:
    return {name: verdict["status"] for name, verdict in result["verdicts"].items()}


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


# Files of tests that end in every way, for one run.
_JUDGED = {
    "outcomes.agl": """import std/os
import std/ps
import std/test::*

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; sleep 600')

@test
def passes() -> unit =
  print "quiet"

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
""",
    # Neither is delayed by the process that it leaves.
    "forks.agl": """import std/ps

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; read line <"$HOLD"')

@test
def detaches() -> unit =
  ps::detach(ps::fork(hold))
  let _ = exec("cat \\"$PONG\\"")

@test
def killed-beside-its-fork() -> unit =
  let _ = ps::fork(hold)
  let _ = exec("cat \\"$PONG\\"; kill -KILL $PPID")
""",
    # The process that a test leaves in its group keeps running, and holds the lock that the
    # next test needs.
    "leaves.agl": """extern def start() -> unit
extern def wait() -> unit

@test
def leaves-a-process() -> unit = start()

@test
def needs-its-end() -> unit = wait()
""",
    "leaves.py": """import fcntl, os, subprocess

def lock() -> int:
    descriptor = os.open(os.environ["ORDER"], os.O_CREAT | os.O_RDWR)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return descriptor

def start() -> None:
    command = 'exec 3>"$ALIVE"; echo up >&3; echo ready; exec >/dev/null; sleep 600'
    process = subprocess.Popen(
        ["sh", "-c", command], stdout=subprocess.PIPE, pass_fds=[lock()]
    )
    process.stdout.readline()

def wait() -> None:
    lock()
""",
    "unloadable.agl": """extern def probe() -> unit

@test
def is-not-set-up() -> unit = probe()
""",
    "unloadable.py": "raise RuntimeError('broken companion')\n",
    "companion.agl": """extern def exhaust() -> unit
extern def fail() -> unit
extern def die() -> unit
extern def interrupt() -> text

exception Deep extends Exception
  value: json

record Item
  value: int

instance Show[Item]
  def show(self) = interrupt()

exception Broken extends Exception
  item: Item

@test
def fails-in-python() -> unit = exhaust()

@test
def raises-a-surrogate() -> unit = fail()

@test
def raises-a-deep-value() -> unit =
  var v: json = []
  var i = 0
  while i < 20000 do
    v := [v]
    i := i + 1
  raise Deep(message = "deep", value = v)

@test
def is-signalled-as-it-is-shown() -> unit = raise Broken(message = "original", item = Item(1))

@test
def dies-within-a-line() -> unit = die()
""",
    "companion.py": """import os
import signal
import sys

from agl import AglException, nominals

def exhaust() -> None:
    raise MemoryError('exhausted')

def fail() -> None:
    raise AglException(nominals.std.errors.RangeError(message='odd \\udcff'))

def die() -> None:
    sys.stdout.write('partial-out ')
    sys.stderr.write('partial-err')
    os.kill(os.getpid(), signal.SIGKILL)

def interrupt() -> str:
    os.kill(os.getpid(), signal.SIGTERM)
    return 'unreachable'
""",
    "effects.agl": """import std/ps
import std/test
import helper::{reach}

def swallow() -> unit =
  try
    let _ = ask("hi")
  catch BlockedEffectError =>
    ()

def ask-here() -> unit =
  let _ = ask("hi")

# A fake lasts only as long as the test installing it.
@test
def faked() -> unit =
  let _ = std/test::fake-agent(fn(_) => "faked")
  let _ = ask("hi")

@test
def asks() -> unit = ask-here()

@test
def asks-elsewhere() -> unit = reach()

@test
def caught() -> unit = swallow()

@test
def in-a-fork() -> unit = ps::wait(ps::fork(swallow))
""",
    "helper.agl": '\n\ndef reach() -> unit =\n  let _ = ask("hi")\n',
    "u_ill_typed.agl": '@test\ndef t() -> unit = 1 + "a"\n',
    "v_no_cases.agl": """let none: array[int] = []

@test
@cases(none)
def t(n: int) -> unit = ()
""",
    "w_binary.agl": "@test\ndef t() -> unit = () # \udcff\n",
    "refused.agl": "@test\ndef t() -> unit = ()\n",
}


def test_each_test_is_judged_by_how_it_ends(tmp_path: Path) -> None:
    targets = [name for name in _JUDGED if name.endswith(".agl") and name != "helper.agl"]
    result = _run(tmp_path, _JUDGED, *targets, jobs=1)

    passing = {"passes", "detaches", "leaves-a-process", "needs-its-end", "faked"}
    assert {name for name, status in _statuses(result).items() if status == "passed"} == passing
    assert {status for name, status in _statuses(result).items() if name not in passing} == {
        "failed"
    }
    failures = {name: verdict["failure"] for name, verdict in result["verdicts"].items()}
    outputs = {name: verdict["output"] for name, verdict in result["verdicts"].items()}
    report = result["report"]
    ended = {
        name: failure[1:] for name, failure in failures.items() if failure and failure[0] == "Ended"
    }
    assert ended == {
        # The process exit, not an error of it: the session's teardown ran on the way out.
        "exits-zero": [0, None],
        "exits-nonzero": [3, None],
        "is-killed": [None, 9],
        "killed-beside-its-fork": [None, 9],
        "dies-within-a-line": [None, 9],
    }
    # Every process that the tests started is gone.
    assert result["alive"] == "up\n" * 4

    # The output of a passing test is kept only to be shown.
    assert outputs["passes"] == ""
    assert "before the signal" in outputs["is-killed"]
    assert outputs["dies-within-a-line"] == "partial-out partial-err"

    reported = {
        "raises": ["AssertionError", "wrong", "outcomes.agl:14:"],
        "is-not-set-up": ["broken companion"],
        "fails-in-python": ["ExternError", "MemoryError: exhausted"],
        "raises-a-surrogate": ["RangeError", "odd", "companion.agl:22:"],
        "raises-a-deep-value": ["Deep", "deep", "companion.agl:"],
        "is-signalled-as-it-is-shown": ["Broken", "original"],
        "asks": ["BlockedEffectError"],
        "asks-elsewhere": ["BlockedEffectError"],
    }
    for name, parts in reported.items():
        kind, text = failures[name]
        assert kind == "Reported", (name, text)
        assert [part for part in parts if part not in text or part not in report] == [], name

    # A refused effect fails a test that caught it.
    for name in ("caught", "in-a-fork"):
        assert failures[name] is None
        assert result["verdicts"][name]["blocked"] == [["agent", 7]]
    # It is placed as the exception is, in whatever module.
    for name, place in {
        "asks": r"effects\.agl:12:\d+",
        "asks-elsewhere": r"helper\.agl:4:\d+",
    }.items():
        [place] = re.findall(r"\S*" + place, failures[name][1])
        lines = [line for line in report.splitlines() if "is blocked" in line and place in line]
        assert len(lines) == 2, (name, report)

    # Files that do not compile fail alone.
    assert set(result["files"]) == {
        "u_ill_typed.agl",
        "v_no_cases.agl",
        "w_binary.agl",
        "refused.agl",
    }
    assert [name for name in result["files"] if name not in report] == []
    assert "refused by the host" in report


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

    result = _run(tmp_path, {"suite.agl": source}, jobs=1, overrun_after=2)

    assert _statuses(result) == {"hangs": "failed", "passes": "passed"}
    hangs = result["verdicts"]["hangs"]
    assert hangs["failure"] == ["TimedOut", _LIMIT]
    assert hangs["duration"] >= _LIMIT
    assert "started" in hangs["output"]
    # Both started, and both are gone.
    assert result["alive"] == "up\nup\n"


def test_an_internal_error_fails_the_test_with_its_traceback(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="internal-error")

    verdict = result["verdicts"]["t"]
    kind, message = verdict["failure"]
    assert kind == "Failed"
    assert "broken inside" in message
    assert "Traceback" in verdict["output"]


# ---------------------------------------------------------------------------
# Output, isolation and effects
# ---------------------------------------------------------------------------


_FRESH = """  count := count + 1
  assert-eq(count, 1)
  assert-eq(shell("ls -A . \\"$TMPDIR\\" | grep -v : | grep . || true").stdout, "")
  assert-eq(env::environ.vars["TMPDIR"], "%{os::temp-dir()}")
  let _ = exec("touch mine \\"$TMPDIR/mine\\"")
  print os::cwd()
  print os::temp-dir()
"""
_ORDERED = """  let _ = exec("echo start-{name} >>\\"$ORDER\\"; echo end-{name} >>\\"$ORDER\\"")
"""
_SHOWN = f"""import std/env
import std/os
import std/ps
import std/test::*

var count = 0

def shout() -> unit =
  print "from a fork"

def fail() -> unit = raise Abort(message = "child")

@test
def writes() -> unit =
  print "from AgL"
  env::environ.vars["VISUAL"] := "echo from-a-subprocess; : "
  os::edit("note")
  env::environ.vars["VISUAL"] := "echo to-stderr >&2; printf 'bad:\\\\377\\\\n'; : "
  os::edit("note")
  print shell("echo from-exec").stdout
  ps::wait(ps::fork(shout))

@test
def forgets-a-fork() -> unit =
  let _ = ps::fork(fail)

@test
def first() -> unit =
{_FRESH}
@test
def second() -> unit =
{_FRESH}
@test
def c() -> unit =
{_ORDERED.format(name="c")}
@test
def a() -> unit =
{_ORDERED.format(name="a")}
@test
def b() -> unit =
{_ORDERED.format(name="b")}
@test
def prints-the-order() -> unit =
  print shell("cat \\"$ORDER\\"").stdout

@test
def names-its-directory() -> unit =
  assert-eq(env::getenv("PWD"), os::cwd())
  assert-eq(env::getenv?("OLDPWD"), None)
  assert-eq(exec::[text]("pwd -L; pwd -P").lines(), [os::cwd(), os::cwd()])
  # No test needs the directory that the run was invoked from.
  let _ = exec("rmdir \\"$INVOKED\\"")

@test
def passes-without-it() -> unit = ()

@test
def fails-without-it() -> unit =
  assert(false, "wrong")
"""


def test_tests_run_one_by_one_in_fresh_state_and_show_their_output(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {"suite.agl": _SHOWN},
        jobs=1,
        show_output=True,
        invoked_from="invoked",
        sabotage="old-pwd",
    )

    assert {name for name, status in _statuses(result).items() if status != "passed"} == {
        "fails-without-it"
    }, result["report"]
    kind, text = result["verdicts"]["fails-without-it"]["failure"]
    assert kind == "Reported"
    assert "wrong" in text
    outputs = {name: verdict["output"] for name, verdict in result["verdicts"].items()}

    # Every writer's output is captured, in order.
    expected = ["from AgL", "from-a-subprocess", "to-stderr", "bad:\ufffd", "from-exec"]
    positions = [outputs["writes"].index(part) for part in [*expected, "from a fork"]]
    assert positions == sorted(positions)
    # A forked process nobody awaits is warned of by its place.
    assert "suite.agl:25:" in outputs["forgets-a-fork"]

    first, second = (outputs[name].split() for name in ("first", "second"))
    assert [Path(path).name for path in first] == ["work", "tmp"]
    assert [Path(path).name for path in second] == ["work", "tmp"]
    assert not set(first) & set(second)

    # With one job, no two tests run at a time, and they start in the order written.
    assert outputs["prints-the-order"].split() == [
        f"{step}-{name}" for name in "cab" for step in ("start", "end")
    ]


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


def test_a_termination_signal_ends_the_tests_and_removes_their_files(tmp_path: Path) -> None:
    source = """@test
def interrupts() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; kill -TERM "$RUNNER"; sleep 600')
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert result["interrupted"] == ["SystemExit", 143]
    assert result["alive"] == "up\n"


def test_an_interrupt_ends_the_tests_and_removes_their_files(tmp_path: Path) -> None:
    source = """@test
def interrupts() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; kill -INT "$RUNNER"; sleep 600')
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert result["interrupted"] == ["KeyboardInterrupt"]
    assert result["alive"] == "up\n"


def test_a_test_slow_to_terminate_does_not_hold_up_the_others(tmp_path: Path) -> None:
    # On SIGTERM it stays until a test that starts afterwards lets it go.
    companion = """import os
import signal

def released_after_term() -> None:
    def on_term(number: int, frame: object) -> None:
        with open(os.environ["PONG"], "w") as fifo:
            fifo.write("terminating")
        with open(os.environ["PING"]) as fifo:
            fifo.read()
        with open(os.environ["ORDER"], "w") as order:
            order.write("released")
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    os.write(os.open(os.environ["ALIVE"], os.O_WRONLY), b"up\\n")
    signal.pause()
"""
    source = f"""extern def released_after_term() -> unit

@test
def slow() -> unit = released_after_term()

@test
def hangs() -> unit =
  let _ = exec('{_HOLD}')

@test
def later() -> unit =
  let _ = exec("cat \\"$PONG\\"; echo go >\\"$PING\\"")
"""

    result = _run(
        tmp_path,
        {"suite.agl": source, "suite.py": companion},
        "suite.agl",
        jobs=2,
        overrun_after=2,
    )

    assert _statuses(result) == {"slow": "failed", "hangs": "failed", "later": "passed"}
    assert result["order"] == "released"
    assert result["emitted"] == ["slow", "hangs", "later"]
    assert result["verdicts"]["later"]["duration"] < _LIMIT


def test_an_overrun_test_holds_its_job_until_it_has_ended(tmp_path: Path) -> None:
    # On SIGTERM it gives the next test a moment to show up before it ends.
    companion = """import os
import select
import signal

def looks_for_another() -> None:
    ping = os.open(os.environ["PING"], os.O_RDONLY | os.O_NONBLOCK)

    def on_term(number: int, frame: object) -> None:
        met = select.select([ping], [], [], 0.5)[0]
        with open(os.environ["ORDER"], "w") as order:
            order.write("together" if met else "alone")
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    os.write(os.open(os.environ["ALIVE"], os.O_WRONLY), b"up\\n")
    signal.pause()

def shows_up() -> None:
    # Opened for both, it never blocks.
    os.write(os.open(os.environ["PING"], os.O_RDWR), b"here")
"""
    source = """extern def looks_for_another() -> unit
extern def shows_up() -> unit

@test
def overruns() -> unit = looks_for_another()

@test
def next() -> unit = shows_up()
"""

    result = _run(
        tmp_path,
        {"suite.agl": source, "suite.py": companion},
        "suite.agl",
        jobs=1,
        overrun_after=1,
    )

    assert _statuses(result) == {"overruns": "failed", "next": "passed"}
    assert result["order"] == "alone"


def test_a_test_that_ended_in_time_passes_however_late_it_is_reaped(tmp_path: Path) -> None:
    # The second is let go, and ends, while the runner is held up reporting the first.
    companion = """import os

def waits_to_be_released() -> None:
    with open(os.environ["PING"]) as fifo:
        fifo.read()
"""
    source = """extern def waits_to_be_released() -> unit

@test
def first() -> unit = ()

@test
def second() -> unit = waits_to_be_released()
"""

    result = _run(
        tmp_path,
        {"suite.agl": source, "suite.py": companion},
        "suite.agl",
        jobs=2,
        release="first",
        stall="first",
    )

    assert _statuses(result) == {"first": "passed", "second": "passed"}, result["report"]
    assert result["verdicts"]["second"]["duration"] >= _LIMIT


def test_fail_fast_stops_the_run_as_soon_as_a_test_overruns(tmp_path: Path) -> None:
    # On SIGTERM the overrun test stays until the running one is gone.
    companion = """import os
import select
import signal

def outlasts_the_other() -> None:
    other = os.open(os.environ["PONG"], os.O_RDONLY | os.O_NONBLOCK)

    def on_term(number: int, frame: object) -> None:
        select.select([other], [], [])
        with open(os.environ["ORDER"], "w") as order:
            order.write("gone")
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    os.write(os.open(os.environ["ALIVE"], os.O_WRONLY), b"up\\n")
    os.open(os.environ["PING"], os.O_WRONLY)
    signal.pause()

def waits_for_the_first() -> None:
    os.open(os.environ["PING"], os.O_RDONLY)

def runs_on() -> None:
    os.open(os.environ["PONG"], os.O_WRONLY)
    os.write(os.open(os.environ["ALIVE"], os.O_WRONLY), b"up\\n")
    signal.pause()
"""
    source = """extern def outlasts_the_other() -> unit
extern def waits_for_the_first() -> unit
extern def runs_on() -> unit

@test
def overruns() -> unit = outlasts_the_other()

@test
def quick() -> unit = waits_for_the_first()

@test
def running() -> unit = runs_on()

@test
def later() -> unit = ()
"""

    result = _run(
        tmp_path,
        {"suite.agl": source, "suite.py": companion},
        "suite.agl",
        jobs=2,
        fail_fast=True,
        grace=OUTLIVES_DEADLOCK,
        overrun_after=2,
        jumps=2,
    )

    assert _statuses(result) == {
        "overruns": "failed",
        "quick": "passed",
        "running": "not run",
        "later": "not run",
    }
    assert result["order"] == "gone"


def test_a_signal_during_the_removal_of_the_files_leaves_none(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="interrupt-removal")

    assert result["interrupted"] == ["SystemExit", 143]


def test_files_that_cannot_be_removed_do_not_lose_the_results(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="keep-work")

    assert _statuses(result) == {"t": "passed"}
    assert result["interrupted"] == []
