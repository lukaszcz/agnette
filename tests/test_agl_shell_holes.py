"""Static checks for values interpolated into ``exec`` command templates."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.modules.roots import RootSet
from agnette.agl.warning_policy import WarningPolicy
from agnette.stdlib_locator import shipped_stdlib_root


def test_partial_applications_do_not_inherit_exec_hole_guarantees() -> None:
    source = """\
import std/exec::{shell-quote}

@exempts("unquoted-exec-hole")
def vetted(value: text) -> text = value

program def main() -> unit =
  exec $ echo %{shell-quote(?)}
  exec $ echo %{vetted(?)}
"""
    runtime = PipelineDriver(
        resolve_agent_spec=None,
        get_sandbox_context=None,
        warning_policy=WarningPolicy({"unquoted-exec-hole": "deny"}),
    )

    result = runtime.run(source, check_only=True)

    assert not result.ok
    assert [(diagnostic.line, diagnostic.warning_name) for diagnostic in result.diagnostics] == [
        (7, "unquoted-exec-hole"),
        (8, "unquoted-exec-hole"),
    ]


def test_holes_in_try_and_finally_bodies_warn_once_each() -> None:
    source = """\
program def main(value: text) -> unit =
  exec(try "echo try %{value}" finally => exec "echo finally %{value}")
"""
    runtime = PipelineDriver(
        resolve_agent_spec=None,
        get_sandbox_context=None,
        warning_policy=WarningPolicy({"unquoted-exec-hole": "deny"}),
    )

    result = runtime.run(source, check_only=True)

    assert not result.ok
    assert [(diagnostic.line, diagnostic.warning_name) for diagnostic in result.diagnostics] == [
        (2, "unquoted-exec-hole"),
        (2, "unquoted-exec-hole"),
    ]


def _hole_warnings(source: str, root: Path | None = None) -> list[tuple[int, str | None]]:
    """The ``(line, warning)`` of each diagnostic of *source*, with hole warnings denied."""
    runtime = PipelineDriver(
        resolve_agent_spec=None,
        get_sandbox_context=None,
        warning_policy=WarningPolicy({"unquoted-exec-hole": "deny", "shell-quoted-hole": "deny"}),
    )
    roots = (
        None
        if root is None
        else RootSet(roots=frozenset({root}), stdlib_roots=frozenset({shipped_stdlib_root()}))
    )
    result = runtime.run(source, check_only=True, roots=roots)
    return [(diagnostic.line, diagnostic.warning_name) for diagnostic in result.diagnostics]


_WRAPPER = """\
def run(@shell-command command: text, @arg-named label: text = "") -> unit = exec command
"""


@pytest.mark.parametrize(
    "call",
    [
        'run("echo %{value}")',
        'run(command = "echo %{value}")',
        'run "echo %{value}"',
        "run $ echo %{value}",
        'run(label = "l", command = "echo %{value}")',
        'let later = run(command = "echo %{value}", label = ?)\n  ()',
    ],
)
def test_a_declared_shell_command_parameter_is_checked_like_exec(call: str) -> None:
    source = _WRAPPER + f'program def main(value: text = "v") -> unit =\n  {call}\n'

    assert [name for _, name in _hole_warnings(source)] == ["unquoted-exec-hole"]


def test_allow_on_the_declaration_silences_a_declared_command() -> None:
    source = _WRAPPER + '@allow("unquoted-exec-hole")\ndef g(v: text) -> unit = run "echo %{v}"\n'

    assert _hole_warnings(source) == []


def test_a_quoting_hole_inside_quotes_warns_for_a_declared_command() -> None:
    body = "program def main(value: text = 'v') -> unit =\n  run \"echo '%!{value}'\"\n"
    source = _WRAPPER + body

    assert _hole_warnings(source) == [(3, "shell-quoted-hole")]


@pytest.mark.parametrize(
    "body",
    [
        'run("echo %!{value} %{1 + 1}")',
        'run("true", label = "echo %{value}")',
        'let f = run\n  f("echo %{value}", "")',
        'let command = "echo %{value}"\n  run(command)',
    ],
)
def test_declared_command_exemptions_and_unchecked_routes(body: str) -> None:
    source = _WRAPPER + f'program def main(value: text = "v") -> unit =\n  {body}\n'

    assert _hole_warnings(source) == []


def test_shell_command_is_checked_on_methods_generics_externs_and_trait_members() -> None:
    source = """\
