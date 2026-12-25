"""Inference inside trait arguments, where alias chains are compared exactly."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import permutations
from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.syntax.nodes import LetDecl
from tests._agl_helpers import check_agl_program

_DECLARATIONS = """
type L[T] = array[T]
type Id[T] = T
type Ph[T] = int
type Name = text
type Other-name = Name
type P = text
type R = text
trait Tr[A]
  def get(self) -> int
trait Other[A]
  def other(self) -> int
trait Cap[A]
  def m[U](self, x: U) -> Other[A]
trait Picker[A]
  def select(self, other: A) -> A
type CapU[U] = Cap[Ph[U]]
type IdPicker[T] = Picker[Id[T]]
type CapAll[U] = Cap[array[Ph[U]]]
def make[V]() -> Tr[V] = raise Abort(message = "no")
def wrap[V](x: V) -> Tr[V] = raise Abort(message = "no")
def arrays[U](c: Tr[array[U]]) -> unit = ()
def nest[U](c: array[Tr[U]], u: U) -> Tr[U] = c[0]
def thunk[U](c: () -> Tr[U], u: U) -> Tr[U] = c()
def take[T](d: Picker[Id[T]], t: T) -> T = t
def res[T](x: T) -> Tr[Id[T]] = raise Abort(message = "no")
"""

_PARAMETERS = (
    "l: Tr[L[Name]], nt: Tr[text], nn: Tr[Name], np: Tr[P], t: text, n: Name, m: Other-name, "
    "p: P, r: R, texts: array[text], an: array[Tr[Name]], f: () -> Tr[Name], "
    "names: array[Name], others: Other[array[Ph[text]]], "
    "other: Other[Ph[text]], picker: Picker[Id[Name]]"
)


def _types(tmp_path: Path, lets: Sequence[str], declarations: str = "") -> list[str]:
    """The types of *lets*' values, checked in one program."""
    body = "".join(f"  let v{index}{let}\n" for index, let in enumerate(lets))
    source = f"{_DECLARATIONS}{declarations}\ndef probe({_PARAMETERS}) -> unit =\n{body}  ()\n()\n"
    checked = check_agl_program(tmp_path, {"entry": source})
    module = checked.modules[ENTRY_ID]
    probe = next(
        item
        for item in module.resolved.program.body.items
        if getattr(item, "name", None) == "probe"
    )
    return [
        repr(module.node_types[item.value.node_id])
        for item in probe.body.items
        if isinstance(item, LetDecl)
    ]


@pytest.mark.parametrize(
    "let",
    [
        " = arrays(l)",
        ": Tr[text] = make::[Name]()",
        ": Tr[text] = res(n)",
        ": Tr[text] = nest(an, t)",
        ": Tr[text] = thunk(f, t)",
    ],
)
def test_trait_arguments_are_exact(tmp_path: Path, let: str) -> None:
    with pytest.raises(AglError):
        _types(tmp_path, [let])


@pytest.mark.parametrize(
    "let",
    [
        ": Tr[Name] = nest(an, t)",
        ": Tr[Name] = thunk(f, t)",
        ": Tr[Id[Name]] = res(n)",
        ": Cap[Ph[text]] = CapU(m = fn(s, x) => other)",
        ": Cap[Ph[text]] = CapU::[text](m = fn(s, x) => other)",
        ": Cap[array[Ph[text]]] = CapAll(m = fn(s, x) => others)",
        ": IdPicker[Name] = IdPicker(select = fn(self, other) => other)",
        ": IdPicker[Name] = IdPicker(select = fn(self: Name, other) => other)",
        ": Name = take(picker, t)",
        ": Name = take(picker, n)",
    ],
)
def test_exact_arguments_give_the_variable_its_chain(tmp_path: Path, let: str) -> None:
    _types(tmp_path, [let])


# (parameter type, argument) pairs, and the result's trait argument or None if rejected.
_CALLS = {
    "value": ((("Tr[U]", "nn"), ("U", "t")), "Name"),
    "narrower-value": ((("Tr[U]", "nt"), ("U", "p")), "text"),
    "sibling-value": ((("Tr[U]", "np"), ("U", "r")), None),
    "container": ((("Tr[U]", "nn"), ("array[U]", "texts")), "Name"),
    "two-values": ((("Tr[U]", "nn"), ("U", "t"), ("U", "m")), "Name"),
    "two-demands": ((("Tr[U]", "nn"), ("Tr[U]", "nt"), ("U", "t")), None),
    "same-demands": ((("Tr[U]", "nn"), ("Tr[U]", "nn"), ("U", "t")), "Name"),
    "no-demand": ((("Tr[U]", "make()"), ("U", "p"), ("U", "r")), "text"),
    "collected-and-stated": ((("Tr[U]", "wrap(t)"), ("Tr[U]", "nn")), "Name"),
    "collected-sibling": ((("Tr[U]", "wrap(r)"), ("Tr[U]", "np")), None),
    "two-collected": ((("Tr[U]", "wrap(n)"), ("Tr[U]", "wrap(t)")), "text"),
    "collected-siblings": ((("Tr[U]", "wrap(p)"), ("Tr[U]", "wrap(r)")), "text"),
    "collected-containers": ((("Tr[U]", "wrap(names)"), ("Tr[U]", "wrap(texts)")), "array[text]"),
    "nested-twice": (
        (("Tr[array[U]]", "wrap(names)"), ("Tr[array[U]]", "wrap(names)"), ("U", "t")),
        "text",
    ),
    "nested-and-stated": (
        (("Tr[array[U]]", "wrap(names)"), ("Tr[array[U]]", "wrap(texts)")),
        "text",
    ),
}


@pytest.mark.parametrize(("arguments", "expected"), list(_CALLS.values()), ids=list(_CALLS))
def test_exact_demands_do_not_depend_on_order(
    tmp_path: Path, arguments: Sequence[tuple[str, str]], expected: str | None
) -> None:
    for index, order in enumerate(sorted(set(permutations(arguments)))):
        params = ", ".join(f"x{i}: {typ}" for i, (typ, _) in enumerate(order))
        declaration = f'def call[U]({params}) -> Tr[U] = raise Abort(message = "no")\n'
        call = f" = call({', '.join(argument for _, argument in order)})"
        if expected is None:
            with pytest.raises(AglError):
                _types(tmp_path / str(index), [call], declaration)
        else:
            assert _types(tmp_path / str(index), [call], declaration) == [f"Tr[{expected}]"], order
