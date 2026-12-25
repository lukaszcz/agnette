"""Shell completion of values through a program's own ``Complete`` instances.

The completion forks, so each runs in a fresh single-threaded process.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
from typer._completion_classes import ZshComplete
from typer.main import get_command

from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests.agl.isolated_runner import run_callable

# No test but that of the limit comes near it, however loaded the machine.
_AMPLE_LIMIT = 60.0
# The limit of that test, counted from when the completion's processes run.
_SHORT_LIMIT = 0.5

_PROGRAM = """\
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = [prefix ++ "-new", "main", "release"]

program def main(
  @opt-short("b") @arg-named branch: Branch = Branch("x"),
  @arg-named maybe: Option[Branch] = None,
  @arg-named filled: Optional[Branch] = Default,
) -> unit = ()
"""

_POSITIONAL_PROGRAM = """\
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = ["main", "release"]

program def main(@arg-pos first: Branch, @arg-pos second: Option[Branch] = None) -> unit = ()
"""


def _one_slot(body: str, *, prelude: str = "") -> str:
    """A program whose ``--branch`` is completed by a ``completions`` with *body*."""
    return f"""\
{prelude}
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) =
{body}

program def main(@arg-named branch: Branch = Branch("x")) -> unit = ()
"""


def _complete_in_process(
    workdir: Path,
    *,
    queries: list[tuple[list[str], str]],
    limit: float,
    environment: dict[str, str],
    handshake: str | None,
    terminated_in_cleanup: bool,
    terminal: bool,
) -> dict[str, Any]:
    """Answer each of *queries* as the shell would; return the candidates and all output,
    and the status of a termination that ended the queries.

    A package in ``workdir/tools`` is installed first. With *handshake*, the limit counts from
    when that file has been written; with *terminated_in_cleanup*, SIGTERM arrives while the
    completion's processes are being killed; with *terminal*, the process has one, and what
    was written to it is returned too.
    """
    from agnette.agm.cli import app
    from tests._package_helpers import install_directory

    _prepare(workdir, limit, environment)
    if (workdir / "tools").is_dir():
        home = Path(os.environ["HOME"])
        install_directory(workdir / "tools", home=home, env=dict(os.environ))
    if handshake is not None:
        _count_the_limit_from(workdir / handshake, limit)
    if terminated_in_cleanup:
        _terminate_in_cleanup()
    screen = _take_a_terminal() if terminal else None
    with _Captured(workdir) as captured:
        shell = ZshComplete(get_command(app), {}, "agm", "_AGM_COMPLETE")
        status: object = None
        values: list[list[str]] = []
        try:
            for args, incomplete in queries:
                items = shell.get_completions(args, incomplete)
                values.append([cast(str, item.value) for item in items])
        except SystemExit as ended:
            status = ended.code
    return {
        "status": status,
        "values": values,
        "output": captured.output,
        "survivors": captured.survivors,
        "terminal": "" if screen is None else _written(screen),
    }


def _prepare(workdir: Path, limit: float, environment: Mapping[str, str]) -> None:
    import agnette.agl.completion

    agnette.agl.completion.TIME_LIMIT = limit
    os.environ.update(environment)
    os.chdir(workdir)


class _Captured:
    """Collect all output of the block and, on leaving, the recorded processes still alive."""

    def __init__(self, workdir: Path) -> None:
        self._workdir = workdir
        self._log = workdir / "output.log"
        self.output = ""
        self.survivors: list[int] = []

    def __enter__(self) -> _Captured:
        self._saved = os.dup(1), os.dup(2)
        with self._log.open("wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.survivors = [pid for pid in _recorded_pids(self._workdir) if _alive(pid)]
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(self._saved[0], 1)
        os.dup2(self._saved[1], 2)
        for pid in _recorded_pids(self._workdir):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.output = self._log.read_text(errors="replace")


def _count_the_limit_from(marker: Path, limit: float) -> None:
    """Wait for *marker* before the wait that the limit bounds, so machine speed cannot matter."""
    from agnette.agl.runtime.processes import ProcessHost

    settle = ProcessHost.settle_any

    def settle_once_written(host: ProcessHost, ids: Any, deadline: float | None) -> Any:
        given_up = time.monotonic() + _AMPLE_LIMIT
        while time.monotonic() < given_up:
            if marker.exists() and marker.read_text().endswith("\n"):
                break
            time.sleep(0.01)
        return settle(host, ids, time.monotonic() + limit)

    setattr(ProcessHost, "settle_any", settle_once_written)


def _terminate_in_cleanup() -> None:
    from agnette.core import process

    listing = process._own_children

    def terminated_once() -> list[int]:
        process._own_children = listing
        os.kill(os.getpid(), signal.SIGTERM)
        return listing()

    process._own_children = terminated_once


def _take_a_terminal() -> int:
    """Make a new terminal this session's controlling one; return its other end."""
    # Only a session leader without a terminal can take one.
    if os.getsid(0) != os.getpid():
        os.setsid()
    screen, line = os.openpty()
    os.close(os.open(os.ttyname(line), os.O_RDWR))
    os.close(os.open("/dev/tty", os.O_RDWR))
    os.set_blocking(screen, False)
    return screen


