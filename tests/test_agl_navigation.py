"""Go-to-definition over scope and type-check results."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from agnette.agl.modules.roots import RootSet
from agnette.agl.navigation import Location, definitions, source_offset
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.scope.program import ResolvedProgram
from agnette.agl.typecheck.program import CheckedProgram

_STDLIB = Path(__file__).resolve().parents[1] / "packages/stdlib"

_LIB = """\
record Point
  x: int
  y: int

def Point::norm(self) -> int = self.x + self.y

enum Shape
  | Circle(r: int)
  | Square(side: int)

def area(s: Shape) -> int =
  case s of
    | Circle(r) => r * r
    | Square(side) => side * side

scope geo
  def one() -> int = 1
end geo

exception Oops extends Exception

def keep[T](value: T) -> T = value

trait Show[A]
  def show(x: A) -> text

def show-with[T]{shower: Show[T]}(x: T) -> text = show::{shower}(x)

def fallback(o: Option[int]) -> int =
  case o of
    | None => 0
    | Some(value) => value
"""

_MAIN = """\
import lib::*

def twice(n: int) -> int =
  let m = n + n
  m

program def main() -> unit =
  let p = Point(x = 1, y = 2)
  print(twice(p.x) + p.norm() + area(Shape::Circle(r = 3)) + geo::one())
  for i in [1, 2] do
    print(i)
  done
  try
    print(1)
  catch Oops as err =>
    print(err)
"""

_MORE = """\
import lib
import lib::{area as surface}
import lib::{Shape::Square as Quad}
import lib as l
use lib::geo as g
import std/json

type Num = int
type Figure = lib::Shape

infixl +++ at prio + + 1
def +++(a: int, b: int) -> int = a + b

enum Wrapped
  | Inner(v: int)
  | lib::Point

def zone::two() -> int = 2
var zone::total: int = 0

program def main() -> unit =
  var count: Num = 0
  count := count + "abc".size() + zone::two()
  zone::total := 1
  let s = lib::Shape::Square(side = 2)
  let f: Figure = Figure::Circle(r = 1)
  let k: lib::Shape::Circle = lib::Shape::Circle(r = 1)
  print(l::area(s) + surface(f) + g::one() + lib::geo::one() + (1 +++ 2))
  let w: Wrapped = Inner(v = 1)
  print(w is Inner)
  try
    print(json::parse("1"))
  catch AgentParseError as e =>
    print(e.message)
  case w of
    | Wrapped::Inner(v) => print(v)
    | lib::Point(x, y) => print(x)
"""

_KIT = """\
trait Display[A]
  def display(self) -> text
  def tag(self) -> text = "t"

trait Named[A] extends Display[A]

def Display::describe(self) -> text = display(self)

instance Display[int]
  def display(self) = "%{self}"

instance Named[int]

instance show-text: Display[text]
  def display(self) = self

instance def show-bool: Display[bool] = Display(display = fn(x: bool) => "b")

def present[T]{Display[T]}(x: T) -> text = display(x)

trait not[A]
trait Child[A] extends not[A]
def keep[A]{not[A]}(x: A) -> A = x
"""

_USE = """\
import kit::*

program def main() -> unit =
  let n = 1
  print(n.display() ++ n.describe() ++ Display::tag(n))
  print(display::{show-text}("a") ++ display::{show-bool}(true))
  print(present(n))
"""

_BUILTINS = """\
import std/time::{minute}

record R
  x: int

instance Show[R]
  def show(self) = "r"

instance Parse[R]
  def parse(source, origin) = R(x = 1)

instance Complete[R]
  def completions(prefix) = []

def all[T]{Show[T], Parse[T], Complete[T]}(v: T) -> text =
  let bare = show(v)
  let dotted = v.show()
  let read = parse::[T]("1")
  let offered = completions::[T]("p")
  bare

program def main() -> unit =
  let d: duration = minute
  print(d.show() ++ R(x = 2).show() ++ try-parse::[R]("1").show())
  print(parse::[duration]("1s"))
