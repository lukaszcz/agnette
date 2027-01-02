"""Reading structured values whose components have their own ``parse``."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import fields, is_dataclass, replace
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.ir.ids import SymbolId
from agnette.agl.ir.nodes import IrParseReading, IrParseScope
from agnette.agl.ir.program import ExecutableProgram
from agnette.agl.ir.validate import InvalidIrError, validate_ir
from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from tests._agl_helpers import agl_roots, run_inline_code
from tests.agl.ir_harness import compile_checked_module, lower_compiled_module
from tests.agl.isolated_runner import run_callable
from tests.agl.module_graph import resolve_and_check_inline_entry
from tests.agl.scoped_cases import printed_by_case

# ``Secs`` renders in a notation of its own and reads only that; ``Tag`` counts its readings.
_HEADER = """\
import std/value::ParseOrigin

def bad-text(message: text, raw: text) -> CastError =
  CastError(message = message, source-type = "text", target-type = "slot", raw = raw)

record Secs
  total: int

instance Show[Secs]
  def show(self) = "%{self.total}s"

instance Parse[Secs]
  def parse(source: text, origin) =
    if source.ends-with("s") => Secs(total = parse::[int](source.replace("s", "")))
    else => raise bad-text("no unit", source)

var readings = 0

record Tag
  name: text

instance Parse[Tag]
  def parse(source: text, origin) =
    readings := readings + 1
    if source.starts-with("#") => Tag(name = source.replace("#", ""))
    else => raise bad-text("no mark", source)

instance Show[Tag]
  def show(self) = "#%{self.name}"

record Job
  wait: Secs
  tags: array[Tag]
  limit: int

enum Step
  | Sleep(length: Secs)
  | Label(tag: Tag, count: int)
"""


def _literal(value: str) -> str:
    """*value* as an AgL text literal, without holes."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%{", "\\%{")
    return '"' + escaped.replace("\n", "\\n").replace("\t", "\\t") + '"'


def _run(body: str, capsys: pytest.CaptureFixture[str]) -> str:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _HEADER + body + "\n")
    assert result.ok, result.error or result.diagnostics
    return capsys.readouterr().out


def _run_all(
    bodies: Iterable[str], capsys: pytest.CaptureFixture[str], shared: str = ""
) -> dict[str, str]:
    """What each of *bodies* prints, all in one program after the *shared* declarations.

    Each body is in a scope of its own, which the names it shows are without, and runs with
    ``readings`` at zero.
    """
    return printed_by_case(
        lambda cases: _run(shared + cases, capsys), bodies, before="readings := 0"
    )


def _assert_printed(
    programs: dict[str, tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    """Assert what each named ``(body, output)`` prints, all in one program."""
    printed = _run_all((body for body, _ in programs.values()), capsys)
    assert dict(zip(programs, printed.values(), strict=True)) == {
        name: output for name, (_, output) in programs.items()
    }


def _read_back(declarations: str, target: str, value: str) -> str:
    """Whether what ``show`` renders of *value* reads back as it, as a program body."""
    return f"""\
{declarations}
let original: {target} = {value}
let back = parse::[{target}](show(original))
print(back == original)"""


def test_parse_reads_back_what_show_renders(capsys: pytest.CaptureFixture[str]) -> None:
    values = [
        ("Secs", "Secs(total = 5)"),
        ("array[Secs]", "[Secs(total = 5), Secs(total = 60)]"),
        ("array[array[Secs]]", "[[Secs(total = 5)], []]"),
        ("dict[text, Secs]", '{"a": Secs(total = 5)}'),
        ("dict[Secs, int]", "{Secs(total = 5): 1, Secs(total = 6): 2}"),
        ("dict[Secs, Tag]", '{Secs(total = 5): Tag(name = "a")}'),
        ("Job", 'Job(wait = Secs(total = 5), tags = [Tag(name = "a")], limit = 3)'),
        ("array[Step]", '[Sleep(length = Secs(total = 5)), Label(Tag("x"), 2)]'),
        ("Option[Secs]", "Some(Secs(total = 5))"),
        ("array[Option[Secs]]", "[Some(Secs(total = 5)), None]"),
        ("dict[Tag, array[Job]]", '{Tag(name = "k"): [Job(Secs(total = 1), [], 2)]}'),
    ]
    bodies = [_read_back("", target, value) for target, value in values]

    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "true\n")


def test_programs_read_slots_of_json_and_value_syntax(capsys: pytest.CaptureFixture[str]) -> None:
    programs = {
        "quoted notations and numbers are read side by side": (
            """\
let job = parse::[Job]('{"wait": "5s", "tags": ["#a", "#b"], "limit": 3}')
print(job.wait.total)
print(job.tags == [Tag(name = "a"), Tag(name = "b")])
print(job.limit)""",
            "5\ntrue\n3\n",
        ),
        "text keys of json objects are kept beside quoted notations": (
            """\
let jobs = parse::[dict[text, Job]]('{"a": {"wait": "5s", "tags": ["#a"], "limit": 3}}')
print(jobs["a"].wait.total)""",
            "5\n",
        ),
        "each slot is read once": (
            """\
let _ = parse::[array[Tag]]('["#a", "#b"]')
let _ = parse::[dict[Tag, Tag]]('{"#a": "#b"}')
let _ = parse::[Job]('Job(wait = "1s", tags = ["#a"], limit = 1)')
print(readings)""",
            "5\n",
        ),
        "malformed dict entry does not read keys": (
            """\
let read = try-parse::[dict[Tag, int]]('[{"key": "#a", "value": 1, "extra": 2}]')
print(read is Err)
print(readings)""",
            "true\n0\n",
        ),
        "keys that read alike are duplicates": (
            """\
let read = try-parse::[dict[Secs, int]]('{"5s": 1, "05s": 2}')
print(read is Err)""",
            "true\n",
        ),
        "a cast from json uses no parse instance": (
            """\
let data: json = ["#a"]
let tags = try data as array[Tag] catch _ => []
print(tags)
print(readings)""",
            "[]\n0\n",
        ),
        "a generic function reads slots by its given parse": (
            """\
def read-all[T]{Parse[T], Decodable[T]}(source: text) -> array[T] = parse::[array[T]](source)

print(read-all::[Secs]('["1s", "2s"]') == [Secs(total = 1), Secs(total = 2)])
print(read-all::[int]('[1, 2]') == [1, 2])""",
            "true\ntrue\n",
        ),
        "a type reads its own components by its own parse": (
            """\
record Node
  children: array[Node]
  wait: Secs

instance Parse[Node]
  def parse(source: text, origin) =
    if source == "leaf" => Node([], Secs(total = 0))
    else => raise bad-text("not a leaf", source)

let node = parse::[Node]('Node(["leaf", Node(["leaf"], "1s")], "2s")')
print(node.children[0] == Node([], Secs(total = 0)))
print(node.children[1].children[0] == Node([], Secs(total = 0)))""",
            "true\ntrue\n",
        ),
        "a contextual instance reads the recursive type it lies within": (
            """\
record Box[T]
  items: array[T]

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) =
    if source == "leaf" => Box(items = [])
    else => Box(items = [parse::[T](source)])

record Tree
  kids: Box[Tree]

let tree = parse::[Tree]('Tree("Tree(\\\\"leaf\\\\")")')
print(tree == Tree(Box([Tree(Box([]))])))""",
            "true\n",
        ),
        "texts at slots of json form are read": (
            _LEVELS
            + """\
let expected: dict[Level, int] = {Low: 1, High: 2}
print(parse::[dict[Level, int]]('{"l": 1, "h": 2}') == expected)
let twice = try-parse::[dict[Level, int]]('{"l": 1, "low": 2}')
print(twice is Err)
let entries = parse::[dict[Secs, int]]('[{"key": "1s", "value": 2}]')
print(entries == {Secs(total = 1): 2})
let steps = parse::[array[Step]]('[{"$case": "Sleep", "length": "5s"}]')
let slept: array[Step] = [Sleep(Secs(total = 5))]
print(steps == slept)
let unknown = try-parse::[array[Step]]('[{"$case": "Nap", "length": "5s"}]')
print(unknown is Err)
let odd = try-parse::[Job]('[1]')
print(odd is Err)
let extra = try-parse::[Job]('{"wait": "5s", "tags": [], "limit": 1, "more": 1}')
print(extra is Err)
let shape = try-parse::[array[Secs]]('{"a": "1s"}')
print(shape is Err)""",
            "true\n" * 8,
        ),
    }
    _assert_printed(programs, capsys)


def test_a_text_the_slot_does_not_read_is_taken_as_a_string_of_its_type(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Note
  body: text

instance Show[Note]
  def show(self) = "note %{self.body}"

let kept = try-parse::[array[Note]]('["x"]')
print(kept is Err)
let failed = try-parse::[array[Secs]]('["x"]')
print(failed is Err)
print(readings)"""

    output = _run(body, capsys)

    assert output.splitlines() == ["true", "true", "0"]


def test_duplicate_text_keys_rejected_before_custom_reading(
    capsys: pytest.CaptureFixture[str],
) -> None:
    keys = [
        ("type Key = text", "source ++ show(readings)", '{"dup": 1, "dup": 2}'),
        ("type Key = int", "readings", r'{"dup": 1, "\u0064up": 2}'),
        ("record Key\n  n: int", "Key(readings)", '{"dup": 1, "dup": 2,}'),
    ]
    bodies = [
        f"""\
{declaration}
instance Parse[Key]
  def parse(source: text, origin) =
    readings := readings + 1
    {parsed_key}
let read = try-parse::[dict[Key, int]]({_literal(source)})
print(read is Err)
print(readings)"""
        for declaration, parsed_key, source in keys
    ]

    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "true\n0\n")


def test_parse_reads_back_what_show_renders_at_any_depth(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A recursive type with no notation of its own, holding some that have one.
    tree = """\
enum Tree
  | Leaf(value: Secs)
  | Branch(left: Tree, right: Tree)
"""
    values = [
        (
            "",
            "array[Tree]",
            "[Branch(Leaf(Secs(total = 1)), Leaf(Secs(total = 2)))]",
        ),
        (
            """\
record Box[T]
  item: T
""",
            "Box[array[Box[Secs]]]",
            "Box([Box(Secs(total = 1))])",
        ),
        (
            """\
record Box[T]
  item: T

instance[T]{Show[T]} Show[Box[T]]
  def show(self) = "@%{self.item}"

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) = Box(item = parse::[T](source.replace("@", "")))
""",
            "array[Box[Box[Secs]]]",
            "[Box(Box(Secs(total = 3)))]",
        ),
        (
            """\
record Box[T]
  item: T

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) = raise bad-text("never", source)