def _written(screen: int) -> str:
    try:
        return os.read(screen, 4096).decode(errors="replace")
    except BlockingIOError:
        return ""


def _recorded_pids(workdir: Path) -> list[int]:
    return [int(path.read_text()) for path in workdir.glob("*.pid")]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _answers(
    tmp_path: Path,
    queries: Sequence[tuple[list[str], str]],
    *,
    files: Mapping[str, str],
    limit: float = _AMPLE_LIMIT,
    environment: Mapping[str, str] | None = None,
    handshake: str | None = None,
    terminated_in_cleanup: bool = False,
    terminal: bool = False,
) -> list[list[str]]:
    """Complete each of *queries* beside *files*; Tab must print and leave nothing."""
    result = run_callable(
        _complete_in_process,
        tmp_path,
        {
            "queries": list(queries),
            "limit": limit,
            "environment": _lay_out(tmp_path, files, environment or {}),
            "handshake": handshake,
            "terminated_in_cleanup": terminated_in_cleanup,
            "terminal": terminal,
        },
    )
    assert result.value["output"] == ""
    assert result.value["terminal"] == ""
    assert result.value["survivors"] == []
    assert result.value["status"] == (128 + signal.SIGTERM if terminated_in_cleanup else None)
    return cast("list[list[str]]", result.value["values"])


def _lay_out(
    tmp_path: Path, files: Mapping[str, str], environment: Mapping[str, str]
) -> dict[str, str]:
    """Write *files* and make a home; return *environment* using it."""
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {"HOME": str(home), **environment}


def _branch(tmp_path: Path, source: str, incomplete: str = "", **options: Any) -> list[str]:
    """Complete ``--branch`` of the program *source*."""
    files = {"prog.agl": source, **options.pop("files", {})}
    return _answers(
        tmp_path, [(["exec", "prog.agl", "--branch"], incomplete)], files=files, **options
    )[0]


def test_every_option_spelling_and_optional_wrapper(tmp_path: Path) -> None:
    slot = ["exec", "prog.agl"]
    answers = _answers(
        tmp_path,
        [
            ([*slot, "--branch"], ""),
            ([*slot, "--branch"], "rel"),
            ([*slot, "-b"], "m"),
            (slot, "--branch=ma"),
            ([*slot, "--maybe"], ""),
            ([*slot, "--filled"], ""),
        ],
        files={"prog.agl": _PROGRAM},
    )

    assert answers == [
        ["-new", "main", "release"],
        ["rel-new", "release"],
        ["m-new", "main"],
        ["ma-new", "main"],
        ["-new", "main", "release"],
        ["-new", "main", "release", "default"],
    ]


def test_positional_slots(tmp_path: Path) -> None:
    answers = _answers(
        tmp_path,
        [(["exec", "prog.agl"], ""), (["exec", "prog.agl", "main"], "r")],
        files={"prog.agl": _POSITIONAL_PROGRAM},
    )

    assert answers == [["main", "release"], ["release"]]