"""

_FILES = {
    "builtins.agl": _BUILTINS,
    "kit.agl": _KIT,
    "use.agl": _USE,
    "lib.agl": _LIB,
    "main.agl": _MAIN,
    "more.agl": _MORE,
    "reexport.agl": "export lib::{area as measure}\n",
}


def _cursor(text: str, needle: str, delta: int) -> int:
    assert text.count(needle) == 1, needle
    return text.index(needle) + delta


_Checked = tuple[ResolvedProgram, CheckedProgram | None]
_CHECKED: dict[tuple[Path, str], _Checked] = {}
"""Checked programs per (file-set directory, entry); navigation only reads them."""


@pytest.fixture(scope="module")
def nav_dir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """One directory per module run; each file set gets its own subdirectory."""
    yield tmp_path_factory.mktemp("navigation")
    _CHECKED.clear()


def _root(base: Path, files: dict[str, str]) -> Path:
    digest = hashlib.sha256(repr(sorted(files.items())).encode()).hexdigest()[:16]
    return (base / digest).resolve()


def _checked(root: Path, entry: str, files: dict[str, str]) -> _Checked:
    key = (root, entry)
    if key not in _CHECKED:
        if not root.exists():
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
        parsed = PipelineDriver.parse_entry(files[entry], entry_path=root / entry)
        roots = RootSet(roots=frozenset({root}), stdlib_roots=frozenset({_STDLIB}))
        prepared = PipelineDriver.prepare_parsed_entry(parsed, roots=roots)
        assert prepared.resolved is not None, prepared.diagnostics
        _CHECKED[key] = (prepared.resolved, PipelineDriver.typecheck_resolved(prepared.resolved))
    return _CHECKED[key]


def _find(
    base: Path, entry: str, needle: str, delta: int = 0, files: dict[str, str] = _FILES
) -> list[Location]:
    resolved, checked = _checked(_root(base, files), entry, files)
    source = files[entry]
    return definitions(resolved, checked, source, _cursor(source, needle, delta))


def _location(path: Path, text: str, offset: int) -> Location:
    line = text.count("\n", 0, offset) + 1
    line_start = text.rfind("\n", 0, offset) + 1
    line_text = text[line_start:].split("\n", 1)[0]
    return Location(path, line, offset - line_start + 1, line_text)


def _at(
    base: Path,
    name: str,
    needle: str,
    delta: int = 0,
    files: dict[str, str] = _FILES,
) -> Location:
    text = files[name]
    return _location(_root(base, files) / name, text, _cursor(text, needle, delta))


@pytest.mark.parametrize(
    ("entry", "needle", "delta", "target", "target_needle", "target_delta"),
    [
        # Locals, parameters, and loop and catch binders.
        ("main.agl", "n + n", 0, "main.agl", "n: int", 0),
        ("main.agl", "m\n\nprogram", 0, "main.agl", "m = n", 0),
        ("main.agl", "print(i)", 6, "main.agl", "for i", 4),
        ("main.agl", "print(err)", 6, "main.agl", "as err", 3),
        ("main.agl", "as err", 3, "main.agl", "as err", 3),
        # Declarations name themselves; the end of a name still selects it.
        ("main.agl", "def twice", 4, "main.agl", "def twice", 4),
        ("main.agl", "twice(p.x)", 5, "main.agl", "def twice", 4),
        ("lib.agl", "exception Oops", 10, "lib.agl", "exception Oops", 10),
        # Imported functions, constructors, types, and scopes.
        ("main.agl", "area(Shape", 0, "lib.agl", "def area", 4),
        ("main.agl", "Point(x = 1", 0, "lib.agl", "record Point", 7),
        ("main.agl", "Shape::Circle(r = 3)", 0, "lib.agl", "enum Shape", 5),
        ("main.agl", "Shape::Circle(r = 3)", 7, "lib.agl", "Circle(r: int)", 0),
        ("main.agl", "geo::one", 0, "lib.agl", "scope geo", 6),
        ("main.agl", "geo::one", 5, "lib.agl", "def one", 4),
        ("main.agl", "catch Oops", 6, "lib.agl", "exception Oops", 10),
        # Type-directed members: fields and methods.
        ("main.agl", "p.x)", 0, "main.agl", "let p", 4),
        ("main.agl", "p.x)", 2, "lib.agl", "x: int", 0),
        ("main.agl", "p.norm", 2, "lib.agl", "Point::norm", 7),
        ("lib.agl", "self.x", 5, "lib.agl", "x: int", 0),
        # Trait, member, derived-method and named-instance declarations name themselves.
        ("kit.agl", "trait Display", 6, "kit.agl", "trait Display", 6),
        ("kit.agl", "Named[A] extends", 0, "kit.agl", "Named[A] extends", 0),
        ("kit.agl", "display(self) -> text", 0, "kit.agl", "display(self) -> text", 0),
        ("kit.agl", "describe", 0, "kit.agl", "describe", 0),
        ("kit.agl", "instance show-text", 9, "kit.agl", "instance show-text", 9),
        ("kit.agl", "instance def show-bool", 13, "kit.agl", "instance def show-bool", 13),
        # Traits, members and named instances from their uses.
        ("kit.agl", "extends Display", 8, "kit.agl", "trait Display", 6),
        ("kit.agl", "instance Display[int]", 9, "kit.agl", "trait Display", 6),
        ("kit.agl", "instance Named[int]", 9, "kit.agl", "trait Named", 6),
        ("kit.agl", "{Display[T]}", 1, "kit.agl", "trait Display", 6),
        ("kit.agl", "extends not[A]", 8, "kit.agl", "trait not[A]", 6),
        ("kit.agl", "{not[A]}", 1, "kit.agl", "trait not[A]", 6),
        ("kit.agl", "= display(x)\n", 2, "kit.agl", "display(self) -> text", 0),
        ("use.agl", "Display::tag", 0, "kit.agl", "trait Display", 6),
        ("use.agl", "Display::tag", 9, "kit.agl", "tag(self)", 0),
        ("use.agl", "n.display()", 2, "kit.agl", "display(self) -> text", 0),
        ("use.agl", "n.describe", 2, "kit.agl", "describe", 0),
        ("use.agl", "{show-text}", 1, "kit.agl", "instance show-text", 9),
        ("use.agl", "{show-bool}", 1, "kit.agl", "instance def show-bool", 13),
        ("use.agl", "present(n)", 0, "kit.agl", "present[T]", 0),
        # An instance member goes to the trait member it implements.
        ("kit.agl", 'display(self) = "%{self}"', 0, "kit.agl", "display(self) -> text", 0),
        ("kit.agl", "display(self) = self", 0, "kit.agl", "display(self) -> text", 0),
        # A named constraint entry.
        ("lib.agl", "::{shower}", 3, "lib.agl", "shower: Show", 0),
        # Patterns, annotations, and scope closers.
        ("lib.agl", "Circle(r) =>", 0, "lib.agl", "Circle(r: int)", 0),
        ("lib.agl", "r * r", 0, "lib.agl", "Circle(r) =>", 7),
        ("lib.agl", "s: Shape", 3, "lib.agl", "enum Shape", 5),
        ("lib.agl", "end geo", 4, "lib.agl", "scope geo", 6),
        ("lib.agl", "scope geo", 6, "lib.agl", "scope geo", 6),
        ("more.agl", "Inner(v) =>", 6, "more.agl", "Inner(v) =>", 6),
        ("more.agl", "print(x)", 6, "more.agl", "Point(x, y)", 6),
        ("more.agl", "is Inner", 3, "more.agl", "| Inner(v: int)", 2),
        ("more.agl", "Wrapped::Inner(v)", 9, "more.agl", "| Inner(v: int)", 2),
        # Imports, exports, aliases, and module paths.
        ("main.agl", "import lib", 7, "lib.agl", "record Point", 0),
        ("more.agl", "import lib\n", 7, "lib.agl", "record Point", 0),
        ("more.agl", "import lib as l", 14, "lib.agl", "record Point", 0),
        ("more.agl", "l::area", 0, "lib.agl", "record Point", 0),
        ("more.agl", "area as", 0, "lib.agl", "def area", 4),
        ("more.agl", "Shape::Square as", 0, "lib.agl", "enum Shape", 5),
        ("more.agl", "Shape::Square as", 7, "lib.agl", "Square(side: int)", 0),
        ("more.agl", "surface}", 0, "lib.agl", "def area", 4),
        ("more.agl", "surface(f", 0, "lib.agl", "def area", 4),
        ("reexport.agl", "area as", 0, "lib.agl", "def area", 4),
        ("reexport.agl", "measure", 0, "lib.agl", "def area", 4),
        ("reexport.agl", "lib::", 0, "lib.agl", "record Point", 0),
        # Qualified paths, type aliases, operators, and assignment.
        ("more.agl", "lib::Shape::Square", 5, "lib.agl", "enum Shape", 5),
        ("more.agl", "lib::Shape::Square", 12, "lib.agl", "Square(side: int)", 0),
        ("more.agl", "lib::geo::one", 5, "lib.agl", "scope geo", 6),
        ("more.agl", "g::one", 0, "lib.agl", "scope geo", 6),
        ("more.agl", "g::one", 3, "lib.agl", "def one", 4),
        ("more.agl", "| lib::Point\n", 2, "lib.agl", "record Point", 0),
        ("more.agl", "| lib::Point\n", 7, "lib.agl", "record Point", 7),
        ("more.agl", "Num = 0", 0, "more.agl", "type Num", 5),
        ("more.agl", "Figure::Circle", 0, "more.agl", "type Figure", 5),
        ("more.agl", "Figure::Circle", 8, "lib.agl", "Circle(r: int)", 0),
        ("more.agl", "Circle = lib", 0, "lib.agl", "Circle(r: int)", 0),
        ("more.agl", "+++ at", 0, "more.agl", "def +++", 4),
        ("more.agl", "(1 +++", 3, "more.agl", "def +++", 4),
        ("more.agl", "count :=", 0, "more.agl", "var count", 4),
        ("more.agl", "zone::total :=", 6, "more.agl", "var zone::total", 10),
        ("more.agl", "zone::total :=", 0, "more.agl", "def zone::two", 4),
        # A type variable and a variant field named in a constructor call.
        ("lib.agl", "-> T", 3, "lib.agl", "keep[T]", 5),
        ("more.agl", "Inner(v = 1)", 6, "more.agl", "| Inner(v: int)", 8),
    ],
)
def test_definitions_resolve_names(
    nav_dir: Path,
    entry: str,
    needle: str,
    delta: int,
    target: str,
    target_needle: str,
    target_delta: int,
) -> None:
    found = _find(nav_dir, entry, needle, delta)
    assert found == [_at(nav_dir, target, target_needle, target_delta)]


@pytest.mark.parametrize(
    ("entry", "needle", "delta", "declaration"),
    [
        ("main.agl", "print(i)", 0, "print"),
        ("more.agl", "size()", 0, "size"),
        ("more.agl", "json::parse", 6, "parse"),
        ("more.agl", "json::parse", 0, "import"),
        ("more.agl", "e.message", 2, "message"),
        ("lib.agl", "extends Exception", 8, "exception Exception"),
    ],
)
def test_definitions_reach_the_standard_library(
    nav_dir: Path, entry: str, needle: str, delta: int, declaration: str
) -> None:
    [location] = _find(nav_dir, entry, needle, delta)
    assert location.path.is_relative_to(_STDLIB)
    assert declaration in location.text


@pytest.mark.parametrize(
    ("needle", "delta", "declaration"),
    [
        ("instance Show[R]", 9, "builtin trait Show[A]"),
        ('def show(self) = "r"', 4, "def show(self) -> text"),
        ("instance Parse[R]", 9, "builtin trait Parse[A]"),
        ("def parse(source, origin)", 4, "def parse(source: text"),
        ("instance Complete[R]", 9, "builtin trait Complete[A]"),
        ("def completions(prefix)", 4, "def completions(prefix: text)"),
        ("{Show[T]", 1, "builtin trait Show[A]"),
        ("bare = show(v)", 7, "def show(self) -> text"),
        ("v.show()", 2, "def show(self) -> text"),
        ("d.show()", 2, "def show(self) -> text"),
        ("R(x = 2).show()", 9, "def show(self) -> text"),
        ('parse::[T]("1")', 0, "def parse(source: text"),
        ('completions::[T]("p")', 0, "def completions(prefix: text)"),
        ('try-parse::[R]("1")', 0, "def try-parse[T]"),
        ("d: duration", 3, "builtin type duration = decimal"),
        ("duration = minute", 11, "let minute: duration"),
        ('parse::[duration]("1s")', 0, "def parse(source: text"),
        ('parse::[duration]("1s")', 8, "builtin type duration = decimal"),
    ],
)
def test_definitions_reach_builtin_traits_and_duration(
    nav_dir: Path, needle: str, delta: int, declaration: str
) -> None:
    [location] = _find(nav_dir, "builtins.agl", needle, delta)
    assert location.path.is_relative_to(_STDLIB)
    assert declaration in location.text


@pytest.mark.parametrize(
    ("entry", "needle", "delta"),
    [
        ("main.agl", "program def", 0),
        ("main.agl", "[1, 2]", 1),
        ("main.agl", "*\n\ndef", 2),
        ("main.agl", "print(err)\n", 11),
        ("main.agl", "n: int", 3),
        ("more.agl", "use lib::geo as g", 16),
        ("more.agl", "prio +", 5),
    ],
)
def test_definitions_ignore_unresolved_positions(
    nav_dir: Path, entry: str, needle: str, delta: int
) -> None:
    assert _find(nav_dir, entry, needle, delta) == []


_CONFIG_FILES = {
    "cfg.agl": """\