record Wrap
  other: dict[text, Secs]
  boxes: array[Box[Box[Wrap]]]

instance Parse[Wrap]
  def parse(source: text, origin) = raise bad-text("never", source)
""",
            "array[Wrap]",
            '[Wrap({"a": Secs(total = 1)}, [Box(Box(Wrap({}, [])))])]',
        ),
    ]
    bodies = [_read_back(*value) for value in values]

    assert _run_all(bodies, capsys, tree) == dict.fromkeys(bodies, "true\n")


def _lowered(program: ExecutableProgram) -> tuple[object, ...]:
    """The IR of *program*'s entry module, and of the parse entries."""
    initializers = program.modules[program.entry_module].initializers
    return (initializers, tuple(program.parse_definitions.values()))


def _nodes(node: object) -> Iterator[object]:
    """*node* and every IR node it holds."""
    yield node
    if isinstance(node, tuple):
        for item in node:
            yield from _nodes(item)
    elif is_dataclass(node):
        for field in fields(node):
            yield from _nodes(getattr(node, field.name))


@pytest.mark.parametrize(
    ("declarations", "planned"),
    [
        ("", False),
        # An instance for a type the target does not hold plans nothing.
        ('instance Show[Unused]\n  def show(self) = "yes"\n', False),
        ('instance Show[Mark]\n  def show(self) = "n"\n', True),
    ],
)
def test_only_a_target_holding_a_custom_instance_is_planned(
    declarations: str, planned: bool
) -> None:
    source = f"""\
record Other
  value: int

record Unused
  value: int

record Mark
  value: int

record Pair
  plain: Other
  first: Mark
  rest: array[Pair]

{declarations}
let _ = parse::[dict[text, array[Pair]]]("{{}}")
()
"""
    checked = resolve_and_check_inline_entry(source)
    program = lower_compiled_module(compile_checked_module(checked), source_text=source)

    assert any(isinstance(n, IrParseReading) for n in _nodes(_lowered(program))) is planned


_LEVELS = """\
enum Level
  | Low
  | High

instance Show[Level]
  def show(self) = "?"

instance Parse[Level]
  def parse(source: text, origin) =
    if source == "l" or source == "low" => Low
    else => High

"""


def test_programs_read_by_the_instances_in_reach(capsys: pytest.CaptureFixture[str]) -> None:
    programs = {
        "nested readers receive the origin of the whole text": (
            """\
record From
  name: text

instance Parse[From]
  def parse(source: text, origin) =
    case origin of
      | ParseOrigin::Argument => From(name = "argument")
      | _ => From(name = "program")

let given = parse::[array[From]]('["x"]', ParseOrigin::Argument)
print(given[0].name)""",
            "argument\n",
        ),
        "a contextual type is read by its own instance": (
            _BOXES
            + """\
let box = parse::[Box[Box[Secs]]]("@@3s")
print(box.item.item.total)
print(parse::[Box[array[Box[Secs]]]](show(Box([Box(Secs(total = 4))]))).item[0].item.total)""",
            "3\n4\n",
        ),
        "a made value reads the components of its type by that types reading": (
            """\
record Node
  children: array[Node]

instance Show[Node]
  def show(self) = "node"

def leaves() -> Parse[Node] =
  Parse(parse = fn(source: text, origin: ParseOrigin) =>
    if source == "leaf" => Node(children = []) else => raise bad-text("no leaf", source))

print(try-parse::[Node]('{"children": ["leaf"]}') is Err)
let made = leaves()
print(made.parse("leaf").children.size())
print(made.parse('{"children": [{"children": []}]}').children.size())""",
            "true\n0\n1\n",
        ),
        "a slot below one that uses a given is read with it": (
            """\
record Inner[T]
  item: T

record Outer[T]
  inner: array[Inner[T]]

instance[T]{Parse[T]} Parse[Inner[T]]
  def parse(source: text, origin) = Inner(item = parse::[T](source.replace("in ", "")))

instance[T]{Parse[T]} Parse[Outer[T]]
  def parse(source: text, origin) = raise bad-text("never", source)

def read[T]{Parse[T], Decodable[T]}(source: text) -> array[Outer[T]] =
  parse::[array[Outer[T]]](source)

print(read::[Secs]('[{"inner": ["in 6s"]}]')[0].inner[0].item.total)""",
            "6\n",
        ),
        "an instance value may read slots of its type": (
            """\
instance def jobs: Parse[Job] = Parse(parse = fn(source: text, origin: ParseOrigin) =>
  raise bad-text("derived only", source))

print(jobs.parse('Job("2s", [], 1)').wait.total)""",
            "2\n",
        ),
        "an instance context reads slots": (
            """\
trait Reader[A]
  def read(source: text) -> A

record Box[T]
  item: T

instance[T]{Parse[T]} Reader[Box[T]]
  def read(source) = Box(item = parse::[T](source))

print(Reader::read::[Box[array[Secs]]]('["8s"]').item[0].total)
print(Reader::read::[Box[array[Secs]]]('["9s"]').item[0].total)""",
            "8\n9\n",
        ),
        "values made by one constructor value read by their own functions": (
            """\
record Node
  kids: array[Node]
  n: int

instance Show[Node]
  def show(self) = "N%{self.n}"

def reader(n: int) =
  fn(source: text, origin: ParseOrigin) -> Node => Node([], n)

let values = [reader(1), reader(2), reader(3)].map(Parse)
print(values.map(fn(value: Parse[Node]) => value.parse("x")))""",
            '["N1", "N2", "N3"]\n',
        ),
        "an explicit context of a recursive type is the one applied": (
            """\
record Box[T]
  items: array[Box[T]]
  v: T

instance box-parse[T]{Parse[T]}: Parse[Box[T]]
  def parse(source, origin) =
    if source.starts-with("{") => raise bad-text("derived only", source)
    else => Box([], parse::[T](source))

let mine: Parse[Secs] = Parse(parse = fn(source: text, origin: ParseOrigin) => Secs(99))
let given = box-parse::[Secs]::{mine}
print(given.parse("5s").v)
let read = given.parse('{"items": ["7s"], "v": "8s"}')
print(read.v)
print(read.items)""",
            '99s\n8s\n[Box(items = [], v = "7s")]\n',
        ),
        "value syntax slots are read in the order of the text": (
            """\
var log: array[text] = []

record Mark
  name: text

instance Parse[Mark]
  def parse(source: text, origin) =
    log.push(source)
    Mark(source)

record Pair
  first: Mark
  second: Mark

let _ = parse::[Pair]('Pair(second = "b", first = "a")')
let _ = parse::[Pair]('{"second": "d", "first": "c"}')
print(log)""",
            '["b", "a", "d", "c"]\n',
        ),
        "a reading whose building fails leaves nothing behind": (
            """\
record Box[T]
  item: T

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) = Box(parse::[T](source))

def deepest() -> text =
  try
    deepest()
  catch RecursionError => "%{parse::[array[Box[int]]]('["1"]')}"

print(deepest())
print(parse::[array[Box[int]]]('["2"]'))""",
            "[Box(item = 1)]\n[Box(item = 2)]\n",
        ),
    }
    _assert_printed(programs, capsys)


