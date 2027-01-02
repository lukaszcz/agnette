"""``Parse`` under a ``Decodable`` constraint alone: it is passed along unwritten, so generic
code reads a type with its own ``Parse``."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver, artifact_storage
from agnette.agl.artifact_cache import clear_retained_artifacts
from agnette.agl.semantics.values import IntValue
from tests._agl_helpers import agl_roots, eval_ok, run_inline_code
from tests.agl.scoped_cases import printed_by_case
from tests.test_agl_repl_session import open_session

# ``Secs`` reads and renders only its own notation; ``Plain`` has no instance.
_HEADER = """\
record Secs
  total: int

instance Show[Secs]
  def show(self) = "%{self.total}s"

instance Parse[Secs]
  def parse(source: text, origin) =
    if source.ends-with("s") => Secs(total = parse::[int](source.replace("s", "")))
    else =>
      raise CastError(
        message = "no unit", source-type = "text", target-type = "Secs", raw = source)

record Plain
  n: int

def load[T]{Decodable[T]}(s: text) -> T = parse(s)
"""


def _run(body: str, capsys: pytest.CaptureFixture[str]) -> str:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, _HEADER + body + "\n")
    assert result.ok, (result.diagnostics, result.error)
    return capsys.readouterr().out


_FORWARDING = {
    "function": 'print(load::[Secs]("3s"))',
    "forwarded": """\
def again[U]{Decodable[U]}(s: text) -> U = load(s)
def twice[V]{Decodable[V]}(s: text) -> V = again(s)

print(twice::[Secs]("3s"))""",
    "lambda": """\
def made[T]{Decodable[T]}() -> (text) -> T = fn(s: text) => parse(s)

let read: (text) -> Secs = made()
print(read("3s"))""",
    "function value": """\
let read: (text) -> Secs = load
print(read("3s"))""",
    "method": """\
record Reader
  source: text

def Reader::read[T]{Decodable[T]}(self) -> T = parse(self.source)

let got: Secs = Reader("3s").read()
print(got)""",
    "trait member's own parameter": """\
trait Source[A]
  def read[U]{Decodable[U]}(self: A) -> U

instance Source[Plain]
  def read[U]{Decodable[U]}(self) = parse("%{self.n}s")

def from[A, U]{Source[A], Decodable[U]}(source: A) -> U = source.read()

let direct: Secs = Plain(3).read()
let generic: Secs = from(Plain(3))
print(direct)
print(generic == Secs(total = 3))""",
    "lambda given for a member": """\
trait Source[A]
  def read[U]{Decodable[U]}(self: A, s: text) -> U

let source: Source[int] = Source(read = fn(owner, s) => parse(s))
let got: Secs = source.read(1, "3s")
print(got)""",
    "user trait extending Decodable": """\
trait Stored[A] extends Decodable[A]

instance Stored[Secs]

def restore[T]{Stored[T]}(s: text) -> T = parse(s)

print(restore::[Secs]("3s"))""",
    "trait default body": """\
trait Stored[A] extends Decodable[A]
  def restore(self: A, s: text) -> A = parse(s)

instance Stored[Secs]

def use[T]{Stored[T]}(like: T, s: text) -> T = like.restore(s)

print(Secs(1).restore("3s"))
print(use(Secs(1), "3s"))""",
    "trait value": """\
trait Stored[A] extends Decodable[A]
  def restore(self: A, s: text) -> A = parse(s)

let stored: Stored[Secs] = Stored()
print(stored.restore(Secs(1), "3s"))""",
    "contextual instance": """\
record Box[T]
  item: T

trait Load[A]
  def fill(self: A, s: text) -> A

instance[T]{Decodable[T]} Load[Box[T]]
  def fill(self, s) = Box(item = parse(s))

def use[A]{Load[A]}(like: A, s: text) -> A = like.fill(s)