def helper(@param n: int = 1) -> int = n

scope Sc
  def deep(@param depth: int = 2) -> int = depth
end Sc

record Counter
  start: int

def Counter::bump(self, @param by: int = 1) -> int = self.start + by
""",
    "main.agl": """\
import cfg as t

def own(@param k: int = 1) -> int = k

scope Loc
  def inner(@param d: int = 2) -> int = d
end Loc

@config(
  t::helper::n = 5,
  t::Sc::deep::depth = 6,
  t::Counter::bump::by = 3,
  own::k = 4,
  Loc::inner::d = 2,
  main::x = 3,
)
program def main(x: int = 0) -> unit = ()
""",
}


@pytest.mark.parametrize(
    ("needle", "delta", "target", "target_needle", "target_delta"),
    [
        # Module-qualified function: module, function, then its parameter.
        ("t::helper::n", 0, "cfg.agl", "def helper", 0),
        ("t::helper::n", 3, "cfg.agl", "def helper", 4),
        ("t::helper::n", 11, "cfg.agl", "n: int", 0),
        # A scope region owning the function.
        ("t::Sc::deep::depth", 3, "cfg.agl", "scope Sc", 6),
        ("t::Sc::deep::depth", 7, "cfg.agl", "def deep", 4),
        ("depth = 6", 0, "cfg.agl", "depth: int", 0),
        # A method through its receiver type.
        ("t::Counter::bump::by", 3, "cfg.agl", "record Counter", 7),
        ("t::Counter::bump::by", 13, "cfg.agl", "Counter::bump", 9),
        ("by = 3", 0, "cfg.agl", "by: int", 0),
        # This module's function and scope region.
        ("own::k", 0, "main.agl", "def own", 4),
        ("own::k", 5, "main.agl", "k: int", 0),
        ("Loc::inner::d", 0, "main.agl", "scope Loc", 6),
        ("Loc::inner::d", 5, "main.agl", "def inner", 4),
        ("Loc::inner::d", 12, "main.agl", "d: int", 0),
        # The program's own argument.
        ("main::x", 0, "main.agl", "program def main", 12),
        ("main::x", 6, "main.agl", "x: int", 0),
    ],
)
def test_definitions_resolve_config_function_parameter_keys(
    nav_dir: Path, needle: str, delta: int, target: str, target_needle: str, target_delta: int
) -> None:
    found = _find(nav_dir, "main.agl", needle, delta, _CONFIG_FILES)
    assert found == [_at(nav_dir, target, target_needle, target_delta, _CONFIG_FILES)]


def test_definitions_locate_outer_binder_in_chained_as_pattern(nav_dir: Path) -> None:
    files = {
        "main.agl": """\