def test_an_instance_of_an_alias_and_a_contextual_instance(tmp_path: Path) -> None:
    source = """\
type Ref = text

instance Complete[Ref]
  def completions(prefix) = ["main"]

record Box[T]
  item: T

instance[T]{Complete[T]} Complete[Box[T]]
  def completions(prefix) = completions::[T](prefix).map(fn(name) => "box-" ++ name)

program def main(
  @arg-named ref: Ref = "x",
  @arg-named box: Option[Box[Ref]] = None,
) -> unit = ()
"""
    answers = _answers(
        tmp_path,
        [(["exec", "prog.agl", "--ref"], ""), (["exec", "prog.agl", "--box"], "")],
        files={"prog.agl": source},
    )

    assert answers == [["main"], ["box-main"]]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("name: text", "source", id="data"),
        pytest.param("run: (text) -> text", "fn(text) => source", id="no-data-form"),
    ],
)
def test_a_type_read_and_completed_by_its_own_instances(
    tmp_path: Path, field: str, value: str
) -> None:
    source = f"""\
record Branch
  {field}

instance Parse[Branch]
  def parse(source, origin) = Branch({value})

instance Complete[Branch]
  def completions(prefix) = ["main"]

program def main(@arg-named branch: Option[Branch] = None) -> unit = ()
"""

    assert _branch(tmp_path, source) == ["main"]


def test_module_and_function_parameters(tmp_path: Path) -> None:
    source = """\
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = ["main"]

@param @opt-name("base")
var base-branch: Branch = Branch("x")

def pick(@param @opt-name("picked") picked: Branch = Branch("y")) -> Branch = picked

program def main() -> unit =
  let _ = base-branch
  let _ = pick()
"""
    answers = _answers(
        tmp_path,
        [(["exec", "prog.agl", "--base"], ""), (["exec", "prog.agl", "--picked"], "")],
        files={"prog.agl": source},
    )

    assert answers == [["main"], ["main"]]


def test_an_instance_of_an_imported_module(tmp_path: Path) -> None:
    library = """\
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = ["main"]
"""
    source = """\
import branches

program def main(@arg-named branch: branches::Branch = branches::Branch("x")) -> unit = ()
"""

    assert _branch(tmp_path, source, files={"branches.agl": library}) == ["main"]


def test_declared_defaults_are_read_and_the_shell_runs(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let listed: text = exec("cat branches.txt")
    [base, listed.trim()]""",
        prelude='@param\nvar base: text = "trunk"\n',
    )

    found = _branch(tmp_path, source, files={"branches.txt": "from-the-working-directory\n"})

    assert found == ["trunk", "from-the-working-directory"]


def test_a_parameter_only_the_completion_reads_belongs_to_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agm.cli import app

    source = _one_slot("    [base]", prelude='@param\nvar base: text = "trunk"\n')
    (tmp_path / "prog.agl").write_text(source, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    shell = ZshComplete(get_command(app), {}, "agm", "_AGM_COMPLETE")

    offered = shell.get_completions(["exec", "prog.agl"], "--ba")

    assert [item.value for item in offered] == ["--base"]


def test_the_environment_is_the_users_without_the_completion_variables(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let seen: text = exec(
      "printf '%s,' \\"$MINE\\" \\"$_AGM_COMPLETE\\" \\"$COMP_WORDS\\" \\"$_TYPER_COMPLETE_ARGS\\""
    )
    [seen]"""
    )

    found = _branch(
        tmp_path,
        source,
        environment={
            "MINE": "kept",
            "_AGM_COMPLETE": "complete_zsh",
            "COMP_WORDS": "agm exec",
            "_TYPER_COMPLETE_ARGS": "agm exec",
        },
    )

    assert found == ["kept,,,,"]


def test_candidates_a_shell_cannot_take_are_dropped(tmp_path: Path) -> None:
    source = _one_slot(
        r"""    ["two words", "a:b", "it's \"quoted\"", "line\nbreak", "car\rriage",
     "tab\there", "", "é", "two words"]"""
    )

    found = _branch(tmp_path, source)

    assert found == ["two words", "a:b", 'it\'s "quoted"', "", "é"]