print(Box(Secs(1)).fill("3s").item)
print(use(Box(Secs(1)), "3s").item)""",
    "written Parse as well": """\
def both[T]{Decodable[T], Parse[T]}(s: text) -> T = parse(s)
def on[U]{Decodable[U]}(s: text) -> U = both(s)

print(on::[Secs]("3s"))""",
}


def test_generic_code_reads_by_the_type_s_own_parse(capsys: pytest.CaptureFixture[str]) -> None:
    printed = printed_by_case(lambda cases: _run(cases, capsys), _FORWARDING.values())

    for name, body in _FORWARDING.items():
        assert printed[body], name
        assert set(printed[body].splitlines()) <= {"3s", "true"}, name


def test_the_given_parse_wins(capsys: pytest.CaptureFixture[str]) -> None:
    body = """\
def both[T]{Decodable[T], Parse[T]}(s: text) -> T = parse(s)

print(both::[Secs]::{_, Parse(parse = fn(s, origin) => Secs(total = 7))}("3s"))"""

    assert _run(body, capsys) == "7s\n"


_COMPOSITES = """\
record Pair[T]
  left: T
  right: array[T]

def read-array[T]{Decodable[T]}(s: text) -> array[T] = parse(s)
def read-option[T]{Decodable[T]}(s: text) -> Option[T] = parse(s)
def read-pair[T]{Decodable[T]}(s: text) -> Pair[T] = parse(s)
def tried[T]{Decodable[T]}(s: text) -> Result[T, ValueParseError] = try-parse(s)
def through[T]{Decodable[T]}(s: text) -> array[T] = load(s)

"""


def test_types_built_from_the_parameter_read_it_by_its_own_parse(
    capsys: pytest.CaptureFixture[str],
) -> None:
    printed = {
        f"print({body})": f"{shown}\n"
        for body, shown in [
            ('read-array::[Secs](\'["1s", "2s"]\')', '["1s", "2s"]'),
            ("through::[Secs]('[\"1s\"]')", '["1s"]'),
            ("read-option::[Secs]('Some(\"3s\")')", 'Option::Some(value = "3s")'),
            ('read-pair::[Secs](\'Pair("1s", ["2s"])\')', 'Pair(left = "1s", right = ["2s"])'),
            ('tried::[Secs]("3s")', 'Result::Ok(value = "3s")'),
            ('read-array::[int]("[1, 2]")', "[1, 2]"),
            ('load::[Plain]("Plain(n = 2)")', "Plain(n = 2)"),
            ('load::[text]("as it is")', "as it is"),
            ('load::[unit]("()")', "()"),
        ]
    }
    assert printed_by_case(lambda cases: _run(_COMPOSITES + cases, capsys), printed) == printed


def test_a_type_that_cannot_be_read_fails_as_a_reading(capsys: pytest.CaptureFixture[str]) -> None:
    body = """\
try
  let _ = load::[unit]("no")
  ()
catch ValueParseError as _ => print("unread")"""

    assert _run(body, capsys) == "unread\n"


def test_a_recursive_type_is_read_in_a_contextual_instance(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
record Tree
  wait: Secs
  kids: array[Tree]

record Box[T]
  item: T

instance[T]{Decodable[T]} Parse[Box[T]]
  def parse(source: text, origin) = Box(item = load::[T](source.replace("!", "")))

let got: Box[Tree] = load('!Tree("1s", [Tree("2s", [])])')
print(got.item.wait == Secs(total = 1))
print(got.item.kids[0].wait == Secs(total = 2))"""

    assert _run(body, capsys) == "true\ntrue\n"


# ``Wrap`` is ``Decodable``, but its ``Parse`` instance asks for one its items have not.
_UNREADABLE_TYPE = """\
trait Marked[A]

record Wrap[T]
  item: T

instance[T]{Marked[T]} Parse[Wrap[T]]
  def parse(source: text, origin) = raise CastError(
    message = "no", source-type = "text", target-type = "Wrap", raw = source)

"""