def test_any_notation_reads_back(capsys: pytest.CaptureFixture[str]) -> None:
    values = [
        "",
        'a "quoted" word',
        "it's",
        "one\nline\tand another",
        "%{not a hole}",
        "[1, 2], {3: 4}",
        "żółć 漢字 🎉",
    ]
    shared = """\
record Raw
  body: text

instance Show[Raw]
  def show(self) = self.body

instance Parse[Raw]
  def parse(source: text, origin) = Raw(body = source)

record Holder
  one: Raw
  many: array[Raw]
  keyed: dict[Raw, Raw]
"""
    bodies = [
        f"""\
let raw = Raw(body = parse::[text]({_literal(value)}))
let held = Holder(raw, [raw, raw], {{raw: raw}})
print(parse::[Holder](show(held)) == held)"""
        for value in values
    ]

    assert _run_all(bodies, capsys, shared) == dict.fromkeys(bodies, "true\n")


_BOXES = """\
record Box[T]
  item: T

instance[T]{Show[T]} Show[Box[T]]
  def show(self) = "@%{self.item}"

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) = Box(item = parse::[T](source.replace("@", "")))

"""


_MADE = """\
def made[T](value: T) -> Parse[T] = Parse(parse = fn(source: text, origin: ParseOrigin) => value)

def read-all[T]{Parse[T], Decodable[T]}(source: text) -> array[T] = parse::[array[T]](source)

record Box[T]
  item: T

def wrapped[T]{Parse[T]}() -> Parse[Box[T]] =
  Parse(parse = fn(source: text, origin: ParseOrigin) => Box(item = parse::[T](source)))

"""


def test_a_value_made_where_decodable_was_unknown_reads_a_slot(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rendered = {
        f"print({expression})": f"{value}\n"
        for expression, value in [
            ("read-all::[Secs]::{made(Secs(total = 1)), _}('[\"x\"]')", '["1s"]'),
            ('read-all::[Secs]::{made(Secs(total = 1)), _}("[Secs(3)]")', '["3s"]'),
            ("read-all::[Box[Secs]]::{wrapped::[Secs](), _}('[\"2s\"]')", '[Box(item = "2s")]'),
        ]
    }
    assert _run_all(rendered, capsys, _MADE) == rendered


def test_a_context_may_refer_back_to_the_value_being_completed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies = [
        f"""\
record Box[T]
  {field}

instance[T]{{Parse[T]}} Parse[Box[T]]
  def parse(source: text, origin) =
    let _ = parse::[T](source)
    raise bad-text("never", source)

record Leaf
  inner: Box[Leaf]
  wait: array[Secs]

instance Parse[Leaf]
  def parse(source: text, origin) = raise bad-text("never", source)

let read = try-parse::[Box[Leaf]]('Box({item})')
print(read is Ok)"""
        for field, item in (("items: array[T]", "[]"), ("count: int", "1"))
    ]

    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "true\n")


def test_a_refused_text_reports_why_at_its_path(capsys: pytest.CaptureFixture[str]) -> None:
    refused = {
        f"""\
case try-parse::[{target}]({_literal(source)}) of
  | Err(error) => print(error.message)
  | Ok(_) => print("read")""": fragments
        for target, source, fragments in [
            ("array[Secs]", '["5s", "x"]', ["no unit", "$[1]"]),
            ("array[Secs]", '["x", "5s"]', ["no unit", "$[0]"]),
            ("Job", 'Job("1s", ["#a", "b"], 1)', ["no mark", "$.tags[1]"]),
            ("dict[Secs, int]", '{"q": 2}', ["no unit"]),
            ("dict[Secs, int]", '[{"key": "q", "value": 2}]', ["no unit", "$[0].key"]),
            ("array[Step]", '[{"$case": "Sleep", "length": "q"}]', ["no unit"]),
            (
                "array[Option[Step]]",
                '[{"$case": "Some", "value": {"$case": "Sleep", "length": "q"}}]',
                ["no unit"],
            ),
        ]
    }

    printed = _run_all(refused, capsys)

    for body, fragments in refused.items():
        assert all(fragment in printed[body] for fragment in fragments), (body, printed[body])