enum Shape
  | Rect(w: int, h: int)

def example(shape: Shape) -> Shape =
  case shape of
    | Rect(w, h) as rect as whole => whole
"""
    }

    assert _find(nav_dir, "main.agl", "=> whole", 3, files) == [
        _at(nav_dir, "main.agl", "as whole", 3, files=files)
    ]


def test_definitions_locate_repeated_declarations_in_scoped_members() -> None:
    path = Path(__file__).resolve().parent / "agl/programs/scope/scoped_members.agl"
    source = path.read_text(encoding="utf-8")
    parsed = PipelineDriver.parse_entry(source, entry_path=path)
    prepared = PipelineDriver.prepare_parsed_entry(parsed)
    assert prepared.resolved is not None, prepared.diagnostics
    checked = PipelineDriver.typecheck_resolved(prepared.resolved)
    offset = source.index("flag: Flag") + len("flag: ")

    assert definitions(prepared.resolved, checked, source, offset) == [
        _location(path, source, _cursor(source, "enum Flag | inner", len("enum ")))
    ]


def test_definitions_of_a_wildcard_import_are_the_modules_it_covers(nav_dir: Path) -> None:
    files = {
        "main.agl": "import parts/*\n\nlet total = one::a + two::b\n",
        "parts/two.agl": "let b = 2\n",
        "parts/one.agl": "let a = 1\n",
        "other.agl": "let c = 3\n",
    }
    assert _find(nav_dir, "main.agl", "parts/*", files=files) == [
        _at(nav_dir, "parts/one.agl", "let a", files=files),
        _at(nav_dir, "parts/two.agl", "let b", files=files),
    ]


def test_definitions_need_a_file_backed_entry() -> None:
    source = "def f(n: int) -> int = n\n"
    prepared = PipelineDriver.prepare_parsed_entry(PipelineDriver.parse_entry(source))
    assert prepared.resolved is not None
    assert definitions(prepared.resolved, None, source, source.index("= n") + 2) == []


def test_definitions_fall_back_to_scope_when_type_checking_fails(nav_dir: Path) -> None:
    files = {
        **_FILES,
        "main.agl": _MAIN + '  let bad: int = "text"\n  bad\n',
        "lib.agl": _LIB + 'def broken() -> int = "text"\n',
    }
    assert _find(nav_dir, "main.agl", "twice(p.x)", files=files) == [
        _at(nav_dir, "main.agl", "def twice", 4, files=files)
    ]
    assert _find(nav_dir, "main.agl", "p.x)", 2, files=files) == []
    # A bare pattern is a binder unless it could also name a constructor.
    assert _find(nav_dir, "lib.agl", "Circle(r) =>", 7, files=files) == [
        _at(nav_dir, "lib.agl", "Circle(r) =>", 7, files=files)
    ]
    assert _find(nav_dir, "lib.agl", "None =>", files=files) == []


def test_definitions_select_bare_constructor_patterns(nav_dir: Path) -> None:
    [location] = _find(nav_dir, "lib.agl", "None =>")
    assert location.path.is_relative_to(_STDLIB)
    assert "None" in location.text


@pytest.mark.parametrize(
    ("line", "column", "expected"),
    [(1, 1, 0), (2, 3, 6), (2, 4, 7), (3, 1, None), (2, 5, None), (0, 1, None), (1, 0, None)],
)
def test_source_offset(line: int, column: int, expected: int | None) -> None:
    assert source_offset("abc\ndef", line, column) == expected


_QUALIFIED_HEADS = {
    "kit.agl": """\