_UNREADABLE = (
    _UNREADABLE_TYPE
    + """\
trait Stored[A] extends Decodable[A]
  def restore(self: A, s: text) -> A = parse(s)

trait Source[A]
  def read[U]{Decodable[U]}(self: A) -> U

instance Source[Plain]
  def read[U]{Decodable[U]}(self) = parse("")

"""
)


@pytest.mark.parametrize(
    "body",
    [
        'let _ = load::[Wrap[int]]("")',
        'let _ = load::[array[Wrap[int]]]("")',
        'def on[U]{Decodable[U]}(s: text) -> Wrap[U] = load(s)\nlet _ = on::[int]("")',
        "instance Stored[Wrap[int]]",
        'def f[V](v: V) -> Wrap[int] = load("")',
        "let got: Wrap[int] = Plain(1).read()",
        """\
def restored[T]{Stored[T]}(s: text) -> T = parse(s)
def on(given: Stored[Wrap[int]]) -> Wrap[int] = restored::{given}("")""",
    ],
)
def test_a_type_argument_that_cannot_be_read_is_rejected(body: str) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(runtime, _HEADER + _UNREADABLE + body + "\n")

    [diagnostic] = result.diagnostics
    assert "Parse[Wrap[" in diagnostic.message
    assert "Marked[" in diagnostic.message
    # Neither explicit evidence nor a reading can be pointed at.
    assert "::{" not in diagnostic.message
    assert "'$" not in diagnostic.message


_LOADER = """\
def load[T]{Decodable[T]}(s: text) -> T = parse(s)
def load-all[T]{Decodable[T]}(s: text) -> array[T] = load(s)
"""

_UNITS = """\
record Secs
  total: int

instance Parse[Secs]
  def parse(source: text, origin) = Secs(total = parse::[int](source.replace("s", "")))
"""


def test_a_parse_is_passed_between_modules_and_through_the_disk_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_retained_artifacts()
    (tmp_path / "loader.agl").write_text(_LOADER)
    (tmp_path / "units.agl").write_text(_UNITS)
    source = """\
import loader::*
import units::*

print(load::[Secs]("3s").total + load-all::[Secs]('["4s"]')[0].total)"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    for _ in ("cold", "warm"):
        result = run_inline_code(runtime, source, roots=agl_roots(tmp_path))
        assert result.ok, (result.diagnostics, result.error)
        assert capsys.readouterr().out == "7\n"
        artifact_storage.finish_prune()
        clear_retained_artifacts()


def test_a_later_repl_instance_reaches_an_earlier_generic_function() -> None:
    session = open_session()
    for entry in _LOADER.splitlines():
        eval_ok(session, entry)
    eval_ok(session, "record Secs\n  total: int")
    eval_ok(session, 'load::[Secs]("Secs(total = 1)")')
    eval_ok(session, _UNITS.partition("\n\n")[2])

    result = eval_ok(session, 'load::[Secs]("3s").total + load-all::[Secs](\'["4s"]\')[0].total')

    assert result.value == IntValue(7)


# ``Gx`` is read by an instance that shows an ``Option`` of its argument.
_DEFAULTS = """\
record Pair[T]
  left: T

record Gx[T]
  item: T

instance[T] Show[Gx[T]]
  def show(self) = "Gx"

instance[T]{Decodable[T]} Parse[Gx[T]]
  def parse(source: text, origin) = Gx(item = parse::[T](show(Some(parse::[T](source)))
    .replace("Option::Some(value = \\"", "").replace("\\")", "")))