def test_no_slot_is_read_where_no_form_of_the_text_is_chosen(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sources = ('["#a", 3]', '{"a": "#a"}', '["#a"')
    bodies = [
        f"""\
case try-parse::[array[Tag]]({_literal(source)}) of
  | Err(error) => print(error.message)
  | Ok(_) => print("read")
print(readings)"""
        for source in sources
    ]

    for body, printed in _run_all(bodies, capsys).items():
        message, readings = printed.splitlines()
        assert readings == "0", body
        assert "$[0]" not in message, body


def test_a_cyclic_value_read_at_a_slot_is_a_failed_reading(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Loop
  var next: array[Loop]

instance Parse[Loop]
  def parse(source: text, origin) =
    let loop = Loop(next = [])
    loop.next.push(loop)
    loop

print(try-parse::[array[Loop]]('["x"]') is Err)
print((parse::[array[Loop]]('["x"]') as? json) is None)"""

    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _HEADER + body + "\n")

    assert not result.ok
    assert capsys.readouterr().out == "true\n"
    assert result.error is not None and result.error.type_name == "ValueParseError"


def test_an_effect_refused_at_a_slot_is_not_a_failed_reading(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Gate
  open: bool

instance Parse[Gate]
  def parse(source: text, origin) = raise BlockedEffectError(message = "blocked")

print(try-parse::[array[Gate]]('["x"]'))"""

    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _HEADER + body + "\n")

    assert result.error is not None and result.error.type_name == "BlockedEffectError"


@pytest.mark.parametrize(
    "target", ["array[Box[int]]", "Box[int]", "dict[text, Pair]", "array[array[Box[int]]]"]
)
def test_a_component_whose_instance_does_not_apply_is_not_derived(target: str) -> None:
    source = f"""\
trait Named[A]
  def name() -> text

record Box[T]
  item: T

instance[T]{{Named[T]}} Parse[Box[T]]
  def parse(source: text, origin) = raise BlockedEffectError(message = "never")

record Pair
  box: Box[int]

let _ = parse::[{target}]("x")
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "Named[int]" in diagnostic.message


def _clique(size: int) -> str:
    """*size* mutually recursive records, each with its own ``parse``."""
    return "".join(
        f"record N{i}\n"
        + "".join(f"  f{j}: array[N{j}]\n" for j in range(size))
        + f"instance Parse[N{i}]\n  def parse(source: text, origin) = parse::[N{i}](source)\n"
        for i in range(size)
    )


def _ladder(size: int) -> str:
    """*size* records, each holding the next two, the last one's with its own ``show``."""
    return "".join(
        f"record N{i}\n"
        + "".join(f"  f{j}: array[N{j}]\n" for j in (i + 1, i + 2) if j < size)
        + "  plain: int\n"
        + f'instance Show[N{i}]\n  def show(self) = "n"\n'
        for i in range(size)
    )


def _ir_size(declarations: str, root: str) -> int:
    """How many IR nodes reading an array of *root* takes."""
    source = f'{declarations}\nlet _ = parse::[array[{root}]]("[]")\n()\n'
    checked = resolve_and_check_inline_entry(source)
    program = lower_compiled_module(compile_checked_module(checked), source_text=source)
    return sum(1 for _ in _nodes(_lowered(program)))


@pytest.mark.parametrize("shape", [_clique, _ladder])
def test_the_ir_of_a_reading_grows_with_the_types_it_reaches(
    shape: Callable[[int], str],
) -> None:
    # Six more types, each with at most as many fields as there are types.
    assert _ir_size(shape(12), "N0") < 4 * _ir_size(shape(6), "N0")


def _shown(name: str) -> str:
    return f'instance Show[{name}]\n  def show(self) = "{name}"\n'


def _shared_chain(size: int) -> str:
    """*size* types with their own ``Show`` over one chain of *size* plain records."""
    chain = "".join(f"record P{i}\n  next: array[P{i + 1}]\n" for i in range(size))
    custom = "".join(f"record C{i}\n  chain: P0\n{_shown(f'C{i}')}" for i in range(size))
    hub = "record Hub\n" + "".join(f"  c{i}: array[C{i}]\n" for i in range(size))
    return f"{chain}record P{size}\n  value: int\n{custom}{hub}"


def _star(size: int) -> str:
    """A hub of *size* types with their own ``Show``, each holding the hub."""
    custom = "".join(f"record C{i}\n  hub: array[Hub]\n{_shown(f'C{i}')}" for i in range(size))
    hub = "record Hub\n" + "".join(f"  c{i}: array[C{i}]\n" for i in range(size))
    return f"{custom}{hub}"


@pytest.mark.parametrize("shape", [_shared_chain, _star])
def test_the_ir_of_a_reading_is_linear_in_types_and_the_references_between_them(
    shape: Callable[[int], str],
) -> None:
    # Four times the types: linear growth at most quadruples, quadratic grows sixteenfold.
    assert _ir_size(shape(20), "Hub") < 6 * _ir_size(shape(5), "Hub")


_LIBRARY = """\
record Node
  children: array[Node]

instance Parse[Node]
  def parse(source: text, origin) =
    if source == "leaf" => Node(children = [])
    else => raise BlockedEffectError(message = "no leaf")

def closed() -> array[Node] = parse::[array[Node]]('["leaf", Node(["leaf"])]')

def given[T]{Parse[T], Decodable[T]}(source: text) -> array[T] = parse::[array[T]](source)

def open() -> int = given::[Node]('["leaf"]').size()
"""


def test_a_library_reads_recursive_values_cold_and_from_the_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "nodes.agl").write_text(_LIBRARY)
    source = """\
import nodes
print(nodes::closed().size())
print(nodes::open())"""

    for _ in range(2):
        clear_parsed_module_cache()
        clear_retained_artifacts()
        runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        result = run_inline_code(runtime, source, roots=agl_roots(tmp_path))
        assert result.ok, (result.error, result.diagnostics)
        assert capsys.readouterr().out == "2\n1\n"


def test_an_instance_used_twice_by_every_level_is_built_once() -> None:
    def size(depth: int) -> int:
        target = "Box[" * depth + "int" + "]" * depth
        traits = "".join(
            f"trait {name}[A]\n  def {name.lower()}() -> text\n"
            for name in ("Left", "Right", "Top")
        )
        instances = "".join(
            f'instance {name}[int]\n  def {name.lower()}() = "int"\n'
            f'instance[T]{{{needs}}} {name}[Box[T]]\n  def {name.lower()}() = "box"\n'
            for name, needs in (
                ("Left", "Top[T]"),
                ("Right", "Top[T]"),
                ("Top", "Left[T], Right[T]"),
            )
        )
        source = (
            f"record Box[T]\n  item: T\n{traits}{instances}"
            f"def describe[T]{{Top[T]}}() -> text = Top::top::[T]()\n"
            f"let _ = describe::[{target}]()\n()\n"
        )
        checked = resolve_and_check_inline_entry(source)
        program = lower_compiled_module(compile_checked_module(checked), source_text=source)
        return sum(1 for _ in _nodes(_lowered(program)))

    assert size(16) < 4 * size(8)


def test_a_made_value_does_not_derive_a_component_whose_instance_does_not_apply() -> None:
    source = """\
trait Named[A]
  def name() -> text

record Box[T]
  item: T

instance[T]{Named[T]} Parse[Box[T]]
  def parse(source: text, origin) = raise BlockedEffectError(message = "never")

record Pair
  box: Box[int]

def read() -> Parse[Pair] = Parse(parse = fn(s: text, o: ParseOrigin) => Pair(box = Box(item = 1)))
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _HEADER + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "Named[int]" in diagnostic.message


def test_a_parse_entry_must_be_in_the_program() -> None:
    source = """\
record Node
  children: array[Node]

instance Parse[Node]
  def parse(source: text, origin) = Node([])

let _ = parse::[Node]("x")
()
"""
    checked = resolve_and_check_inline_entry(source)
    program = lower_compiled_module(compile_checked_module(checked), source_text=source)
    validate_ir(program)

    with pytest.raises(InvalidIrError):
        validate_ir(replace(program, parse_definitions={}))
    symbol = next(iter(program.parse_definitions))
    with pytest.raises(InvalidIrError):
        validate_ir(
            replace(program, symbols={k: v for k, v in program.symbols.items() if k != symbol})
        )
    # A module already validated is not walked again.
    validate_ir(program, validated_modules=frozenset(program.modules))


def test_a_parse_scope_must_name_symbols_of_the_program() -> None:
    source = """\
def read[T]{Parse[T], Decodable[T]}(s: text) -> array[T] = parse(s)

let _ = read::[int]("[1]")
()
"""
    checked = resolve_and_check_inline_entry(source)
    program = lower_compiled_module(compile_checked_module(checked), source_text=source)
    validate_ir(program)
    unknown = SymbolId(max(symbol.value for symbol in program.symbols) + 1)

    def reading_unknown(node: object) -> object:
        if isinstance(node, IrParseScope):
            return replace(node, captures=(unknown,))
        if isinstance(node, tuple):
            return tuple(map(reading_unknown, node))
        if not is_dataclass(node) or isinstance(node, type):
            return node
        changes = {f.name: reading_unknown(getattr(node, f.name)) for f in fields(node) if f.init}
        return replace(node, **changes)

    functions = {k: reading_unknown(v) for k, v in program.functions.items()}
    with pytest.raises(InvalidIrError, match="IrParseScope"):
        validate_ir(replace(program, functions=functions))


def test_a_context_reading_through_a_given_is_built_where_the_given_is(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Box[T]
  item: T

@opaque
record Phantom[T]
  total: int

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source: text, origin) = Box(item = parse::[T](source))

instance[T]{Parse[T]} Parse[Phantom[T]]
  def parse(source: text, origin) =
    let secs = parse::[T](source)
    raise bad-text("read %{secs}", source)

def read[T]{Parse[T]}(source: text) -> text =
  case try-parse::[Phantom[Box[T]]](source) of
    | Err(error) => error.message
    | Ok(_) => "built"

print(read::[Secs]("4s"))"""

    assert "read " in _run(body, capsys)


@pytest.mark.parametrize("deep", [True, False])
def test_a_program_with_parse_groups_validates(deep: bool) -> None:
    source = """\
import std/value

record Mark
  value: int

instance Show[Mark]
  def show(self) = "mark"

print([Mark(1)])

record Node
  children: array[Node]

instance Parse[Node]
  def parse(source: text, origin) = Node([])

def read[T]{Parse[T], Decodable[T]}() -> array[T] = parse::[array[T]]("[]")

let _ = parse::[Node]("x")
let _ = read::[Node]()
let _: Parse[Node] = Parse(parse = fn(source: text, origin: std/value::ParseOrigin) => Node([]))
()
"""
    checked = resolve_and_check_inline_entry(source)
    program = lower_compiled_module(compile_checked_module(checked), source_text=source)

    validate_ir(program, deep=deep)