trait Show[A]
  def show(self) -> text
""",
    "main.agl": """\
import kit

scope Z
  trait Inner[A]
    def inner(self) -> text
end Z

record Flag
  on: bool

record Label
  text: text

record Wrap[A]
  item: A

instance Z::Inner[int]
  def inner(self) = "z"

instance kit::Show[Flag]
  def show(self) = "b"

scope Region
  instance kit::Show[Label]
    def show(self) = self
end Region

instance[A]{kit::Show[A]} kit::Show[Wrap[A]]
  def show(self) = "a"

program def main() -> unit = print("")
""",
}


@pytest.mark.parametrize(
    ("needle", "target_file", "target_needle"),
    [
        ('inner(self) = "z"', "main.agl", "inner(self) -> text"),
        ('show(self) = "b"', "kit.agl", "show(self) -> text"),
        ("show(self) = self", "kit.agl", "show(self) -> text"),
        ('show(self) = "a"', "kit.agl", "show(self) -> text"),
    ],
)
def test_definitions_resolve_instance_members_of_qualified_heads(
    nav_dir: Path, needle: str, target_file: str, target_needle: str
) -> None:
    files = _QUALIFIED_HEADS
    found = _find(nav_dir, "main.agl", needle, 0, files)
    assert found == [_at(nav_dir, target_file, target_needle, 0, files)]


@pytest.mark.parametrize("result", ['"shown"', "false"], ids=["checked", "scope-only"])
def test_definitions_resolve_instance_members_through_aliases(nav_dir: Path, result: str) -> None:
    files = {
        "kit.agl": "trait Show[A]\n  def show(self) -> text\n",
        "aliases.agl": "import kit\ntype Shows[A] = kit::Show[A]\n",
        "main.agl": f"""\
import aliases

record Item
  n: int

type ShowInt = aliases::Shows[Item]

instance ShowInt
  def show(self) = {result}
