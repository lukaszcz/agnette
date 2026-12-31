"""Tests of the AST contract: immutable nodes, structural equality, and ``walk``."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import fields, is_dataclass
from typing import get_args, get_origin

import pytest

from agnette.agl.parser.parser import parse_program
from agnette.agl.syntax import visitor
from agnette.agl.syntax.nodes import FuncDef, UseDecl
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import DictT, IntT, NameT, member_type_params
from agnette.agl.syntax.visitor import walk

_SYNTAX_NODE_CLASSES = sorted(
    {get_origin(member) or member for member in get_args(visitor.SyntaxNode.__value__)},
    key=lambda cls: cls.__name__,
)


@pytest.mark.parametrize("cls", _SYNTAX_NODE_CLASSES, ids=lambda cls: cls.__name__)
def test_node_is_frozen_and_compares_by_structure_alone(cls: type) -> None:
    """No pass retags a node in place, and position and identity never affect equality."""
    assert is_dataclass(cls) and cls.__dataclass_params__.frozen
    positional = {field.name for field in fields(cls) if not field.compare}
    assert positional == ({"span", "node_id"} if hasattr(cls, "span") else set())


def test_member_type_params_captures_owner_param_through_dict_key() -> None:
    # A dict field's KEY position is scanned too: an inline enum member
    # capturing an owner type parameter only through the key must still
    # be recognized as using it.
    span = SourceSpan(1, 0, 1, 1, 0, 1)
    key = NameT(name="K", span=span, node_id=1)
    value = IntT(span=span, node_id=2)
    dict_t = DictT(key=key, value=value, span=span, node_id=3)
    assert member_type_params((dict_t,), ("K", "V")) == ("K",)


def test_parsed_use_preserves_current_module_anchor() -> None:
    glob, alias = parse_program("use ::Scope::*\nuse ::Scope as S").body.items
    assert isinstance(glob, UseDecl)
    assert isinstance(alias, UseDecl)
    assert glob.anchored is True
    assert alias.anchored is True
    assert tuple(segment.name for segment in glob.target) == ("Scope",)
    assert glob.tail == ()
    assert alias.alias == "S"
    assert alias.tail is None


# ---------------------------------------------------------------------------
# walk
# ---------------------------------------------------------------------------

# Holds a node of every class, with each part a node may have both present and absent.
_EVERY_NODE = """\
@!doc("The module.")
import std/text::{Lines::join as glue}
import std/url hiding Words::split
export std/dict::{Pairs::keys as names}
export std/array hiding Pairs::values
use Tools::{Brush::render as draw}
use Tools::* hiding Brush::hidden
use Tools as T
infixl +++ at 6

@doc("A builtin.")
builtin var limit: int = 3
builtin var bound: int

@doc("A trait.")
trait Scored[T] extends Show[T], Named::Labelled[T]
  @doc("The score.")
  def score[U]{Show[U]}(self: T, @arg-std other: U = 1) -> int = 1
  def rank(self: T) -> int

@doc("An instance.")
instance[T]{Show[T]} Scored[array[T]]
  def score(self, other) = 2

@doc("A value.")
instance def scored-dict[T]{Eq[T]}: Scored[dict[text, T]] = Scored(score = fn(x, y) => 3)

@config(limit = 4, Tools::depth = 5)
@doc("%{prefix}!")
program def Tools::run(@param x: json, f: (int, text) -> bool = check, u: unit) -> unit = ()

def array[T]::second(self) -> T = self[1]

@doc("A record.")
record Tools::Box[T]
  @json-name("v")
  value: T = none

@doc("An enum.")
enum Tools::Shape[T]
  | @doc("A circle.") Circle(radius: dict[text, decimal])
  | ::Other::Square[json, bool]

@doc("An alias.")
type Tools::Names[T] = Lib/Mod::Pair[T]

@doc("An exception.")
exception Tools::Failure extends Problem
  code: int

@doc("A binding.")
let Tools::total: int = 1

@doc("A variable.")
var Tools::count: int = 2

scope Inner
  @!doc("A region.")
  import std/math
  export std/json
  use Tools::*

  instance Scored[int]
    def score(self, other) = 0

  instance def scored-bool: Scored[bool] = Scored(score = shown)
  trait Ranked[T]

  let y = 0
end Inner

def check(n: int, s: text) -> bool =
  let text-value: text = "a%{n}b" ++ 'c'
  var items = [1, -2, 3.5, true, null, ()]
  ::Tools::count := 4
  items := []
  items[0] := {"k": n}[key]
  whole.radius := r.size(1, by = 2).field
  let g = check(?, s)
  let h = ops::show::[int]::{shown, _}(n, (+))
  let boxed = value with value = 3
  let shower = ops::show::[int]::{shown}
  let picked = ops::pick::[int]
  let cast = n as Lines::json
  let tested = n is Tools::Circle and not s as? int is not Some
  let sum = not 1 +++ 2 * -3
  let folded = fn(@arg-pos a: int) -> int => a
  case s of
    | "x" => return false
    | Pair[int]::Two(1, y = _) => raise Problem()
    | Tools::Circle(_, radius = r) as whole => print r
    | Some(_) => ()
    | _ => ()
  for i in 1 to n step 2 while i < 5 do[7]
    if i == 1 => break else => continue
  until n > 3
  while n > 4 do
    ()
  done
  for e in items do
    raise
  done
  try
    print n
  catch Failure as e =>
    return
  catch _ =>
    ()
  finally =>
    print("done")
  try
    ()
  catch _ =>
    ()
  if
    | n == 1 => true
    | else => false
"""


def _parts(value: object) -> Iterator[object]:
    """Yield the nodes *value* holds directly."""
    if isinstance(value, tuple):
        for item in value:
            yield from _parts(item)
    elif type(value) in _SYNTAX_NODE_CLASSES:
        yield value
    elif is_dataclass(value):
        for part in fields(value):
            yield from _parts(getattr(value, part.name))


def _tree(node: object) -> Iterator[object]:
    """Yield *node* and the nodes below it, a shared one for each node holding it."""
    yield node
    assert is_dataclass(node)
    for part in fields(node):
        # The head of a built-in receiver is walked by the passes that read it.
        if not (isinstance(node, FuncDef) and part.name == "receiver_type"):
            for child in _parts(getattr(node, part.name)):
                yield from _tree(child)


def test_walk_visits_every_part_of_every_node_after_the_node() -> None:
    program = parse_program(_EVERY_NODE)
    visited: list[object] = []
    walk(program, visited.append)

    assert {type(node) for node in visited} == set(_SYNTAX_NODE_CLASSES)
    # Nodes are told apart by identity: equal ones may stand in different places.
    assert Counter(map(id, visited)) == Counter(map(id, _tree(program)))
    last_visits = {id(node): position for position, node in enumerate(visited)}
    for position, node in enumerate(visited):
        assert all(last_visits[id(part)] >= position for part in _tree(node))