# Aliases with their own notation, beside the types they stand for.
_ALIASES = """\
type temperature = decimal

instance Show[temperature]
  def show(self) = "%{self as decimal}°C"

instance Parse[temperature]
  def parse(source, origin) = source.replace("°C", "") as decimal

type issue = int

instance Show[issue]
  def show(self) = "#%{self as int}"

instance Parse[issue]
  def parse(source, origin) = source.replace("#", "") as int

type bug = issue

instance Show[bug]
  def show(self) = "bug-%{self as int}"

instance Parse[bug]
  def parse(source, origin) = source.replace("bug-", "") as int

type ticket = issue

record Reading
  room: text
  value: temperature
  bare: decimal

record Box[T]
  value: T

enum Sample
  | taken(value: temperature)
  | missing
"""


def test_parse_reads_back_what_show_renders_at_aliases(
    capsys: pytest.CaptureFixture[str],
) -> None:
    values = [
        ("temperature", "21"),
        ("array[temperature]", "[21, 2.5]"),
        ("array[array[temperature]]", "[[21], []]"),
        ("dict[text, temperature]", '{"a": 21}'),
        ("dict[temperature, temperature]", "{21: 22}"),
        ("Reading", 'Reading("kitchen", 21, 3)'),
        ("Box[temperature]", "Box(21)"),
        ("array[Sample]", "[taken(21), missing]"),
        ("Option[temperature]", "Some(21)"),
        ("array[Option[Reading]]", '[Some(Reading("kitchen", 21, 3)), None]'),
        ("array[issue]", "[1, 2]"),
        ("array[Option[bug]]", "[Some(3), None]"),
        ("dict[bug, issue]", "{3: 4}"),
        ("array[ticket]", "[5]"),
        ("Box[array[Box[bug]]]", "Box([Box(6)])"),
    ]
    bodies = [_read_back("", target, value) for target, value in values]

    assert _run_all(bodies, capsys, _ALIASES) == dict.fromkeys(bodies, "true\n")


def test_each_alias_reads_in_its_own_notation(capsys: pytest.CaptureFixture[str]) -> None:
    body = f"""\
{_ALIASES}
record Numbers
  plain: int
  reported: issue
  found: bug
  filed: ticket
  boxed: array[Box[issue]]
  found-boxed: array[Box[bug]]

let numbers = Numbers(1, 2, 3, 4, [Box(5)], [Box(6)])
print(show(numbers))
print(parse::[Numbers](show(numbers)) == numbers)
print(try-parse::[array[issue]]('["bug-1"]') is Err)
print(try-parse::[array[int]]('["#1"]') is Err)"""

    rendered = (
        'Numbers(plain = 1, reported = "#2", found = "bug-3", filed = "#4", '
        'boxed = [Box(value = "#5")], found-boxed = [Box(value = "bug-6")])'
    )
    assert _run(body, capsys) == f"{rendered}\ntrue\ntrue\ntrue\n"


def test_a_reader_infers_what_the_instance_of_a_component_needs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    readers = [
        "def read[T]{Decodable[T], Parse[T]}(s: text) -> array[Box[T]] =\n"
        "  parse::[array[Box[T]]](s)",
        "def make[T]{Decodable[T], Parse[T]}(s: text) -> array[Box[T]] =\n"
        "  parse::[array[Box[T]]](s)\n"
        "def read[T]{Decodable[T], Parse[T]}(s: text) -> array[Box[T]] =\n"
        "  let through = fn (given: text) => make::[T](given)\n"
        "  through(s)",
        "def read[T]{Decodable[T], Parse[T]}(s: text, again: bool = true) -> array[Box[T]] =\n"
        "  if again => other::[T](s) else => parse::[array[Box[T]]](s)\n"
        "def other[T]{Decodable[T], Parse[T]}(s: text) -> array[Box[T]] =\n"
        "  read::[T](s, again = false)",
    ]
    shared = """\
record Box[T]
  value: T

instance[T]{Show[T]} Show[Box[T]]
  def show(self) = "box %{self.value}"

instance[T]{Show[T], Decodable[T], Parse[T]} Parse[Box[T]]
  def parse(source, origin) = Box(parse::[T](source.replace("box ", "")))

"""
    bodies = [
        f"""\
{reader}

let values = read::[Secs]('["box 1s"]')
print(values)
print(read::[int](show(read::[int]('["box 2"]'))))"""
        for reader in readers
    ]

    printed = '["box 1s"]\n["box 2"]\n'
    assert _run_all(bodies, capsys, shared) == dict.fromkeys(bodies, printed)


def test_instances_of_mutually_recursive_types_may_each_be_made_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    values = [
        "Parse(parse = fn(source: text, origin: ParseOrigin) => {type}([]))",
        "Parse(parse = read-{name})",
    ]
    declarations = "".join(
        f"record {typ}\n  others: array[{other}]\n" for typ, other in (("A", "B"), ("B", "A"))
    )
    functions = "".join(
        f"def read-{name.lower()}(source: text, origin: ParseOrigin) -> {name} = {name}([])\n"
        for name in ("A", "B")
    )
    bodies = []
    for value in values:
        instances = "".join(
            f"instance def {name.lower()}-parse: Parse[{name}] = "
            f"{value.format(type=name, name=name.lower())}\n"
            for name in ("A", "B")
        )
        bodies.append(
            f"""\
{declarations}{functions}{instances}
print(parse::[A]("x"))
print(parse::[B]("y"))"""
        )

    printed = "A(others = [])\nB(others = [])\n"
    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, printed)


def test_made_instances_of_types_of_modules_importing_each_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, other in (("first", "second"), ("second", "first")):
        typ, peer = name.title(), other.title()
        (tmp_path / f"{name}.agl").write_text(
            f"import std/value::ParseOrigin\nimport {other}::*\n"
            f"record {typ}\n  others: array[{peer}]\n"
            f"def read-{name}(source: text, origin: ParseOrigin) -> {typ} = {typ}([])\n"
            f"instance def {name}-parse: Parse[{typ}] = Parse(parse = read-{name})\n"
        )
    source = 'import first::*\nimport second::*\nprint(parse::[First]("x"))\n'

    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source, roots=agl_roots(tmp_path))

    assert result.ok, result.error
    assert capsys.readouterr().out == "First(others = [])\n"


def test_no_slot_is_read_in_json_with_an_unknown_field(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies = [
        f"""\
print(try-parse::[{target}]({_literal(source)}) is Err)
print(readings)"""
        for target, source in [
            ("Job", '{"wait": "5s", "tags": ["#a", "zz"], "limit": 1, "more": 1}'),
            ("array[Step]", '[{"$case": "Label", "tag": "#a", "count": 1, "more": 1}]'),
        ]
    ]

    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "true\n0\n")