def test_thousands_of_candidates(tmp_path: Path) -> None:
    source = _one_slot(
        '    std/array::range(1, 5000).map(fn(index) => "item-%{index}-" ++ "x".repeat(40))',
        prelude="import std/array\n",
    )

    found = _branch(tmp_path, source, "item-")

    assert len(found) == 5000


@pytest.mark.parametrize(
    ("body", "prelude"),
    [
        pytest.param('    [ask("which?")]', "", id="agent"),
        pytest.param(
            '    [std/http::get("http://127.0.0.1:9/").body]', "import std/http", id="http"
        ),
        pytest.param('    raise Abort("no")', "", id="exception"),
        pytest.param("    [completions::[Branch](prefix)[0]]", "", id="unbounded-recursion"),
    ],
)
def test_a_completion_that_fails_offers_nothing(tmp_path: Path, body: str, prelude: str) -> None:
    assert _branch(tmp_path, _one_slot(body, prelude=prelude)) == []


def test_a_program_that_cannot_be_lowered_offers_nothing(tmp_path: Path) -> None:
    source = _one_slot('    ["main"]', prelude='let prompt = resource("missing.md")\n')

    assert _branch(tmp_path, source) == []


def test_an_environment_that_is_not_utf8_offers_nothing(tmp_path: Path) -> None:
    source = _one_slot('    ["main"]')

    assert _branch(tmp_path, source, environment={"RAW": "bad\udcff"}) == []


def test_output_is_discarded(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    print("printed")
    let _ : unit = exec("echo out; echo err >&2")
    ["main"]"""
    )

    assert _branch(tmp_path, source) == ["main"]


_NOISY_COMPANION = """\
import os
import signal
import sys

from agl import array

print("imported")
print("imported", file=sys.stderr)
os.system("echo from-a-shell; echo from-a-shell >&2")


def names(prefix: str) -> array:
    print("called", flush=True)
    os.write(2, b"called")
    if prefix == "interrupt":
        os.kill(os.getppid(), signal.SIGINT)
        signal.pause()
    if prefix == "odd":
        odd = ["\\udcff", "\\x00", "\\x1b[1m", "\\x7f", "\\x85"]
        return array([f"odd{character}" for character in odd] + ["odd\\xa0kept"])
    if prefix == "terminal":
        try:
            with open("/dev/tty", "w") as terminal:
                terminal.write("from-the-companion")
            with open("/dev/tty") as terminal:
                terminal.readline()
        except OSError:
            pass
        return array(["terminal"])
    if prefix == "exit":
        os._exit(3)
    return array(["main"])
"""

_EXTERN_PROGRAM = _one_slot(
    "    names(prefix)", prelude="extern def names(prefix: text) -> array[text]\n"
)


@pytest.mark.parametrize(
    ("incomplete", "expected"),
    [("", ["main"]), ("exit", []), ("odd", ["odd\xa0kept"])],
)
def test_a_companion_runs_apart(tmp_path: Path, incomplete: str, expected: list[str]) -> None:
    files = {"prog.py": _NOISY_COMPANION}

    assert _branch(tmp_path, _EXTERN_PROGRAM, incomplete, files=files) == expected


def test_a_companion_has_no_terminal(tmp_path: Path) -> None:
    files = {"prog.py": _NOISY_COMPANION}

    found = _branch(tmp_path, _EXTERN_PROGRAM, "terminal", files=files, terminal=True)

    assert found == ["terminal"]


def test_a_companion_that_cannot_be_imported(tmp_path: Path) -> None:
    files = {"prog.py": "raise RuntimeError('broken')\n"}

    assert _branch(tmp_path, _EXTERN_PROGRAM, files=files) == []


def test_nothing_outlives_the_time_limit(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let _ : unit = exec("sleep 60 >/dev/null 2>&1 & echo $! > background.pid")
    let _ : unit = exec("setsid sleep 60 >/dev/null 2>&1 & echo $! > session.pid")
    let _ : unit = exec("trap '' TERM; echo $$ > shell.pid; sleep 60")
    ["never"]"""
    )

    assert _branch(tmp_path, source, limit=_SHORT_LIMIT, handshake="shell.pid") == []
    assert len(list(tmp_path.glob("*.pid"))) == 3


