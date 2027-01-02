"""Shell completion of values through a program's own ``Complete`` instances.

The completion forks, so each runs in a fresh single-threaded process.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from typer._completion_classes import ZshComplete

from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._cli_command import agm_command
from tests._completion_helpers import (
    AGM_WITH_AN_AMPLE_LIMIT,
    complete_branch,
    lay_out,
    shell_answers,
)
from tests._http_helpers import loopback_server
from tests._timeouts import OUTLIVES_DEADLOCK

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


def test_every_option_spelling_and_optional_wrapper(tmp_path: Path) -> None:
    slot = ["exec", "prog.agl"]
    answers = shell_answers(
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
    answers = shell_answers(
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
    answers = shell_answers(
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

    assert complete_branch(tmp_path, source) == ["main"]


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
    answers = shell_answers(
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

    assert complete_branch(tmp_path, source, files={"branches.agl": library}) == ["main"]


def test_declared_defaults_are_read_and_the_shell_runs(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    let listed: text = exec("cat branches.txt")
    [base, listed.trim()]""",
        prelude='@param\nvar base: text = "trunk"\n',
    )

    found = complete_branch(
        tmp_path, source, files={"branches.txt": "from-the-working-directory\n"}
    )

    assert found == ["trunk", "from-the-working-directory"]