def test_a_cyclic_value_at_a_slot_gives_way_to_the_derived_reading(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Loop
  var next: array[Loop]

instance Show[Loop]
  def show(self) = "loop"

instance Parse[Loop]
  def parse(source: text, origin) =
    let loop = Loop(next = [])
    loop.next.push(loop)
    loop

let read = parse::[array[Loop]]('["Loop([])"]')
print(read[0].next.size())
print(try-parse::[array[Loop]]('["x"]'))"""

    out = _run(body, capsys)

    assert out.startswith("0\n")
    assert "cyclic" in out
    assert "$[0]" in out
    assert "Loop" in out


def test_an_unmet_instance_names_the_type_its_path_belongs_to() -> None:
    source = """\
trait Named[A]
  def name() -> text

record Bad[T]
  item: T

instance[T]{Named[T]} Parse[Bad[T]]
  def parse(source: text, origin) = raise BlockedEffectError(message = "never")

record Holder[T]
  bad: Bad[T]

record Wrap[T, U]
  value: T
  other: U

instance[T, U]{Parse[Holder[T]]} Parse[Wrap[T, U]]
  def parse(source: text, origin) = raise BlockedEffectError(message = "never")

let _ = parse::[array[Wrap[int, int]]]("[]")
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "'$.bad' of 'Holder[int]'" in diagnostic.message


_PAIRS = """\
record Pair[A, B]
  first: A
  second: B
"""


def test_programs_read_growing_and_shared_types(capsys: pytest.CaptureFixture[str]) -> None:
    programs = {
        "a custom show of one of two type arguments applies": (
            f"{_PAIRS}print(Pair(Secs(1), 2))",
            'Pair(first = "1s", second = 2)\n',
        ),
        "a named instance referred to reads what its context reads": (
            """\
record Pair[T]
  left: T
  right: T

instance def pair-parse[T]{Parse[T]}: Parse[Pair[T]] = Parse(parse = fn(s: text, o: ParseOrigin) =>
  Pair(left = parse::[T](s), right = parse::[T](s)))

let reader = pair-parse::[Secs]
print(reader.parse("3s", ParseOrigin::Program))""",
            'Pair(left = "3s", right = "3s")\n',
        ),
        "a given parse reads the strings within a container": (
            f"""{_PARITY}
print(through::[array[Secs]]('[["5s"]]'))""",
            "true\n",
        ),
        "a generic target with no derived reading is read by its instance": (
            """\
record Box[T]
  value: T

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source, origin) = Box(value = parse::[T](source))

def read[T]{Decodable[T], Parse[T]}(source: text) -> Box[T] = parse::[Box[T]](source)

let _ = read::[unit]("()")
print("read")""",
            "read\n",
        ),
        "an instance on a type a growing one cannot hold does not refuse it": (
            _ALIASED_ROOT
            + (
                """\
record Money[T]
  cur: text

type Cash[T] = Money[Same[T]]

instance[T] Parse[Cash[T]]
  def parse(source, origin) = Money(source)

record Grow[T]
  v: T
  n: array[Grow[Same[T]]]

let read = parse::[Grow[int]]('{"v": 1, "n": [{"v": 2, "n": []}]}')
print(read.n[0].v)"""
            ),
            "2\n",
        ),
        "instances needing the same reader share its evidence": (
            """\
trait Reader[A]
  def read(source: text) -> A

record Box[T]
  value: T

instance reader[T]{Parse[T]}: Reader[Box[T]]
  def read(source) = Box(parse::[T](source))

record Two[A, B]
  value: A

instance two[A, B]{Reader[Box[A]]}: Parse[Two[A, B]]
  def parse(source, origin) = Two(read::[Box[A]](source).value)

record Both
  one: Two[Secs, int]
  two: Two[Secs, text]

let both = parse::[Both]('Both("1s", "2s")')
print(both.one.value.total + both.two.value.total)""",
            "3\n",
        ),
        "a growing type may reach instances whose context does not grow": (
            """\
record Box[T]
  value: T

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source, origin) = Box(parse::[T](source))

record Plain[T]
  name: text

instance[T] Parse[Plain[T]]
  def parse(source, origin) = Plain(source)

record Grow[T]
  inner: array[Grow[array[T]]]
  boxed: Box[int]
  plain: Plain[T]

print(parse::[Grow[bool]]('Grow([Grow([], "2", "b")], "1", "a")').inner[0].boxed.value)""",
            "2\n",
        ),
        "nested parse keeps shared values": (
            """\
record Box
  items: array[int]

let shared = [1]
instance Parse[Box]
  def parse(source: text, origin) = Box(items = shared)

let result = parse::[array[Box]]('["first", "second"]')
result[0].items.push(2)
print(result[1].items.size())
print(shared.size())""",
            "2\n2\n",
        ),
    }
    _assert_printed(programs, capsys)


def _run_source(workdir: Path, source: str) -> bool:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    return run_inline_code(runtime, source, roots=agl_roots(workdir)).ok


def test_show_evidence_captured_by_a_function_crosses_to_a_forked_process(
    tmp_path: Path,
) -> None:
    source = f"""\
import std/ps

record Mark
  value: int

instance Show[Mark]
  def show(self) = "m%{{self.value}}"

{_PAIRS}
record Holder[T]
  value: T

instance[T]{{Show[T]}} Show[Holder[T]]
  def show(self) =
    let shown = fn() => "%{{self.value}}"
    ps::wait(ps::fork(shown))

print(Holder(Pair(Mark(1), 2)))"""
    # Forking needs a process without other threads.
    run = run_callable(_run_source, tmp_path, {"source": source})

    assert run.value
    assert run.stdout == 'Pair(first = "m1", second = 2)\n'


def test_readings_captured_by_a_function_cross_to_a_forked_process(tmp_path: Path) -> None:
    source = """\
import std/ps

record Leaf
  value: int

instance Parse[Leaf]
  def parse(source: text, origin) = Leaf(parse::[int](source.replace("*", "")))

record Tree[T]
  item: T
  subtrees: array[Tree[T]]

def later[T]{Parse[T], Decodable[T]}(source: text) -> int =
  let read = fn() => parse::[array[Tree[T]]](source)
  ps::wait(ps::fork(fn() => read().size()))

print(later::[Leaf]('[{"item": "1*", "subtrees": [{"item": "2*", "subtrees": []}]}]'))"""
    # Forking needs a process without other threads.
    run = run_callable(_run_source, tmp_path, {"source": source})

    assert run.value
    assert run.stdout == "1\n"


def test_text_kept_after_a_nested_parse_refusal_crosses_from_a_child(tmp_path: Path) -> None:
    source = """\
import std/ps
import std/value::ParseOrigin

exception Refusal extends Exception

def refusing(source: text, origin: ParseOrigin) -> text = raise Refusal(message = "use plain text")

def read[T]{Parse[T], Decodable[T]}(source: text) -> array[T] = parse::[array[T]](source)

let child = ps::fork(fn() => read::[text]::{Parse(parse = refusing), _}('["plain text"]'))
print(ps::wait(child)[0])
"""

    run = run_callable(_run_source, tmp_path, {"source": source})

    assert run.value
    assert run.stdout == "plain text\n"


def test_a_type_nesting_itself_at_growing_arguments_is_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    nested = {
        "Nest": "record Nest[T]\n  inner: array[Nest[array[T]]]\n  wait: Secs\n",
        "Other": "record Nest[T]\n  inner: array[Other[array[T]]]\n  wait: Secs\n\n"
        "record Other[T]\n  inner: array[Nest[T]]\n  wait: Secs\n",
    }
    bodies = [
        declarations + f"print(parse::[Nest[int]]({_literal(f'Nest([{second}([], "2s")], "1s")')}))"
        for second, declarations in nested.items()
    ]
    for body, out in _run_all(bodies, capsys).items():
        assert 'wait = "1s"' in out and 'wait = "2s"' in out, body


def test_an_instance_value_may_ask_for_the_reading_of_its_type(
    capsys: pytest.CaptureFixture[str],
) -> None:
    declared = [
        """\
record Node
  inner: array[Node]
  n: int

def via[T]{Parse[T]}(source: text, origin: ParseOrigin) -> Node = Node([], 7)

instance def node-parse: Parse[Node] = Parse(parse = via::[array[Node]])
""",
        """\
record Node
  inner: array[Other]
  n: int

record Other
  inner: array[Node]

def via[T]{Parse[T]}(source: text, origin: ParseOrigin) -> Node = Node([], 7)

instance def node-parse: Parse[Node] = Parse(parse = via::[Other])
""",
    ]
    bodies = [f'{declarations}print(parse::[Node]("x").n)' for declarations in declared]
    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "7\n")


def test_a_string_where_the_type_reads_no_text_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    targets = ("array[Job]", "array[array[Secs]]", "array[dict[text, Secs]]")
    bodies = [
        f"""let read = try-parse::[{target}]('["x"]')
print(read is Err)"""
        for target in targets
    ]
    assert _run_all(bodies, capsys) == dict.fromkeys(bodies, "true\n")


_PARITY = """\
record Point
  x: int

enum Color
  | Red
  | Blue

record Shown
  x: int

instance Show[Shown]
  def show(self) = "<%{self.x}>"

def read[T]{Decodable[T], Parse[T]}(source: text) -> bool =
  try-parse::[array[T]](source) is Ok

def through[T]{Decodable[T], Parse[T]}(source: text) -> bool = read::[T](source)
"""


