"""A program uses a library kept in the compiler cache as one compiled from its source."""

from __future__ import annotations

import io
import os
import re
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from agnette.agl import artifact_storage
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import TextValue
from agnette.agm.commands import exec as exec_command
from tests._agl_helpers import eval_ok
from tests._compiler_cache_helpers import become_new_process, cache_files, file_versions
from tests._exec_helpers import exec_args_no_trace
from tests.agl.isolated_runner import run_callable

_LIBRARIES = {
    "generics.agl": """\
record Box[T]
  value: T

record Duo[A, B]
  first: A
  second: B

type Seq[A] = array[A]
type Count = int

def make-box[T](value: T) -> Box[T] = Box(value)
def decode-box[T]{Decodable[T]}(source: text) -> Box[T] = Box(parse::[T](source))
def Box::doubled[T](self) = [self.value, self.value]
def first-of[A](values: Seq[A]) -> A = values[0]
def wrap-count(value: int) -> Count = value
def same[T]{Eq[T]}(a: T, b: T) -> bool = a == b
def show-box[T](box: Box[T]) -> text = show(box.value)
def print-count(value: int) -> unit = print::[int](value)
""",
    "choices.agl": """\
enum Signal
  | Idle
  | Number(value: int)

def Signal::describe(self) -> text =
  case self of
    | Idle => "idle"
    | Number(value) => "number %{value}"

record SignalBox
  signal: Signal = Idle

def default-box() -> SignalBox = SignalBox()

def label(box: SignalBox) -> text =
  case box of
    | SignalBox(Idle) => "idle box"
    | SignalBox(Number(value)) => "box of %{value}"

enum Side
  | Same
  | Left

enum Other
  | Same
  | Right

def same-side() -> Side = Side::Same
def side(value: Side) -> text = case value of | Same => "same side" | Left => "left"
def other(value: Other) -> text = case value of | Same => "same other" | Right => "right"

scope Region
  record Marker
    value: int
  def scoped-value(marker: Marker) -> int = marker.value
end Region

exception Problem extends Exception
  code: int

exception Detailed extends Problem
  detail: text

def is-detailed(e: Problem) -> bool = e is Detailed
def detail-of(e: Problem) -> Option[Detailed] = e as? Detailed
def code-raised-by(f: () -> int) -> int = try f() catch Problem as p => p.code

@opaque
record Token
  serial: int

def Token::number(self) -> int = self.serial
""",
    "externs.agl": """\
extern def twice(value: int) -> int

extern def convert[T](value: int) -> T

def quadruple(value: int) -> int = twice(twice(value))
def quadruple-fn() -> int -> int = quadruple(?)
def convert-to-text(value: int) -> text = convert(value)
""",
    "externs.py": """\
def twice(value):
    return value * 2


def convert(value):
    return str(value)
""",
    "commands.agl": """\
@exempts("unquoted-exec-hole")
def vetted(value: text) -> text = value

def plain(value: text) -> text = value

@shell-quoted
def quoted(value: text) -> text = "'%{value}'"
""",
    "candidates.agl": """\
def factorial(n: int) = if n <= 1 => 1 else => n * factorial(n - 1)
""",
    "consumer.agl": """\
import candidates::*

def after-factorial(n: int) = factorial(n) + 1
""",
    "unrelated.agl": """\
def factorial(n: text) -> text = n ++ "!"
def shout(n: text) = factorial(n)
""",
    "settings.agl": """\
let default-count = 7
var attempts = 0
let greeting = "starter"

@param let threshold: int = 5

record Limits
  max: int = threshold

let row = [1]

record Grid
  rows: array[array[int]] = [row, row]

def next-count() -> int = default-count + 1
def count-as-decimal() -> decimal = default-count as decimal

def bump-attempts() -> int =
  attempts := attempts + 1
  attempts
""",
    "kit.agl": """\
trait Namer[A]
  def name(x: A) -> text

trait Tagger[A] extends Namer[A]
  def tag(x: A) -> text = name(x) ++ "!"
  def pick[B]{Namer[B]}(x: A, y: B) -> text

instance Namer[int]
  def name(x) = "i%{x}"

instance named-text: Namer[text]
  def name(x) = x

instance[B]{Namer[B]} Namer[array[B]]
  def name(x) = "[" ++ name(x[0]) ++ "]"

instance Tagger[int]
  def pick[B]{Namer[B]}(x, y) = name(x) ++ name(y)

trait Greeter[A]
  def greet(self) -> text

instance Greeter[int]
  def greet(self) = "hello %{self}"

def greeting() -> text = 5.greet()
def label[A]{Namer[A]}(x: A) -> text = name(x)
def labels() -> text = label([1]) ++ label::{named-text}("q") ++ tag(5) ++ pick(5, "z")
def made() -> Namer[int] = Namer(name = fn(x) => "made")
""",
    "showing.agl": """\
record Celsius
  degrees: int

instance Show[Celsius]
  def show(self) = "C"

trait Named[T]
  def name(self) -> text = show(self)
  def pick[U](x: U) -> text = show(x)

instance Named[Celsius]

def shown() -> text = Celsius(1).name() ++ Named::pick::[Celsius, Celsius](Celsius(1))
""",
    "ping.agl": """\
import pong

def start(n: int) -> int = if n <= 0 => 0 else => 1 + pong::next(n)
""",
    "pong.agl": """\
import ping

def next(n: int) -> int = ping::start(n - 1)
""",
}

