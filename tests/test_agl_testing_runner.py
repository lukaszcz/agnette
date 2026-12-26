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

import pytest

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


def test_a_label_loads_only_the_companions_its_show_reaches(tmp_path: Path) -> None:
    run_callable(_label_loads_only_reached_companions, tmp_path)


def _label_loads_only_reached_companions(tmp_path: Path) -> None:
    (tmp_path / "broken.agl").write_text("extern def unused() -> text\n")
    (tmp_path / "broken.py").write_text('raise ImportError("broken")\n')
    (tmp_path / "names.agl").write_text(
        'extern def prefix() -> text\ndef name(n: int) -> text = "%{prefix()}%{n}"\n'
    )
    (tmp_path / "names.py").write_text('def prefix():\n    return "item "\n')
    source = """import broken
import names

record Item
  value: int

instance Show[Item]
  def show(self) = {shown}

def other() -> text = broken::unused()

@test
@cases([Item(1)])
def table(item: Item) -> unit = ()
"""
    (tmp_path / "suite.agl").write_text(source.format(shown="names::name(self.value)"))
    (tmp_path / "failing.agl").write_text(source.format(shown="other()"))
    [suite, failing] = (
        compile_tests(resolve_targets([name], cwd=tmp_path, package_root=None), _load)
        for name in ("suite.agl", "failing.agl")
    )

    assert not suite.failures
    assert [test.test.case_labels for test in suite.selection.tests] == [("item 1",)]
    assert failing.failures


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


_OUTCOMES = """import std/os
import std/ps
import std/test::*

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; sleep 600')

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
    kind, text = failures["raises"]
    assert kind == "Reported"
    assert "AssertionError" in text and "wrong" in text and "suite.agl:13:" in text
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

    result = _run(tmp_path, {"suite.agl": source}, jobs=1, overrun_after=2)

    assert _statuses(result) == {"hangs": "failed", "passes": "passed"}
    hangs = result["verdicts"]["hangs"]
    assert hangs["failure"] == ["TimedOut", _LIMIT]
    assert hangs["duration"] >= _LIMIT
    assert "started" in hangs["output"]
    # Both started, and both are gone.
    assert result["alive"] == "up\nup\n"


def test_a_passing_test_leaves_nothing_in_its_process_group(tmp_path: Path) -> None:
    # The companion's process stays in the test's process group and keeps running.
    command = 'exec 3>"$ALIVE"; echo up >&3; echo ready; exec >/dev/null; sleep 600'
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

    kind, text = result["verdicts"]["t"]["failure"]
    assert kind == "Reported"
    assert "broken companion" in text
    assert "broken companion" in result["report"]


def test_a_python_error_of_a_companion_is_reported_as_an_exception(tmp_path: Path) -> None:
    files = {
        "suite.agl": "extern def probe() -> unit\n\n@test\ndef t() -> unit = probe()\n",
        "suite.py": "def probe() -> None:\n    raise MemoryError('exhausted')\n",
    }

    result = _run(tmp_path, files, "suite.agl")

    kind, text = result["verdicts"]["t"]["failure"]
    assert kind == "Reported"
    assert "ExternError" in text and "MemoryError: exhausted" in text


def test_an_internal_error_fails_the_test_with_its_traceback(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="internal-error")

    verdict = result["verdicts"]["t"]
    kind, message = verdict["failure"]
    assert kind == "Failed"
    assert "broken inside" in message
    assert "Traceback" in verdict["output"]


@pytest.mark.parametrize(
    ("companion", "body", "present"),
    [
        (
            "from agl import AglException, nominals\n\ndef fail() -> None:\n"
            "    raise AglException(nominals.std.errors.RangeError(message='odd \\udcff'))\n",
            "  fail()\n",
            ["RangeError", "odd", "suite.agl:6:"],
        ),
        (
            "def fail() -> None:\n    pass\n",
            "  var v: json = []\n  var i = 0\n  while i < 20000 do\n    v := [v]\n"
            '    i := i + 1\n  raise Deep(message = "deep", value = v)\n',
            ["Deep", "deep", "suite.agl:"],
        ),
    ],
    ids=["lone-surrogate", "deeply-nested-field"],
)
def test_an_awkward_exception_keeps_its_type_and_location(
    tmp_path: Path, companion: str, body: str, present: list[str]
) -> None:
    source = (
        "extern def fail() -> unit\nexception Deep extends Exception\n  value: json\n"
        f"@test\ndef t() -> unit =\n{body}"
    )

    result = _run(tmp_path, {"suite.agl": source, "suite.py": companion}, "suite.agl")

    kind, text = result["verdicts"]["t"]["failure"]
    assert kind == "Reported", text
    assert all(part in text for part in present), text
    assert all(part in result["report"] for part in present)


def test_signal_showing_exception_field_preserves_failure(tmp_path: Path) -> None:
    files = {
        "suite.agl": """extern def interrupt() -> text
