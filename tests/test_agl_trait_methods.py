"""Trait methods: derived method headers, their registration and dot selection."""

from __future__ import annotations

import pytest

from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.type_table import MethodDef
from agnette.agl.semantics.types import IntType, TextType, TraitType, TypeVarType
from agnette.agl.syntax.nodes import FieldAccess
from agnette.agl.syntax.visitor import walk
from agnette.agl.typecheck.env import AglTypeError, CheckedModule
from tests.agl.module_graph import check_resolved, resolve_and_check_entry, resolve_inline_entry

_TRAITS = """\
trait Display[A]
  def display(self) -> text
  def label(x: A) -> text

trait Convert[A, B]
  def convert(x: A) -> B

"""


def _checked(source: str) -> CheckedModule:
    return resolve_and_check_entry(_TRAITS + source)


def _trait(checked: CheckedModule, name: str) -> TraitType:
    trait = checked.type_env.type_table.trait_named((ENTRY_ID, (), name))
    assert trait is not None
    return trait.handle()


def _selection(checked: CheckedModule, field: str) -> MethodDef:
    """The method the entry's last dot access of *field* selected."""
    accesses: list[FieldAccess] = []

    def collect(node: object) -> None:
        if isinstance(node, FieldAccess) and node.field == field:
            accesses.append(node)

    for item in checked.resolved.program.body.items:
        walk(item, collect)
    access = accesses[-1]
    selection = checked.method_selections.get(access.node_id)
    assert selection is not None
    return selection


def test_a_derived_method_scheme_leads_with_self_and_the_trait() -> None:
    checked = _checked("def Display::shout(self, times: int) -> text = self.display()\n")

    (method,) = checked.type_env.type_table.derived_methods(
        _trait(checked, "Display").decl_id, "shout"
    )
    signature = checked.type_env.function_signature_of(method.decl_node_id)

    assert method.scope_path == ("Display",)
    assert method.receiver_type_param_arity == 1
    assert method.trait_owner == _trait(checked, "Display").decl_id
    assert signature.type_params == ("Self",)
    assert signature.params[0].type == TypeVarType("Self")
    assert [spec.trait.type_args for spec in signature.constraints] == [(TypeVarType("Self"),)]
    assert signature.constraints[0].trait.name == "Display"


def test_a_derived_method_binds_the_other_trait_parameters_positionally() -> None:
    checked = _checked("def Convert::twice[B, C](self, other: C) -> array[B] = []\n")

    (method,) = checked.type_env.type_table.derived_methods(
        _trait(checked, "Convert").decl_id, "twice"
    )
    signature = checked.type_env.function_signature_of(method.decl_node_id)

    assert method.receiver_type_param_arity == 1
    assert method.trait_owner == _trait(checked, "Convert").decl_id
    assert signature.type_params == ("Self", "B", "C")
    assert signature.constraints[0].trait.type_args == (TypeVarType("Self"), TypeVarType("B"))


def test_a_wildcard_slot_is_a_private_parameter_of_the_trait_entry() -> None:
    checked = _checked("def Convert::ignoring[_](self) -> int = 1\n")

    (method,) = checked.type_env.type_table.derived_methods(
        _trait(checked, "Convert").decl_id, "ignoring"
    )
    signature = checked.type_env.function_signature_of(method.decl_node_id)

    slot = signature.type_params[1]
    assert slot != "_"
    assert signature.constraints[0].trait.type_args == (TypeVarType("Self"), TypeVarType(slot))


def test_a_module_checked_alone_registers_its_derived_methods() -> None:
    checked = check_resolved(
        resolve_inline_entry(_TRAITS + "def Display::shout(self) -> text = self.display()\n")
    )

    methods = checked.type_env.type_table.derived_methods(
        _trait(checked, "Display").decl_id, "shout"
    )

    assert [method.name for method in methods] == ["shout"]


def test_a_derived_method_without_self_is_no_method() -> None:
    checked = _checked("def Display::banner(text: text) -> text = text\n")

    assert (
        checked.type_env.type_table.derived_methods(_trait(checked, "Display").decl_id, "banner")
        == ()
    )


@pytest.mark.parametrize("name", ["shout", "display"])
def test_dot_selection_on_a_type_variable_publishes_the_trait_method(name: str) -> None:
    checked = _checked(
        "def Display::shout(self) -> text = self.display()\n"
        f"def go[A]{{Display[A]}}(x: A) -> text = x.{name}()\n"
    )

    method = _selection(checked, name)

    assert method.scope_path == ("Display",)
    assert method.name == name
    assert method.receiver_type_param_arity == 1
    assert method.signature.params[0] == TypeVarType("Self" if name == "shout" else "A")
    assert method.signature.result == TextType()


@pytest.mark.parametrize(
    "recursive_call", ["Marker::f(self, 1, n - 1)", "self.f(1, n - 1)", "self.f::[int](1, n - 1)"]
)
def test_nonuniform_generic_recursion_in_a_derived_method_requires_annotation(
    recursive_call: str,
) -> None:
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_entry(
            "trait Marker[A]\n"
            "def Marker::f[T](self, value: T, n: int) =\n"
            f"  if n == 0 => 0 else => {recursive_call}\n"
        )

    assert "return type annotation" in str(raised.value)