_EVERY_LIBRARY = "".join(
    f"import {name.removesuffix('.agl')}\n" for name in _LIBRARIES if name.endswith(".agl")
)
_BROKEN = _EVERY_LIBRARY + "program def main() -> unit = 1\n"
_FILLER = _EVERY_LIBRARY + "program def main() -> unit = ()\n"


def _main(imports: str, *statements: str, declarations: str = "") -> str:
    """A program importing the names of each module of *imports* and running *statements*."""
    header = "".join(f"import {name}::*\n" for name in imports.split())
    body = "".join(f"  {statement}\n" for statement in statements)
    return f"{header}{declarations}program def main() -> unit =\n{body}"


# Programs that run, with what they print.
_RUNNING = {
    "generic-declarations": (
        _main(
            "generics",
            "print(make-box(3).doubled())",
            'print(decode-box::[array[int]]("[1, 2]").value[1])',
            "print(first-of([4, 5]) + wrap-count(1))",
            'print(Duo(1, "b").second)',
            "print(same(1, 1))",
            "print(show-box(make-box([1])))",
            "print-count(6)",
        ),
        "[3, 3]\n2\n5\nb\ntrue\n[1]\n6\n",
    ),
    "enum-and-methods": (
        _main(
            "choices",
            "print(Number(2).describe())",
            "print(default-box().signal.describe())",
            "print(label(SignalBox(Number(4))))",
            "print(Region::scoped-value(Region::Marker(5)))",
            "print(side(same-side()) ++ other(Other::Same))",
        ),
        "number 2\nidle\nbox of 4\n5\nsame sidesame other\n",
    ),
    "exception-extended-by-the-program": (
        _main(
            "choices",
            'let e = Worse(message = "m", code = 1, detail = "d", hint = "h")',
            "print(is-detailed(e))",
            'print(case detail-of(e) of | Some(value) => value.detail | None => "none")',
            "print(code-raised-by(fn() => raise e))",
            declarations="exception Worse extends Detailed\n  hint: text\n",
        ),
        "true\nd\n1\n",
    ),
    "externs": (
        _main(
            "externs",
            "print(quadruple(3))",
            "print(quadruple-fn()(2))",
            "print(convert-to-text(8))",
        ),
        "12\n8\n8\n",
    ),
    "inferred-results": (
        _main("candidates consumer", "print(factorial(4) + after-factorial(3))"),
        "31\n",
    ),
    "same-name-in-an-unrelated-library": (
        _main("consumer unrelated", 'print(shout("a"))', "print(after-factorial(3))"),
        "a!\n7\n",
    ),
    "module-bindings": (
        _main(
            "settings",
            "print(next-count())",
            "print(count-as-decimal() / 2)",
            "attempts := attempts + 5",
            "print(bump-attempts())",
            'print(greeting ++ " %{threshold}")',
        ),
        "8\n3.5\n6\nstarter 5\n",
    ),
    "configured-parameter": (
        # A field's default keeps the declared value.
        _main("settings", "print(threshold)", "print(Limits().max)").replace(
            "program def", "@config(threshold = 9)\nprogram def"
        ),
        "9\n5\n",
    ),
    "field-default-naming-a-constant-twice": (
        _main(
            "settings",
            "let grid = Grid()",
            "grid.rows[0].push(2)",
            'print("%{grid.rows} %{Grid().rows} %{row}")',
        ),
        "[[1, 2], [1, 2]] [[1], [1]] [1]\n",
    ),
    "traits": (
        _main(
            "kit",
            "print(labels())",
            "print(label([Flag(true)]) ++ tag(3))",
            "print(made().name(1))",
            "print(greeting())",
            declarations=(
                'record Flag\n  on: bool\n\ninstance Namer[Flag]\n  def name(x) = "flag"\n\n'
            ),
        ),
        "[i1]qi5!i5z\n[flag]i3!\nmade\nhello 5\n",
    ),
    "instances-of-a-library-used-by-it": (_main("showing", "print(shown())"), "CC\n"),
    "libraries-importing-each-other": (_main("ping", "print(start(3))"), "3\n"),
    "exempt-command-argument": (
        _main(
            "commands",
            'let word = "a b"',
            'let out: text = exec("printf %{vetted(word)}")',
            "print(out)",
        ),
        "a\n",
    ),
}