record Item
  value: int
instance Show[Item]
  def show(self) = interrupt()
exception Broken extends Exception
  item: Item
@test
def t() -> unit = raise Broken(message = "original", item = Item(1))
""",
        "suite.py": "import os\nimport signal\ndef interrupt() -> str:\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n    return 'unreachable'\n",
    }
    result = _run(tmp_path, files, "suite.agl")
    kind, text = result["verdicts"]["t"]["failure"]
    assert kind == "Reported"
    assert "Broken" in text and "original" in text


def test_an_unterminated_line_survives_a_kill(tmp_path: Path) -> None:
    files = {
        "suite.agl": "extern def die() -> unit\n\n@test\ndef t() -> unit = die()\n",
        "suite.py": "import os\nimport signal\nimport sys\n\ndef die() -> None:\n"
        "    sys.stdout.write('partial-out ')\n    sys.stderr.write('partial-err')\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n",
    }

    result = _run(tmp_path, files, "suite.agl")

    assert result["verdicts"]["t"]["output"] == "partial-out partial-err"


def test_the_output_of_a_passing_test_is_kept_only_to_be_shown(tmp_path: Path) -> None:
    files = {"suite.agl": '@test\ndef t() -> unit =\n  print "quiet"\n'}

    result = _run(tmp_path, files)

    assert result["verdicts"]["t"]["output"] == ""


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
  print shell("echo from-exec").stdout
  ps::wait(ps::fork(shout))
"""

    result = _run(tmp_path, {"suite.agl": source}, show_output=True)

    output = result["verdicts"]["writes"]["output"]
    expected = ["from AgL", "from-a-subprocess", "to-stderr", "bad:\ufffd", "from-exec"]
    positions = [output.index(part) for part in [*expected, "from a fork"]]
    assert positions == sorted(positions)


def test_the_environment_names_the_working_directory_of_the_test(tmp_path: Path) -> None:
    source = """import std/env
import std/os
import std/test::*

@test
def agrees() -> unit =
  assert-eq(env::getenv("PWD"), os::cwd())
  assert-eq(env::getenv?("OLDPWD"), None)
  assert-eq(exec::[text]("pwd -L; pwd -P").lines(), [os::cwd(), os::cwd()])
"""

    result = _run(tmp_path, {"suite.agl": source}, sabotage="old-pwd")

    assert _statuses(result) == {"agrees": "passed"}, result["report"]


def test_a_forked_process_nobody_awaits_is_warned_of_by_its_place(tmp_path: Path) -> None:
    source = """import std/ps

def fail() -> unit = raise Abort(message = "child")

@test
def forgets() -> unit =
  let _ = ps::fork(fail)
"""

    result = _run(tmp_path, {"suite.agl": source}, show_output=True)

    assert "suite.agl:7:" in result["verdicts"]["forgets"]["output"]


def test_each_test_starts_from_fresh_state(tmp_path: Path) -> None:
    body = """  count := count + 1
  assert-eq(count, 1)
  assert-eq(shell("ls -A . \\"$TMPDIR\\" | grep -v : | grep . || true").stdout, "")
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

    result = _run(tmp_path, {"suite.agl": source}, jobs=1, show_output=True)

    assert _statuses(result) == {"first": "passed", "second": "passed"}, result["report"]
    first, second = (result["verdicts"][n]["output"].split() for n in ("first", "second"))
    assert [Path(path).name for path in first] == ["work", "tmp"]
    assert [Path(path).name for path in second] == ["work", "tmp"]
    assert not set(first) & set(second)


def test_a_refused_effect_fails_the_test_even_when_caught(tmp_path: Path) -> None:
    source = """import std/ps