record Host
  name: text
def Host::run(self, @shell-command command: text) -> unit = exec command
def text::launch(@shell-command self) -> unit = exec self
def tagged[T](tag: T, @shell-command command: text) -> unit = exec command
trait Runner[A]
  def start(self, @shell-command command: text) -> unit
instance Runner[Host]
  def start(self, command: text) -> unit = exec command
program def main(value: text = "v", host: Host = Host("h")) -> unit =
  host.run("echo %{value}")
  Host::run(host, "echo %{value}")
  "echo %{value}".launch()
  text::launch("echo %{value}")
  tagged(1, "echo %{value}")
  tagged::[int](1, "echo %{value}")
  host.start("echo %{value}")
  Runner::start(host, "echo %{value}")
  let partial = host.run(?)
  let written: int -> unit = tagged(?, "echo %{value}")
  ()
"""

    assert _hole_warnings(source) == [
        (line, "unquoted-exec-hole") for line in (11, 12, 13, 14, 15, 16, 17, 18, 20)
    ]


def test_shell_command_is_checked_across_modules(tmp_path: Path) -> None:
    (tmp_path / "runner.agl").write_text(_WRAPPER, encoding="utf-8")
    source = """\
import runner::{run}
program def main(value: text = "v") -> unit =
  run "echo %{value}"
  runner::run(command = "echo %{value}")
"""

    assert _hole_warnings(source, tmp_path) == [
        (3, "unquoted-exec-hole"),
        (4, "unquoted-exec-hole"),
    ]


@pytest.mark.parametrize(
    "declaration",
    [
        "def f(@shell-command command: int) -> unit = ()",
        "def f(@shell-command command: Option[text]) -> unit = ()",
        "def f[T](@shell-command command: T) -> unit = ()",
    ],
)
def test_shell_command_requires_a_text_parameter(declaration: str) -> None:
    result = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).run(
        declaration + "\n", check_only=True
    )

    assert not result.ok
    assert [(d.line, d.column) for d in result.diagnostics] == [(1, 7 + ("[T]" in declaration) * 3)]


def test_a_number_shown_by_its_own_show_is_a_checked_hole_of_any_shell_command() -> None:
    source = """\
type Name = int
instance Show[Name]
  def show(self) = "a b"
def run(@shell-command command: text) -> unit = exec command
program def main() -> unit =
  let shown: Name = 3
  let plain = 4
  run("echo %{shown}")
  run("echo %{plain}")
  let later = shell("echo %{shown}", cwd = ?)
  ()
"""

    assert _hole_warnings(source) == [(8, "unquoted-exec-hole"), (10, "unquoted-exec-hole")]


def test_a_constant_shown_by_its_own_show_does_not_quote_the_command() -> None:
    source = """\
import std/exec::{shell-quote}
type Mark = text
instance Show[Mark]
  def show(self) = "-"
let quote = "'"
let mark: Mark = "'"
program def main(value: text) -> unit =
  exec "echo %{quote}%{shell-quote(value)}%{quote}"
  exec "echo %{mark}%{shell-quote(value)}%{mark}"
"""

    assert _hole_warnings(source) == [
        (8, "shell-quoted-hole"),
        (9, "unquoted-exec-hole"),
        (9, "unquoted-exec-hole"),
    ]


def test_shell_command_accepts_an_alias_of_text() -> None:
    source = "def f(@shell-command command: path) -> unit = ()\n"

    assert _hole_warnings(source) == []


@pytest.mark.parametrize(
    "call",
    [
        'shell("echo %{value}")',
        "shell $ echo %{value}",
    ],
)
def test_shell_commands_are_checked(call: str) -> None:
    source = f'program def main(value: text = "v") -> unit =\n  let r = {call}\n  ()\n'

    assert _hole_warnings(source) == [(2, "unquoted-exec-hole")]