""",
    }
    assert _find(nav_dir, "main.agl", "show(self)", files=files) == [
        _at(nav_dir, "kit.agl", "show(self)", files=files)
    ]
    assert _find(nav_dir, "main.agl", "instance ShowInt", 9, files=files) == [
        _at(nav_dir, "main.agl", "type ShowInt", 5, files=files)
    ]


def test_definitions_resolve_instance_members_of_a_trait_passed_through_an_alias(
    nav_dir: Path,
) -> None:
    files = {
        "main.agl": """\
trait Show[A]
  def show(self) -> text

type Id[T] = T

instance Id[Show[int]]
  def show(self) = "shown"
""",
    }
    assert _find(nav_dir, "main.agl", 'show(self) = "shown"', files=files) == [
        _at(nav_dir, "main.agl", "show(self) -> text", files=files)
    ]


@pytest.mark.parametrize(
    ("declaration", "head"),
    [
        ("record NotATrait\n  value: int\n", "NotATrait"),
        ("enum Shape\n  | Dot(x: int)\n", "Shape::Dot"),
        ("enum Shape\n  | Dot(x: int)\n\ntype Point = Shape::Dot\n", "Point"),
    ],
)
def test_definitions_ignore_instance_members_of_non_trait_heads(
    nav_dir: Path, declaration: str, head: str
) -> None:
    files = {"main.agl": f'{declaration}\ninstance {head}\n  def show(self) = "not a trait"\n'}
    assert _find(nav_dir, "main.agl", "show(self)", files=files) == []


_SIGNATURES = {
    "decls.agl": """\
record Point
  x: int
  y: int

record Duo[A, B]
  first: A
  second: B

enum Tree[T]
  | Leaf(value: T)
  | Node(left: Tree[T], right: Tree[T])

trait Display[A]
  def display(self) -> text

trait Same[A]
  def same(self, other: A) -> bool

trait Named[A] extends Same[A]
  def name(x: A) -> text

trait T[T]
  def take(x: T) -> text

def T::take-other(self, peer: Self) -> text = "t"
def preserve[T]{ev: T[T]}(x: T) -> T = x

scope geo
  record Spot
    z: int

  trait Draw[D]
    def draw(self) -> text

  def one() -> int = 1
  def Spot::norm(self) -> int = self.z
  def Draw::describe(self) -> text = self.draw()
end geo

def Point::scaled(self, by: int = 1) -> int = self.x * by
def Display::twin(self, other: Self) -> text = other.display()
def mk(x: int, y: int = 0) -> Point = Point(x = x, y = y)
def keep[T](value: T) -> T = value
def label[T]{n: Named[T]}(x: T) -> text = n.name(x)
def array[E]::first-of(self) -> E = self[0]
def array[E]::mapped[U](self, f: (E) -> U) -> array[U] = self.map(f)
def bump(p: Point) -> Point = p with y = 2
def dict[_, V]::sizes(self) -> V = self.values()[0]
""",
    "client.agl": """\
import decls::*
import decls::{Point as P, Display as S}
use decls::geo as g

def P::m1(self) -> int = self.x
def g::Spot::m3(self) -> int = self.z
def S::m4(self) -> text = self.display()
def Point::double(self) -> int = self.x * 2
def geo::Spot::far(self) -> int = self.z
def decls::Point::abs(self) -> int = self.x
def Display::plain(self, other: Self) -> text = self.display() ++ other.display()

scope zone
  record Cell
    v: int
  def Cell::val(self) -> int = self.v
end zone

def zone::loose(self: int) -> int = self

record Wrap[A]
  item: A

instance[A]{Display[A]} Display[Wrap[A]]
  def display(self) = "a"

program def main() -> unit =
  let p = mk(x = 1)
  let q = Point(x = 1, y = 2)
  let t = Display(display = fn(x: int) => "i")
  let e = Duo(first = 1, second = "a")
  let l = Tree::Leaf(value = 1)
  print(p.scaled(by = 2) + decls::mk(x = 1, y = 3).x)
  print(keep(value = 1))
  print((q with x = 3).x + g::one())
  print((e with second = "b").second)