def test_a_given_parse_reads_nested_strings_as_the_type_does(
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = {}
    for target, quoted, readable in [
        ("int", "5", False),
        ("bool", "true", False),
        ("text", "a", True),
        ("Point", "Point(x = 1)", False),
        ("Color", "Color::Red", False),
        ("array[Secs]", "[5s]", False),
        ("Secs", "5s", True),
        ("Shown", "Shown(x = 1)", True),
    ]:
        source = _literal(f'["{quoted}"]')
        body = f"""\
print(try-parse::[array[{target}]]({source}) is Ok)
print(read::[{target}]({source}))
print(through::[{target}]({source}))"""
        expected[body] = f"{str(readable).lower()}\n" * 3
    assert _run_all(expected, capsys, _PARITY) == expected


# ``Grow`` and ``Turn`` nest each other at ever larger arguments, which their values hold
# nothing of.
_GROWING = """\
trait Marker[A]
  def mark() -> text

instance Marker[int]
  def mark() = "int"

instance Marker[unit]
  def mark() = "unit"

record Box[T]
  value: T
"""


@pytest.mark.parametrize(
    "source",
    [
        """\
record Turn[T]
  back: array[Grow[array[T]]]

record Grow[T]
  inner: array[Turn[array[T]]]

instance[T]{Marker[T]} Parse[Turn[T]]
  def parse(source, origin) = Turn([])

let _ = parse::[Grow[int]]("x")
""",
        """\
record Turn[T]
  back: array[Grow[array[T]]]

record Grow[T]
  inner: array[Turn[array[T]]]

instance[T]{Parse[T]} Parse[Turn[T]]
  def parse(source, origin) = Turn([])

let _ = parse::[array[Turn[array[int]]]]("x")
""",
        """\
record Grow[T]
  inner: array[Box[Grow[array[T]]]]

instance[T]{Parse[T]} Parse[Box[T]]
  def parse(source, origin) = Box(parse::[T](source))

let _ = parse::[Grow[int]]("x")
""",
        """\
record Grow[T]
  inner: array[Grow[array[T]]]

instance[T]{Marker[T]} Parse[Grow[T]]
  def parse(source, origin) = Grow([])

program def main(value: Grow[int]) -> unit = ()
""",
        """\
record Grow[T]
  inner: array[Grow[array[T]]]

instance[T] Parse[Grow[T]]
  def parse(source, origin) =
    let none: array[T] = []
    print(show(none))
    Grow([])

let _ = parse::[array[Grow[int]]]("x")
""",
        """\
record Grow[T]
  inner: array[Grow[array[T]]]

instance[T] Parse[Grow[T]]
  def parse(source, origin) =
    print([1] as? array[T])
    Grow([])

program def main(value: Grow[int]) -> unit = ()
""",
    ],
    ids=[
        "other_context",
        "own_context",
        "within_a_container",
        "parameter",
        "needs_show",
        "needs_type",
    ],
)
def test_a_growing_type_needing_an_instance_context_for_every_argument_is_refused(
    source: str,
) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _GROWING + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "unboundedly" in diagnostic.message
    assert "unit" not in diagnostic.message


_ALIASED_ROOT = """\
record Plain[T]
  tag: text

type AG[T] = Plain[T]

instance[T] Parse[Plain[T]]
  def parse(source, origin) = Plain("base " ++ source)

instance[T] Parse[AG[T]]
  def parse(source, origin) = Plain("AG " ++ source)

record Ph[T]
  p: text

type Same[T] = T

"""


def test_a_growing_type_keeps_the_aliases_that_do_not_grow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies = [
        """\
record Grow[T, U]
  v: T
  n: array[Grow[U, Ph[T]]]

let read = parse::[Grow[int, AG[int]]]('{"v": 1, "n": [{"v": "b", "n": []}]}')
print(read.n[0].v.tag)""",
        """\
record Grow[T]
  v: T
  n: array[Grow[Same[T]]]

let read = parse::[Grow[AG[int]]]('{"v": "a", "n": [{"v": "b", "n": []}]}')
print(read.n[0].v.tag)""",
    ]
    assert _run_all(bodies, capsys, _ALIASED_ROOT) == dict.fromkeys(bodies, "AG b\n")


@pytest.mark.parametrize(
    "source",
    [
        """\
record Grow[T]
  v: T
  n: array[Grow[AG[T]]]

let _ = parse::[Grow[Plain[int]]]("x")
""",
        """\
type Again[T] = AG[T]

record Grow[T]
  v: T
  n: array[Grow[Again[T]]]

let _ = parse::[Grow[Plain[int]]]("x")
""",
        """\
record Turn[T]
  tag: T

type BT[T] = Turn[Same[T]]

instance[T] Parse[BT[T]]
  def parse(source, origin) = raise ValueParseError(
    message = "", source-type = "", target-type = "", raw = source)

record Grow[T]
  v: array[BT[T]]
  n: array[Grow[Same[T]]]

let _ = parse::[Grow[int]]("x")
""",
        """\
record Turn[T]
  tag: text

type AT = Turn[unit]

instance Parse[AT]
  def parse(source, origin) = Turn(source)

record Grow[A]
  v: A
  n: array[Grow[Turn[A]]]

let _ = parse::[Grow[AT]]("x")
""",
    ],
    ids=["dropped_alias", "dropped_through_an_alias", "dropped_within_a_head", "erased_argument"],
)
def test_a_growing_type_whose_instance_depends_on_what_grows_is_refused(source: str) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _ALIASED_ROOT + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "unboundedly" in diagnostic.message


_BELOW_AN_ALIAS = """\
record Two[A]
  s: text

record Grow[T, U]
  v: T
  n: array[Grow[U, Ph[T]]]

"""


@pytest.mark.parametrize(
    ("alias", "instance", "root"),
    [
        (
            "Row = Two[Ph[int]]",
            "[T] Parse[Two[T]]\n  def parse(source, origin) = Two(source)",
            "Row",
        ),
        ("Row = array[Ph[int]]", "", "Row"),
        ("Row = Option[Ph[int]]", "", "Row"),
        ("Row[T] = array[Ph[T]]", "", "Row[int]"),
    ],
    ids=["record", "array", "enum", "generic_alias"],
)
@pytest.mark.parametrize("trait", ["Parse", "Show"])
def test_an_erasure_below_an_alias_an_instance_is_written_through_is_refused(
    alias: str, instance: str, root: str, trait: str
) -> None:
    head = "[T] Parse[Row[T]]" if "[T] =" in alias else " Parse[Row]"
    body = "  def parse(source, origin) = raise ValueParseError(\n"
    body += '    message = "", source-type = "", target-type = "", raw = source)'
    if trait == "Show":
        head, body = head.replace("Parse", "Show"), '  def show(self) = "row"'
    declared = f"type {alias}\n\n" + (f"instance{instance}\n\n" if instance else "")
    declared += f"instance{head}\n{body}\n\n"
    source = declared + f'let _ = parse::[Grow[int, {root}]]("x")\n'
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _ALIASED_ROOT + _BELOW_AN_ALIAS + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "unboundedly" in diagnostic.message


@pytest.mark.parametrize(
    "source",
    [
        # Beside an instance whose head the component does not match.
        """\
record Turn[T]
  back: array[Grow[array[T]]]

record Grow[T]
  inner: array[Turn[array[T]]]

type BT[T] = Turn[Box[T]]

instance[T]{Marker[T]} Parse[BT[T]]
  def parse(source, origin) = Turn([])

instance[T]{Marker[T]} Parse[Turn[T]]
  def parse(source, origin) = Turn([])

let _ = parse::[Grow[int]]("x")
""",
        # A growing host parameter whose reading needs evidence without end.
        """\
record Oth[T]
  item: T

record Deep[A]
  t: Oth[A]
  n: Option[Deep[array[A]]]

instance[T]{Complete[T]} Show[Oth[T]]
  def show(self) = "o"

record Holder[T]
  v: int

instance holding[T]{Show[T]}: Parse[Holder[T]]
  def parse(source, origin) = Holder(1)

program def main(value: array[Holder[Deep[int]]]) -> unit = ()
""",
        # An instance whose body casts to its parameter's type.
        """\
record Deeper[T]
  tag: text
  inner: array[Deeper[array[T]]] = []

instance[T] Parse[Deeper[T]]
  def parse(source, origin) =
    let none: Option[int] = None
    let cast = none as Option[T]
    Deeper(source)

let _ = parse::[array[Deeper[int]]]("x")
""",
        # The same, through a helper function.
        """\
record Deeper[T]
  tag: text
  inner: array[Deeper[array[T]]] = []

def absent[T]() -> Option[T] =
  let none: Option[int] = None
  none as Option[T]

instance[T] Parse[Deeper[T]]
  def parse(source, origin) =
    let cast: Option[T] = absent()
    Deeper(source)

let _ = parse::[array[Deeper[int]]]("x")
""",
    ],
    ids=[
        "beside_an_unmatched_instance",
        "host_parameter_needing_show",
        "cast_to_a_growing_parameter",
        "cast_in_a_helper",
    ],
)
def test_a_reading_needing_evidence_without_end_is_refused(source: str) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _GROWING + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "unboundedly" in diagnostic.message


def test_an_impossible_reading_is_reported_beside_inferred_constraints() -> None:
    source = """\
record Grow[T]
  inner: array[Grow[array[T]]]

instance[T]{Marker[T]} Parse[Grow[T]]
  def parse(source, origin) = Grow([])

def read[T]{Decodable[T]}(source: text) -> array[Grow[T]] = parse(source)

let _ = read::[int]("x")
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _GROWING + source)

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "Marker[T]" in diagnostic.message


def test_a_type_with_no_json_form_at_the_actual_arguments_is_a_failed_reading(
    capsys: pytest.CaptureFixture[str],
) -> None:
    shared = """\
record Pair[X]
  one: X
  waits: array[duration]

record Custom[X]
  held: X

instance[X]{Parse[X]} Parse[Custom[X]]
  def parse(source: text, origin) = Custom(held = parse::[X](source))
"""
    bodies = [
        f"""\
def read[T]{{{constraints}}}(s: text) = try-parse::[{target}](s)
def load[T]{{{constraints}}}(s: text) -> {target} = parse(s)

print(read::[unit]("[]") is Err)
try
  let _ = load::[unit]("[]")
  print("read")
catch ValueParseError => print("failed")
"""
        for constraints, target in [
            ("Decodable[T]", "array[T]"),
            ("Decodable[T]", "dict[text, T]"),
            ("Decodable[T]", "Option[T]"),
            ("Decodable[T]", "Pair[T]"),
            ("Decodable[T], Parse[T]", "array[T]"),
            ("Decodable[T]", "array[Custom[T]]"),
        ]
    ]

    assert _run_all(bodies, capsys, shared) == dict.fromkeys(bodies, "true\nfailed\n")


# A ``Parse`` whose body needs the ``Show``, ``Complete`` and run-time type of ``T``, none
# written in its context.
_PROBE = """\
record Probe[T]
  value: T
  note: text

instance[T]{Parse[T]} Parse[Probe[T]]
  def parse(source: text, origin) =
    let value = parse::[T](source)
    let ints = [1] as? array[T]
    Probe(value, "%{show(value)} %{completions::[T]("t")} %{ints}")
"""

_PROBES = """[Probe(value = "5s", note = "5s [] Option::None")]"""


def test_nested_readers_receive_what_their_bodies_need(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies = [
        """print(parse::[array[Probe[Secs]]]('["5s"]'))""",
        """\
def read[T]{Decodable[T], Parse[T]}(source: text) -> array[Probe[T]] =
  parse::[array[Probe[T]]](source)
print(read::[Secs]('["5s"]'))""",
        """\
def read[T]{Parse[T]}(source: text) -> T = parse::[T](source)
print(read::[array[Probe[Secs]]]('["5s"]'))""",
    ]
    assert _run_all(bodies, capsys, _PROBE) == dict.fromkeys(bodies, _PROBES + "\n")


def test_growing_and_composed_types_are_read(capsys: pytest.CaptureFixture[str]) -> None:
    printed = dict(
        [
            (
                """\
record Grow[T]
  inner: array[AG[array[T]]]
  n: int

type AG[T] = Grow[T]

instance[T] Parse[Grow[T]]
  def parse(source, origin) = raise bad-text("derived", source)

instance[T] Parse[AG[T]]
  def parse(source, origin) = Grow([], 2)

print(parse::[Grow[int]]('Grow(["x"], 0)').inner[0].n)""",
                "2\n",
            ),
            (
                """\
record Ref[T]
  id: text

type issue = text

instance Parse[issue]
  def parse(source, origin) = "#" ++ source

record Level[A, B]
  items: array[A]
  below: array[Level[B, Ref[A]]]

let read = parse::[Level[issue, issue]]('Level(["1"], [Level(["2"], [])])')
print(read.items[0])
print(read.below[0].items[0])""",
                "#1\n#2\n",
            ),
            (
                """\
record Grow[T]
  inner: array[Grow[array[T]]]
  n: int

def nine(source: text, origin: ParseOrigin) -> Grow[array[int]] = Grow([], 7)

def read[T]{Decodable[T], Parse[Grow[array[T]]]}(source: text) -> Grow[T] =
  parse::[Grow[T]](source)

print(read::[int]::{_, Parse(parse = nine)}('Grow(["x"], 0)').inner[0].n)""",
                "7\n",
            ),
            (
                """\
type Id[T] = T

record Grow[T]
  inner: array[Grow[Id[T]]]
  length: Secs

print(parse::[Grow[int]]('Grow([Grow([], "2s")], "1s")').inner[0].length.total)""",
                "2\n",
            ),
            (
                """\
type Id[T] = int

record Grow[T]
  inner: array[Grow[Id[T]]]
  length: Secs

print(parse::[Grow[text]]('Grow([Grow([], "2s")], "1s")').inner[0].length.total)""",
                "2\n",
            ),
            (
                """\
record Grow[A, B]
  inner: array[Grow[array[A], A]]
  length: Secs

let read = parse::[Grow[int, int]]('Grow([Grow([], "2s")], "1s")')
print(read.inner[0].length.total)""",
                "2\n",
            ),
            (
                """\
trait Marker[A]
  def mark() -> text

record Grow[T]
  inner: array[AT[T]]

record Turn[T]
  back: array[Grow[array[T]]]
  n: int

type AT[T] = Turn[array[T]]

instance[T]{Marker[T]} Parse[Turn[T]]
  def parse(source, origin) = Turn([], 1)

instance[T] Parse[AT[T]]
  def parse(source, origin) = Turn([], 2)

print(parse::[Grow[int]]('Grow(["x"])').inner[0].n)""",
                "2\n",
            ),
            (
                """\
record Turn[T]
  tag: text

type AT[T] = Turn[array[T]]

instance[T] Parse[AT[T]]
  def parse(source, origin) = Turn("own " ++ source)

record Grow[T]
  t: AT[T]
  below: array[Grow[array[T]]]

let read = parse::[Grow[int]](
  '{"t": "0", "below": [{"t": "1", "below": [{"t": "2", "below": []}]}]}')
print(read.t.tag ++ ", " ++ read.below[0].t.tag ++ ", " ++ read.below[0].below[0].t.tag)""",
                "own 0, own 1, own 2\n",
            ),
            (
                """\
record Turn[T]
  tag: text

type AT = Turn[unit]

record Grow[A]
  v: A
  n: array[Grow[Turn[A]]]

let read = parse::[Grow[AT]](
  'Grow(Turn("a"), [Grow(Turn("b"), [Grow(Turn("c"), [])])])')
print(read.v.tag ++ read.n[0].v.tag ++ read.n[0].n[0].v.tag)""",
                "abc\n",
            ),
            (
                """\
def read[T]{Decodable[T]}(source: text) -> unit =
  try
    let _ = parse::[array[T]](source)
  catch ValueParseError as error =>
    print(error.target-type)
    print(error.message.contains("array[unit]"))

read::[unit]("[]")""",
                "array[unit]\ntrue\n",
            ),
        ]
    )
    assert _run_all(printed, capsys) == printed