# Programs refused or warned about, with the line of each report.
_REPORTED = {
    "opaque-construction": (_main("choices", "print(Token(1).number())"), [3]),
    "missing-case": (_main("choices", "print(case default-box().signal of | Idle => 0)"), [3]),
    "wrong-argument": (_main("candidates", 'print(factorial("x"))'), [3]),
    "wrong-inferred-result": (_main("consumer", "let t: text = after-factorial(3)", "()"), [3]),
    "unmet-constraint": (
        _main("generics", "print(same(f, f))", declarations="def f() -> int = 1\n"),
        [4],
    ),
    "wrong-field-type": (_main("generics", "let b: Box[text] = make-box(3)", "()"), [3]),
    "method-named-as-a-field": (
        _main("generics", "()", declarations="def Box::value(self) = 1\n"),
        [2],
    ),
    "wrong-parameter-value": (
        _main("settings", "()").replace("program def", '@config(threshold = "x")\nprogram def'),
        [2],
    ),
    "no-parameter": (
        _main("settings", "()").replace("program def", "@config(default-count = 1)\nprogram def"),
        [2],
    ),
    "missing-supertrait-instance": (
        _main(
            "kit",
            "()",
            declarations=(
                "record Flag\n  on: bool\n\n"
                "instance Tagger[Flag]\n  def pick[B]{Namer[B]}(x, y) = name(y)\n\n"
            ),
        ),
        [5],
    ),
    "missing-instance": (_main("kit", "print(label(true))"), [3]),
    "unquoted-and-doubly-quoted-command-arguments": (
        _main(
            "commands",
            'let word = "a"',
            'let unquoted: text = exec("printf %{plain(word)}")',
            "let doubly: text = exec(\"printf '%{quoted(word)}'\")",
            "print(unquoted ++ doubly)",
        ),
        [4, 5],
    ),
}


def _exec_each(workdir: Path, cache: str, programs: list[str]) -> list[list[object]]:
    """Run *programs* one after another in this process: exit code, output and reports of each."""
    become_new_process(workdir)
    os.environ["XDG_CACHE_HOME"] = str(workdir / cache)
    results: list[list[object]] = []
    for program in programs:
        code: object = 0
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            try:
                exec_command.run(exec_args_no_trace(workdir / program))
            except SystemExit as end:
                code = end.code
        results.append([code, out.getvalue(), err.getvalue()])
    artifact_storage.finish_prune()
    return results


def _run(workdir: Path, cache: str, *programs: str) -> list[list[object]]:
    arguments = {"cache": cache, "programs": list(programs)}
    results = run_callable(_exec_each, workdir, arguments).value
    assert isinstance(results, list)
    return results


def _exec_from_files(workdir: Path, cache: str, programs: list[str]) -> list[list[object]]:
    """Run *programs* as `_exec_each` does, in a process that kept nothing in memory before."""
    clear_parsed_module_cache()
    clear_retained_artifacts()
    return _exec_each(workdir, cache, programs)


def _run_from_files(workdir: Path, cache: str, programs: list[str]) -> list[list[object]]:
    """Run *programs* one after another over the files of *cache* alone."""
    arguments = {"cache": cache, "programs": programs}
    results = run_callable(_exec_from_files, workdir, arguments).value
    assert isinstance(results, list)
    return results


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    for name, source in _LIBRARIES.items():
        (tmp_path / name).write_text(source)
    (tmp_path / "filler.agl").write_text(_FILLER)
    (tmp_path / "broken.agl").write_text(_BROKEN)
    return tmp_path


def _write_programs(workdir: Path, sources: Mapping[str, str]) -> list[str]:
    programs = [f"main-{name}.agl" for name in sources]
    for program, source in zip(programs, sources.values(), strict=True):
        (workdir / program).write_text(source)
    return programs