""",
}


@pytest.mark.parametrize(
    ("entry", "needle", "delta", "target", "target_needle", "target_delta"),
    [
        # Method owners: types, derived-method traits, qualified and scope-region owners.
        ("client.agl", "Point::double", 0, "decls.agl", "record Point", 7),
        ("client.agl", "Display::plain", 0, "decls.agl", "trait Display[A]", 6),
        ("client.agl", "geo::Spot::far", 0, "decls.agl", "scope geo", 6),
        ("client.agl", "geo::Spot::far", 5, "decls.agl", "record Spot", 7),
        ("client.agl", "P::m1", 0, "decls.agl", "record Point", 7),
        ("client.agl", "g::Spot::m3", 0, "decls.agl", "scope geo", 6),
        ("client.agl", "g::Spot::m3", 3, "decls.agl", "record Spot", 7),
        ("client.agl", "S::m4", 0, "decls.agl", "trait Display[A]", 6),
        ("client.agl", "decls::Point::abs", 0, "decls.agl", "record Point", 0),
        ("client.agl", "decls::Point::abs", 7, "decls.agl", "record Point", 7),
        ("client.agl", "Cell::val", 0, "client.agl", "record Cell", 7),
        # An annotated receiver outside a type scope declares an ordinary function.
        ("client.agl", "zone::loose", 6, "client.agl", "zone::loose", 6),
        ("client.agl", "zone::loose", 0, "client.agl", "scope zone", 6),
        # An ordinary qualified path spelled through a `use` alias.
        ("client.agl", "g::one", 0, "decls.agl", "scope geo", 6),
        ("client.agl", "g::one", 3, "decls.agl", "def one", 4),
        ("decls.agl", "Spot::norm", 0, "decls.agl", "record Spot", 7),
        ("decls.agl", "Draw::describe", 0, "decls.agl", "trait Draw", 6),
        # Type variables of functions, types, traits, instances and constraints.
        ("decls.agl", "-> T = value", 3, "decls.agl", "keep[T]", 5),
        ("decls.agl", "keep[T](value: T)", 15, "decls.agl", "keep[T]", 5),
        ("decls.agl", "keep[T]", 5, "decls.agl", "keep[T]", 5),
        ("decls.agl", "first: A", 7, "decls.agl", "record Duo[A, B]", 11),
        ("decls.agl", "second: B", 8, "decls.agl", "record Duo[A, B]", 14),
        ("decls.agl", "Leaf(value: T)", 12, "decls.agl", "enum Tree[T]", 10),
        ("decls.agl", "left: Tree[T]", 11, "decls.agl", "enum Tree[T]", 10),
        ("decls.agl", "other: A)", 7, "decls.agl", "trait Same[A]", 11),
        ("decls.agl", "extends Same[A]", 13, "decls.agl", "trait Named[A]", 12),
        # A trait and its same-spelled type parameter are distinct targets.
        ("decls.agl", "take(x: T)", 8, "decls.agl", "trait T[T]", 8),
        ("decls.agl", "trait T[T]", 8, "decls.agl", "trait T[T]", 8),
        ("decls.agl", "T::take-other", 0, "decls.agl", "trait T[T]", 6),
        ("decls.agl", "peer: Self", 6, "decls.agl", "trait T[T]", 8),
        ("decls.agl", "ev: T[T]", 4, "decls.agl", "trait T[T]", 6),
        ("decls.agl", "ev: T[T]", 6, "decls.agl", "preserve[T]", 9),
        ("decls.agl", "Named[T]}", 6, "decls.agl", "label[T]", 6),
        ("client.agl", "Display[Wrap[A]]", 13, "client.agl", "instance[A]", 9),
        ("client.agl", "{Display[A]}", 9, "client.agl", "instance[A]", 9),
        # A builtin receiver's parameter is bound in its head.
        ("decls.agl", "-> V = self", 3, "decls.agl", "dict[_, V]", 8),
        ("decls.agl", "-> E = self", 3, "decls.agl", "array[E]::first-of", 6),
        ("decls.agl", "array[E]::first-of", 6, "decls.agl", "array[E]::first-of", 6),
        # A builtin receiver method's own and head-bound parameters.
        ("decls.agl", "array[U] = self", 6, "decls.agl", "mapped[U]", 7),
        ("decls.agl", "-> U) ->", 3, "decls.agl", "mapped[U]", 7),
        ("decls.agl", "mapped[U]", 7, "decls.agl", "mapped[U]", 7),
        ("decls.agl", "(E) -> U", 1, "decls.agl", "array[E]::mapped", 6),
        ("decls.agl", "array[E]::mapped", 6, "decls.agl", "array[E]::mapped", 6),
        # The implicit Self of a derived method is the trait's first parameter.
        ("decls.agl", "other: Self", 7, "decls.agl", "trait Display[A]", 14),
        ("client.agl", "other: Self", 7, "decls.agl", "trait Display[A]", 14),
        # Named arguments of calls, constructors, methods and qualified calls.
        ("client.agl", "mk(x = 1)", 3, "decls.agl", "mk(x: int", 3),
        ("client.agl", "decls::mk(x = 1, y = 3)", 10, "decls.agl", "mk(x: int", 3),
        ("client.agl", "decls::mk(x = 1, y = 3)", 17, "decls.agl", "y: int = 0", 0),
        ("client.agl", "keep(value = 1)", 5, "decls.agl", "keep[T](value: T)", 8),
        ("client.agl", "Point(x = 1, y = 2)", 6, "decls.agl", "record Point\n  x: int", 15),
        ("client.agl", "Point(x = 1, y = 2)", 13, "decls.agl", "y: int\n\nrecord Duo", 0),
        ("client.agl", "Duo(first = 1", 4, "decls.agl", "first: A", 0),
        ("client.agl", 'second = "a"', 0, "decls.agl", "second: B", 0),
        ("client.agl", "Leaf(value = 1)", 5, "decls.agl", "Leaf(value: T)", 5),
        ("client.agl", "Display(display = fn", 8, "decls.agl", "display(self) -> text", 0),
        ("client.agl", "p.scaled(by = 2)", 10, "decls.agl", "by: int = 1", 0),
        # Fields named in a record update, found from the updated expression's type.
        ("decls.agl", "y = 2", 0, "decls.agl", "y: int\n\nrecord Duo", 0),
        ("client.agl", "x = 3", 0, "decls.agl", "record Point\n  x: int", 15),
        ("client.agl", 'second = "b"', 0, "decls.agl", "second: B", 0),
        ("decls.agl", "Point(x = x, y = y)", 6, "decls.agl", "record Point\n  x: int", 15),
        # A named constraint entry declares itself and is resolved from the body.
        ("decls.agl", "label[T]{n:", 9, "decls.agl", "label[T]{n:", 9),
        ("decls.agl", "n.name(x)", 0, "decls.agl", "label[T]{n:", 9),
        ("decls.agl", "n.name(x)", 2, "decls.agl", "name(x: A)", 0),
    ],
)
def test_definitions_resolve_signature_names(
    nav_dir: Path,
    entry: str,
    needle: str,
    delta: int,
    target: str,
    target_needle: str,
    target_delta: int,
) -> None:
    found = _find(nav_dir, entry, needle, delta, _SIGNATURES)
    assert found == [_at(nav_dir, target, target_needle, target_delta, _SIGNATURES)]


@pytest.mark.parametrize("result", ['"shown"', "false"], ids=["checked", "scope-only"])
def test_definitions_resolve_named_constructor_arguments_through_aliases(
    nav_dir: Path, result: str
) -> None:
    files = {
        "kit.agl": "trait Show[A]\n  def show(self) -> text\n",
        "main.agl": f"""\