def test_a_parameter_only_the_completion_reads_belongs_to_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    source = _one_slot("    [base]", prelude='@param\nvar base: text = "trunk"\n')
    (tmp_path / "prog.agl").write_text(source, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    shell = ZshComplete(agm_command(), {}, "agm", "_AGM_COMPLETE")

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

    found = complete_branch(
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

    found = complete_branch(tmp_path, source)

    assert found == ["two words", "a:b", 'it\'s "quoted"', "", "é"]


def test_thousands_of_candidates(tmp_path: Path) -> None:
    source = _one_slot(
        '    std/array::range(1, 5000).map(fn(index) => "item-%{index}-" ++ "x".repeat(40))',
        prelude="import std/array\n",
    )

    found = complete_branch(tmp_path, source, "item-")

    assert len(found) == 5000


def test_a_completion_that_fails_offers_nothing(tmp_path: Path) -> None:
    programs = {
        "agent": _one_slot('    [ask("which?")]'),
        "exception": _one_slot('    raise Abort(message = "no")'),
        "unbounded-recursion": _one_slot("    [completions::[Branch](prefix)[0]]"),
        "not-lowered": _one_slot('    ["main"]', prelude='let prompt = resource("missing.md")\n'),
        "working": _one_slot('    ["main"]'),
    }

    answers = shell_answers(
        tmp_path,
        [(["exec", f"{name}.agl", "--branch"], "") for name in programs],
        files={f"{name}.agl": source for name, source in programs.items()},
    )

    assert dict(zip(programs, answers, strict=True)) == {
        **dict.fromkeys(programs, []),
        "working": ["main"],
    }


def test_a_completion_sends_no_http_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[str] = []

    class Recorder(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"main")

    # A real ``agm``: a request would leave it, where the suite's guard refuses one.
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with loopback_server(Recorder) as server:
        source = _one_slot(f'    [std/http::get("{server}/").body]', prelude="import std/http")

        ended = _complete_through_agm(
            tmp_path, "agm exec prog.agl --branch ma", {"prog.agl": source}
        )

    assert (ended.stdout.split(), ended.stderr, requests) == ([], "", [])


def test_an_environment_that_is_not_utf8_offers_nothing(tmp_path: Path) -> None:
    source = _one_slot('    ["main"]')

    assert complete_branch(tmp_path, source, environment={"RAW": "bad\udcff"}) == []


def test_output_is_discarded(tmp_path: Path) -> None:
    source = _one_slot(
        """\
    print("printed")
    let _ : unit = exec("echo out; echo err >&2")
    ["main"]"""
    )

    assert complete_branch(tmp_path, source) == ["main"]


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


def test_a_companion_runs_apart(tmp_path: Path) -> None:
    expected = {"": ["main"], "exit": [], "odd": ["odd\xa0kept"]}

    answers = shell_answers(
        tmp_path,
        [(["exec", "prog.agl", "--branch"], word) for word in expected],
        files={"prog.agl": _EXTERN_PROGRAM, "prog.py": _NOISY_COMPANION},
    )

    assert dict(zip(expected, answers, strict=True)) == expected


def test_a_companion_has_no_terminal(tmp_path: Path) -> None:
    files = {"prog.py": _NOISY_COMPANION}

    found = complete_branch(tmp_path, _EXTERN_PROGRAM, "terminal", files=files, terminal=True)

    assert found == ["terminal"]


def test_a_companion_that_cannot_be_imported(tmp_path: Path) -> None:
    files = {"prog.py": "raise RuntimeError('broken')\n"}

    assert complete_branch(tmp_path, _EXTERN_PROGRAM, files=files) == []


def test_nothing_outlives_the_time_limit(tmp_path: Path) -> None:
    source = _one_slot(
        f"""\
    let _ : unit = exec("sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $! > background.pid")
    let _ : unit = exec("setsid sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $! > session.pid")
    let _ : unit = exec("trap '' TERM; echo $$ > shell.pid; sleep {OUTLIVES_DEADLOCK}")
    ["never"]"""
    )

    assert complete_branch(tmp_path, source, handshake="shell.pid") == []
    assert len(list(tmp_path.glob("*.pid"))) == 3


def test_a_signal_during_the_cleanup_leaves_nothing(tmp_path: Path) -> None:
    source = _one_slot(
        f"""\
    let _ : unit = exec("setsid sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $! > session.pid")
    ["main"]"""
    )

    answers = shell_answers(
        tmp_path,
        [(["exec", "prog.agl", "--branch"], "")],
        files={"prog.agl": source},
        terminated_in_cleanup=True,
    )

    assert answers == []
    assert len(list(tmp_path.glob("*.pid"))) == 1


def test_nothing_outlives_a_completion_that_succeeds(tmp_path: Path) -> None:
    source = _one_slot(
        f"""\
    let _ : unit = exec("sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $! > background.pid")
    let _ : unit = exec("setsid sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $! > session.pid")
    ["main"]"""
    )

    assert complete_branch(tmp_path, source) == ["main"]
    assert len(list(tmp_path.glob("*.pid"))) == 2


def test_a_registered_command(tmp_path: Path) -> None:
    files = {
        "tools/package.toml": (
            '[package]\nname = "tools"\nversion = "1.0.0"\n'
            '[commands]\npick = { program = "tools/pick::main" }\n'
        ),
        f"tools/{MODULE_TREE_DIRNAME}/pick.agl": _PROGRAM_OF_A_COMMAND,
    }

    answers = shell_answers(tmp_path, [(["pick", "--branch"], ""), (["pick"], "")], files=files)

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
        **lay_out(tmp_path, files, {}),
        "_AGM_COMPLETE": "complete_bash",
        "COMP_WORDS": "\n".join(words),
        "COMP_CWORD": str(len(words) - 1),
    }
    return subprocess.run(
        [sys.executable, "-c", AGM_WITH_AN_AMPLE_LIMIT],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.usefixtures("default_sigint")
def test_an_interrupt_ends_the_completion_quietly(tmp_path: Path) -> None:
    files = {"prog.py": _NOISY_COMPANION, "prog.agl": _EXTERN_PROGRAM}

    ended = _complete_through_agm(tmp_path, "agm exec prog.agl --branch interrupt", files)

    assert (ended.returncode, ended.stdout, ended.stderr) == (130, "", "")


def test_derived_candidates_neither_lower_nor_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    source = "program def main(@arg-named force: Option[bool] = None) -> unit = ()\n"
    (tmp_path / "prog.agl").write_text(source, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "agnette.agl.completion", None)
    shell = ZshComplete(agm_command(), {}, "agm", "_AGM_COMPLETE")

    offered = shell.get_completions(["exec", "prog.agl", "--force"], "")

    assert [item.value for item in offered] == ["true", "false"]