trait St[T] extends Decodable[T]
  def st(self: T, s: text) -> array[T] = parse(s)
  def opt(self: T, s: text) -> Option[T] = parse(s)
  def paired(self: T, s: text) -> Pair[T] = parse(s)
  def nested(self: T, s: text) -> T =
    let read = fn() => fn(i: int) => parse::[array[T]](s)[i]
    read()(0)
  def later(self: T) -> (text) -> array[T] = fn(s: text) => parse(s)
  def looped(self: T, s: text) -> array[T] =
    var found: array[T] = []
    for i in [1, 2] do
      found := parse::[array[T]](s)
    done
    found
  def shown-gx(self: T, s: text) -> array[Gx[T]] = parse(s)

trait Sub[T] extends St[T]
  def again(self: T, s: text) -> array[T] = St::st(self, s)
  def own(self: T, s: text) -> array[T] = parse(s)

instance St[Secs]
instance Sub[Secs]

instance[T]{St[T]} St[array[T]]

"""


def test_a_default_body_reads_types_built_from_the_trait_s_parameter(
    capsys: pytest.CaptureFixture[str],
) -> None:
    printed = {
        f"print({call})": f"{shown}\n"
        for call, shown in [
            ("Secs(1).st('[\"3s\"]')", '["3s"]'),
            ("Secs(1).opt('Some(\"3s\")')", 'Option::Some(value = "3s")'),
            ("Secs(1).paired('Pair(\"3s\")')", 'Pair(left = "3s")'),
            ("Secs(1).nested('[\"3s\"]')", "3s"),
            ("Secs(1).later()('[\"3s\"]')", '["3s"]'),
            ("Secs(1).looped('[\"3s\"]')", '["3s"]'),
            ("Secs(1).shown-gx('[\"3s\"]')", '["Gx"]'),
            ("Secs(1).again('[\"3s\"]')", '["3s"]'),
            ("Secs(1).own('[\"3s\"]')", '["3s"]'),
            ("[Secs(1)].st('[[\"3s\"]]')", '[["3s"]]'),
        ]
    }
    assert printed_by_case(lambda cases: _run(_DEFAULTS + cases, capsys), printed) == printed


def test_a_parse_passed_for_a_written_entry_needs_no_other(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """\
trait Q[A]
  def q[U]{Decodable[U], Parse[U]}(self: A, s: text) -> U

instance Q[Plain]
  def q[U]{Decodable[U], Parse[U]}(self, s) = parse(s)

let got: Wrap[int] = Plain(1).q::{_, _, Parse(parse = fn(s, origin) => Wrap(item = 4))}("")
print(got.item)"""

    assert _run(_UNREADABLE_TYPE + body, capsys) == "4\n"


@pytest.mark.parametrize(
    "body",
    [
        'def f[A]{Agentic[A]}(a: A) -> Wrap[int] = a.ask("")',
        """\
record Mine
  n: int

instance Agentic[Mine]
  def ask[T]{Decodable[T]}(self, prompt, format, strict-json, parse-error-retries) =
    raise CastError(message = "no", source-type = "text", target-type = "T", raw = prompt)
  def chat(self, prompt) = ()

def f() -> Wrap[int] = Mine(1).ask("")""",
    ],
    ids=["constraint", "instance"],
)
def test_a_member_takes_its_parse_even_if_its_body_reads_nothing(body: str) -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(
        runtime, "import std/agent::Agentic\n" + _HEADER + _UNREADABLE_TYPE + body + "\n"
    )

    assert any("Marked[int]" in diagnostic.message for diagnostic in result.diagnostics)


def test_evidence_passed_for_an_unreadable_type_gets_no_advice_to_pass_it() -> None:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    body = """\
def read[T]{Parse[T]}(s: text) -> T = parse(s)
def f() -> array[Wrap[int]] = read::{Parse(parse = fn(s, origin) => [])}("")"""

    result = run_inline_code(runtime, _HEADER + _UNREADABLE_TYPE + body + "\n")

    [diagnostic] = result.diagnostics
    assert "Parse[Wrap[" in diagnostic.message
    assert "given by hand" not in diagnostic.message
    assert "::{" not in diagnostic.message