import kit

type IntShow = kit::Show[int]

def shower() -> IntShow = IntShow(show = fn(x: int) => {result})
""",
    }
    assert _find(nav_dir, "main.agl", "IntShow(show", files=files) == [
        _at(nav_dir, "main.agl", "type IntShow", 5, files=files)
    ]
    expected = [_at(nav_dir, "kit.agl", "show(self)", files=files)] if result != "false" else []
    assert _find(nav_dir, "main.agl", "show = fn", files=files) == expected


def test_definitions_resolve_record_constructor_alias(nav_dir: Path) -> None:
    files = {
        "main.agl": (
            "record Box\n  value: int\n\ntype Alias = Box\n\ndef f() -> Box = Alias(value = 1)\n"
        )
    }
    assert _find(nav_dir, "main.agl", "value = 1", files=files) == [
        _at(nav_dir, "main.agl", "value: int", files=files)
    ]


def test_definitions_resolve_builtin_trait_constructor_alias(nav_dir: Path) -> None:
    files = {
        "main.agl": (
            "type IntShow = Show[int]\n\n"
            'def shower() -> IntShow = IntShow(show = fn(x: int) => "x")\n'
        )
    }
    found = _find(nav_dir, "main.agl", "show = fn", files=files)
    assert len(found) == 1
    assert "show" in found[0].text


_UNOWNED_ARGUMENTS = """\
record Box
  a: int

def mk(a: int) -> int = a
def curry() -> (int) -> int = fn(a: int) => a

program def main() -> unit =
  let f = fn(a: int) => a
  let b = Box(a = 1)
  print(Box(zz = 2).a)
  print(f(a = 1))
  print(curry()(a = 2))
  print((b with a = 3).a)
"""


@pytest.mark.parametrize("needle", ["zz = 2", "a = 1))", "a = 2"])
def test_definitions_ignore_named_arguments_without_a_declared_callee(
    nav_dir: Path, needle: str
) -> None:
    files = {"main.agl": _UNOWNED_ARGUMENTS}
    assert _find(nav_dir, "main.agl", needle, 0, files) == []


def test_definitions_resolve_record_update_fields_of_a_local_record(nav_dir: Path) -> None:
    files = {"main.agl": "record Box\n  a: int\n\ndef edit(b: Box) -> Box = b with a = 3\n"}
    assert _find(nav_dir, "main.agl", "a = 3", 0, files) == [
        _at(nav_dir, "main.agl", "a: int", 0, files)
    ]


def test_definitions_are_located_in_a_file_starting_with_blank_lines(nav_dir: Path) -> None:
    files = {
        "blank.agl": "\n\ndef one() -> int = 1\n",
        "main.agl": "import blank\n\nlet n = blank::one()\n",
    }

    (module,) = _find(nav_dir, "main.agl", "blank\n", 0, files)
    (function,) = _find(nav_dir, "main.agl", "one()", 0, files)

    assert (module.line, module.column, module.text) == (1, 1, "")
    assert (function.line, function.column, function.text) == (3, 5, "def one() -> int = 1")


def test_definitions_ignore_unknown_record_update_fields(nav_dir: Path) -> None:
    files = {"main.agl": "record Box\n  a: int\n\ndef edit(b: Box) -> Box = b with zz = 3\n"}
    assert _find(nav_dir, "main.agl", "zz = 3", 0, files) == []


def test_definitions_ignore_named_arguments_of_a_function_parameter(nav_dir: Path) -> None:
    files = {"main.agl": "def apply(g: (int) -> int) -> int = g(a = 1)\n"}
    assert _find(nav_dir, "main.agl", "a = 1", 0, files) == []


def test_definitions_ignore_pattern_field_labels(nav_dir: Path) -> None:
    files = {
        "main.agl": (
            "enum Shape\n  | Circle(r: int)\n\n"
            "def radius(s: Shape) -> int =\n  case s of\n    | Circle(r = x) => x\n"
        )
    }
    assert _find(nav_dir, "main.agl", "r = x", 0, files) == []