@pytest.mark.parametrize(("annotation", "argument"), [("", "value"), (" -> int", "1")])
def test_uniform_or_annotated_generic_recursion_in_a_derived_method_is_accepted(
    annotation: str, argument: str
) -> None:
    checked = resolve_and_check_entry(
        "trait Marker[A]\n"
        f"def Marker::f[T](self, value: T, n: int){annotation} =\n"
        f"  if n == 0 => 0 else => self.f({argument}, n - 1)\n"
    )

    assert _selection(checked, "f").signature.result == IntType()


def test_a_supertrait_method_is_selected_through_a_subtrait_given() -> None:
    checked = _checked(
        "trait Ord[A] extends Display[A]\n  def compare(self, other: A) -> int\n"
        "def go[A]{Ord[A]}(x: A) -> text = x.display()\n"
    )

    assert _selection(checked, "display").scope_path == ("Display",)


def test_supertrait_method_tracks_phantom_alias_arguments() -> None:
    _checked(
        "type Tag[T] = text\n"
        "trait Label[A]\n  def label(self) -> text\n"
        "trait Super[T] extends Label[Tag[T]]\n"
        "def go[U]{Super[U]}(x: Tag[U]) -> text = x.label()\n"
    )


@pytest.mark.parametrize(
    "source",
    ["def Convert::f(self) -> int = 1\n", "def Convert::f[B, _](self) -> int = 1\n"],
)
def test_a_derived_method_header_is_validated(source: str) -> None:
    with pytest.raises(AglTypeError):
        _checked(source)


def test_an_unsolved_wildcard_slot_is_reported_without_its_private_name() -> None:
    with pytest.raises(AglTypeError) as raised:
        _checked(
            "def Convert::ignoring[_](self) -> int = 1\n"
            "def go[A, B]{Convert[A, B]}(x: A) -> int = x.ignoring()\n"
        )

    assert "__method_type_slot" not in str(raised.value)


_DISPLAY_TRAIT = """\
trait Display[A]
  def display(self) -> text

"""

_DISPLAY = """\
instance Display[int]
  def display(self) = "i"

record Point
  x: int

enum Shape
  | Circle(r: int)
  | Square(side: int)

instance Display[Shape]
  def display(self) = "shape"

def Display::shout(self) -> text = self.display()
"""


@pytest.mark.parametrize("name", ["shout", "display"])
def test_dot_selection_on_a_concrete_receiver_publishes_the_trait_method(name: str) -> None:
    checked = _checked_display(_DISPLAY + f"def go(x: int) -> text = x.{name}()\n")

    method = _selection(checked, name)

    assert method.trait_owner == _trait(checked, "Display").decl_id
    assert method.name == name


def test_a_member_record_widens_to_the_enum_with_the_instance() -> None:
    checked = _checked_display(_DISPLAY + "def go(c: Shape::Circle) -> text = c.display()\n")

    assert _selection(checked, "display").trait_owner == _trait(checked, "Display").decl_id


def test_a_receiver_without_an_instance_names_the_trait_and_the_type() -> None:
    with pytest.raises(AglTypeError) as raised:
        _checked_display(_DISPLAY + "def go(p: Point) -> text = p.display()\n")

    message = str(raised.value)
    assert all(needle in message for needle in ("no instance", "Display", "Point"))


def test_an_instance_head_must_match_the_receivers_type_not_only_its_constructor() -> None:
    with pytest.raises(AglTypeError):
        _checked_display(_DISPLAY + "def go(xs: array[text]) -> text = xs.display()\n")


def test_a_polymorphic_instance_head_applies_to_every_instantiation() -> None:
    checked = _checked_display(
        _DISPLAY + 'instance[A]{Display[A]} Display[array[A]]\n  def display(self) = "a"\n'
        "def go(xs: array[int]) -> text = xs.display()\n"
    )

    assert _selection(checked, "display").trait_owner == _trait(checked, "Display").decl_id


def test_dot_selection_respects_a_shared_receiver_inference_variable() -> None:
    checked = resolve_and_check_entry(
        """\
record Pair[A, B]
  first: array[A]
  second: array[B]

trait Same[A]
  def value(self) -> int

trait Mixed[A]
  def pick(self, item: Pair[int, int]) -> int

instance Same[Pair[int, int]]
  def value(self) = 1

instance Mixed[Pair[int, text]]
  def pick(self, item) = 0

def Same::pick(self, item: Self) -> int = item.value()

def empty_pair[T]() -> Pair[T, T] = Pair([], [])

def go() -> int = empty_pair().pick(Pair([1], [2]))
"""
    )

    assert _selection(checked, "pick").trait_owner == _trait(checked, "Same").decl_id


def _checked_display(source: str) -> CheckedModule:
    return resolve_and_check_entry(_DISPLAY_TRAIT + source)