def _run_over_library_files(workdir: Path, programs: list[str]) -> list[list[object]]:
    """Run *programs*, each reading the libraries from the files an earlier command left."""
    assert _run(workdir, "cache", "filler.agl") == [[0, "", ""]]
    # A file without a suffix belongs to the cache's clean-up.
    libraries = {path: found for path, found in file_versions(workdir).items() if path.suffix}
    found = _run_from_files(workdir, "cache", programs)
    assert libraries
    # The libraries were read from their files: one compiled again replaces them.
    assert libraries.items() <= file_versions(workdir).items()
    return found


def _write_running(workdir: Path) -> tuple[list[str], list[list[object]]]:
    """Write the programs that run; return them, each with its outcome."""
    programs = _write_programs(workdir, {name: source for name, (source, _) in _RUNNING.items()})
    return programs, [[0, output, ""] for _, output in _RUNNING.values()]


def test_programs_run_over_library_files_with_or_without_generated_code(workdir: Path) -> None:
    programs, expected = _write_running(workdir)
    assert _run_over_library_files(workdir, programs) == expected
    for path in cache_files(workdir):
        if path.suffix == ".ir":
            path.unlink()
    assert _run_from_files(workdir, "cache", programs) == expected


def test_programs_run_over_libraries_left_in_memory(workdir: Path) -> None:
    """A program that ran leaves them, and so does one refused for its own mistake."""
    programs, expected = _write_running(workdir)
    [_, *memory] = _run(workdir, "memory", "filler.agl", *programs)
    assert memory == expected
    [refused, *retried] = _run(workdir, "retried", "broken.agl", *programs)
    assert refused[0] == 1
    assert retried == expected


def test_mistakes_are_reported_alike_over_cached_libraries(workdir: Path) -> None:
    programs = _write_programs(workdir, {name: source for name, (source, _) in _REPORTED.items()})
    found = _run_over_library_files(workdir, programs)
    report = re.compile(r"^\S*\.agl:(\d+):\S+ (?:error|warning): ", re.MULTILINE)
    assert {
        name: [int(line) for line in report.findall(str(result[2]))]
        for name, result in zip(_REPORTED, found, strict=True)
    } == {name: lines for name, (_, lines) in _REPORTED.items()}
    [_, *memory] = _run(workdir, "memory", "filler.agl", *programs)
    assert memory == found


@pytest.mark.parametrize("keep", [False, True], ids=["one-lost", "one-kept"])
def test_a_cache_that_lost_some_kinds_of_files_serves_the_rest(workdir: Path, keep: bool) -> None:
    source, expected = _RUNNING["enum-and-methods"]
    (workdir / "main.agl").write_text(source)
    assert _run(workdir, "cache", "main.agl") == [[0, expected, ""]]
    kinds = {path.suffix for path in cache_files(workdir)}
    assert len(kinds) > 1

    for kind in sorted(kinds):
        for path in cache_files(workdir):
            if (path.suffix == kind) is not keep:
                path.unlink()
        assert _run(workdir, "cache", "main.agl") == [[0, expected, ""]], kind


def test_a_library_never_sees_the_names_of_a_cached_one_it_does_not_import(workdir: Path) -> None:
    (workdir / "earlier.agl").write_text(_main("consumer", "print(after-factorial(3))"))
    source, expected = _RUNNING["same-name-in-an-unrelated-library"]
    (workdir / "main.agl").write_text(source)
    earlier = [0, "7\n", ""]

    assert _run(workdir, "cache", "earlier.agl") == [earlier]
    assert _run(workdir, "cache", "main.agl") == [[0, expected, ""]]
    assert _run(workdir, "memory", "earlier.agl", "main.agl") == [earlier, [0, expected, ""]]


def _extend_a_cached_trait(workdir: Path) -> str:
    """Import ``kit`` into a session that has only the files of the cache, and extend it."""
    clear_parsed_module_cache()
    clear_retained_artifacts()
    become_new_process(workdir)
    session = ReplSession(cwd=workdir)
    assert session.open() == ()
    for entry in (
        "import kit::*",
        "let saved-labels = labels",
        "record Flag\n  on: bool",
        'instance Namer[Flag]\n  def name(x) = "b"',
    ):
        eval_ok(session, entry)
    value = eval_ok(session, "saved-labels() ++ label(Flag(on = true))").value
    session.close()
    artifact_storage.finish_prune()
    assert isinstance(value, TextValue)
    return value.value


def test_a_session_can_extend_an_imported_trait_from_the_cache(workdir: Path) -> None:
    (workdir / "main.agl").write_text(_main("kit", "print(labels())"))
    assert _run(workdir, "cache", "main.agl") == [[0, "[i1]qi5!i5z\n", ""]]

    assert run_callable(_extend_a_cached_trait, workdir).value == "[i1]qi5!i5zb"