import std/test

def swallow() -> unit =
  try
    let _ = ask("hi")
  catch BlockedEffectError =>
    ()

# A fake lasts only as long as the test installing it.
@test
def faked() -> unit =
  let _ = std/test::fake-agent(fn(_) => "faked")
  let _ = ask("hi")

@test
def raised() -> unit =
  let _ = ask("hi")

@test
def caught() -> unit = swallow()

@test
def in-a-fork() -> unit = ps::wait(ps::fork(swallow))
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert _statuses(result) == {
        "faked": "passed",
        "raised": "failed",
        "caught": "failed",
        "in-a-fork": "failed",
    }
    verdicts = result["verdicts"]
    assert "BlockedEffectError" in verdicts["raised"]["failure"][1]
    assert verdicts["caught"]["failure"] is None
    assert verdicts["caught"]["blocked"] == [["agent", 6]]
    assert verdicts["in-a-fork"]["blocked"] == [["agent", 6]]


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
  print shell("cat \\"$ORDER\\"").stdout
"""
    source = "\n".join([case.format(name=name) for name in ("c", "a", "b")] + [check])

    result = _run(tmp_path, {"suite.agl": source}, jobs=1, show_output=True)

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


def test_a_detached_process_that_outlives_its_test_does_not_delay_it(tmp_path: Path) -> None:
    source = """import std/ps

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; read line <"$HOLD"')

@test
def detaches() -> unit =
  ps::detach(ps::fork(hold))
  let _ = exec("cat \\"$PONG\\"")
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert _statuses(result) == {"detaches": "passed"}, result["report"]
    assert result["alive"] == "up\n"


def test_a_test_killed_while_its_fork_lives_is_reported_by_the_signal(tmp_path: Path) -> None:
    source = """import std/ps

def hold() -> unit =
  let _ = exec('exec 3>"$ALIVE"; echo up >&3; echo >"$PONG"; read line <"$HOLD"')

@test
def killed() -> unit =
  let _ = ps::fork(hold)
  let _ = exec("cat \\"$PONG\\"; kill -KILL $PPID")
"""

    result = _run(tmp_path, {"suite.agl": source})

    assert result["verdicts"]["killed"]["failure"] == ["Ended", None, 9]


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


def test_the_tests_do_not_need_the_directory_they_were_invoked_from(tmp_path: Path) -> None:
    source = """import std/test::*

@test
def removes-it() -> unit =
  let _ = exec("rmdir \\"$INVOKED\\"")

@test
def passes() -> unit = ()

@test
def fails() -> unit =
  assert(false, "wrong")
"""

    result = _run(tmp_path, {"suite.agl": source}, jobs=1, invoked_from="invoked")

    assert _statuses(result) == {"removes-it": "passed", "passes": "passed", "fails": "failed"}
    kind, text = result["verdicts"]["fails"]["failure"]
    assert kind == "Reported"
    assert "wrong" in text


def test_a_signal_during_the_removal_of_the_files_leaves_none(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="interrupt-removal")

    assert result["interrupted"] == ["SystemExit", 143]


def test_files_that_cannot_be_removed_do_not_lose_the_results(tmp_path: Path) -> None:
    source = "@test\ndef t() -> unit = ()\n"

    result = _run(tmp_path, {"suite.agl": source}, sabotage="keep-work")

    assert _statuses(result) == {"t": "passed"}
    assert result["interrupted"] == []


@pytest.mark.parametrize("module", ["entry", "imported"])
def test_a_blocked_effect_is_placed_as_exceptions_are(tmp_path: Path, module: str) -> None:
    body = 'def reach() -> unit =\n  let _ = ask("hi")\n'
    test = "@test\ndef t() -> unit =\n  reach()\n"
    files = (
        {"suite.agl": f"{body}\n{test}"}
        if module == "entry"
        else {"suite.agl": f"import helper::{{reach}}\n{test}", "helper.agl": body}
    )

    report = _run(tmp_path, files, "suite.agl")["report"]

    raised, blocked = (line for line in report.splitlines() if "is blocked" in line)
    [place] = re.findall(r"\S+\.agl:2:\d+", raised)
    assert place in blocked