def test_a_signal_during_the_cleanup_leaves_nothing(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let _ : unit = exec("setsid sleep 60 >/dev/null 2>&1 & echo $! > session.pid")
    ["main"]"""
    )

    answers = _answers(
        tmp_path,
        [(["exec", "prog.agl", "--branch"], "")],
        files={"prog.agl": source},
        terminated_in_cleanup=True,
    )

    assert answers == []
    assert len(list(tmp_path.glob("*.pid"))) == 1


def test_nothing_outlives_a_completion_that_succeeds(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let _ : unit = exec("sleep 60 >/dev/null 2>&1 & echo $! > background.pid")
    let _ : unit = exec("setsid sleep 60 >/dev/null 2>&1 & echo $! > session.pid")
    ["main"]"""
    )

    assert _branch(tmp_path, source) == ["main"]
    assert len(list(tmp_path.glob("*.pid"))) == 2


def test_a_registered_command(tmp_path: Path) -> None:
    files = {
        "tools/package.toml": (
            '[package]\nname = "tools"\nversion = "1.0.0"\n'
            '[commands]\npick = { program = "tools/pick::main" }\n'
        ),
        f"tools/{MODULE_TREE_DIRNAME}/pick.agl": _PROGRAM_OF_A_COMMAND,
    }

    answers = _answers(tmp_path, [(["pick", "--branch"], ""), (["pick"], "")], files=files)

    assert answers == [["main", "release"], ["main", "release"]]


_PROGRAM_OF_A_COMMAND = """\
record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = ["main", "release"]

program def main(
  @arg-pos first: Branch,
  @arg-named branch: Branch = Branch("x"),
) -> unit = ()
"""


_AGM_WITH_AN_AMPLE_LIMIT = f"""\
import sys
import agnette.agl.completion
from agnette.agm.main import main
agnette.agl.completion.TIME_LIMIT = {_AMPLE_LIMIT}
sys.argv[0] = "agm"
main()
"""


def test_the_shell_receives_only_the_candidates(tmp_path: Path) -> None:
    files = {"prog.agl": _PROGRAM}

    ended = _complete_through_agm(tmp_path, "agm exec prog.agl --branch ma", files)

    assert ended.stdout.split() == ["ma-new", "main"]
    assert ended.stderr == ""


def _complete_through_agm(
    tmp_path: Path, command_line: str, files: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run ``agm`` as bash does to complete the last word of *command_line*."""
    words = command_line.split()
    environment = {
        **os.environ,
        **_lay_out(tmp_path, files, {}),
        "_AGM_COMPLETE": "complete_bash",
        "COMP_WORDS": "\n".join(words),
        "COMP_CWORD": str(len(words) - 1),
    }
    return subprocess.run(
        [sys.executable, "-c", _AGM_WITH_AN_AMPLE_LIMIT],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_an_interrupt_ends_the_completion_quietly(tmp_path: Path) -> None:
    files = {"prog.py": _NOISY_COMPANION, "prog.agl": _EXTERN_PROGRAM}

    ended = _complete_through_agm(tmp_path, "agm exec prog.agl --branch interrupt", files)

    assert (ended.returncode, ended.stdout, ended.stderr) == (130, "", "")


def test_derived_candidates_neither_lower_nor_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agm.cli import app

    source = "program def main(@arg-named force: Option[bool] = None) -> unit = ()\n"
    (tmp_path / "prog.agl").write_text(source, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "agnette.agl.completion", None)
    shell = ZshComplete(get_command(app), {}, "agm", "_AGM_COMPLETE")

    offered = shell.get_completions(["exec", "prog.agl", "--force"], "")

    assert [item.value for item in offered] == ["true", "false"]
