"""The checker records the signature each constructor occurrence was checked against."""

from __future__ import annotations

from typing import cast

from agnette.agl.semantics.types import (
    ExceptionType,
    IntType,
    RecordType,
    TraitType,
    TypeVarType,
    contains_inference_var,
    free_type_vars,
)
from agnette.agl.typecheck.env import CheckedModule, ConstructorSignature
from agnette.agl.typecheck.trait_members import trait_constructor_signature
from tests.agl.module_graph import resolve_and_check_inline_entry

_TRAIT_SOURCE = """\
trait Reader[A]
  def read[T]{Decodable[T]}(owner: A, source: text) -> T
  def pick[B](owner: A, left: B, right: B) -> B
  def size(owner: A) -> int = 0

def make() -> Reader[int] =
  Reader(read = fn(owner, source) => parse(source), pick = fn(owner, left, right) => left)

make()
"""


def _signatures(checked: CheckedModule, kind: type) -> list[ConstructorSignature]:
    return [
        sig
        for sig in checked.constructor_signatures.values()
        if isinstance(sig.result_template, kind)
    ]


def test_a_trait_construction_with_a_polymorphic_member_records_its_signature() -> None:
    checked = resolve_and_check_inline_entry(_TRAIT_SOURCE)

    (recorded,) = _signatures(checked, TraitType)

    owner = cast(TraitType, recorded.result_template)
    assert owner.type_args == (IntType(),)
    assert recorded.field_names == ("read", "pick", "size")
    assert recorded.field_has_default == (False, False, True)
    # Instantiated at the occurrence, with no solver variable left.
    assert not any(contains_inference_var(typ) for typ in recorded.field_templates)
    # The schemes are the checker's own, and their parameters are the ones the templates use.
    trait = checked.type_env.type_table.traits_by_id()[owner.decl_id]
    template = trait_constructor_signature(
        checked.type_env, trait.handle((TypeVarType("A"),)), ("A",)
    )
    assert recorded.field_schemes == template.field_schemes
    for typ, scheme in zip(recorded.field_templates, recorded.field_schemes, strict=True):
        if scheme is not None:
            assert free_type_vars(typ) == set(scheme.type_params)


def test_record_exception_and_update_occurrences_record_their_instantiated_fields() -> None:
    checked = resolve_and_check_inline_entry(
        "record Box[T]\n  value: T\n"
        "exception Boom\n"
        "  code: int\n"
        "let box = Box(value = 1)\n"
        "let moved = box with value = 2\n"
        'let boom = Boom(message = "m", code = 3)\n'
        "let again = boom with code = 4\n"
        "moved\n"
    )

    boxes = _signatures(checked, RecordType)
    assert [sig.field_templates for sig in boxes] == [(IntType(),)] * 2
    exceptions = _signatures(checked, ExceptionType)
    assert len(exceptions) == 2
    assert all("code" in sig.field_names and "message" in sig.field_names for sig in exceptions)


def test_a_polymorphic_member_records_the_type_its_argument_was_checked_at() -> None:
    """The member's own parameter is renamed apart from an enclosing declaration's."""
    checked = resolve_and_check_inline_entry(
        "trait Holder[A]\n"
        "  def pick[B](owner: A, left: B, right: B) -> B\n"
        "def build[B](seed: B) -> Holder[B] =\n"
        "  Holder(pick = fn(owner, left, right) => right)\n"
        "build(1)\n"
    )

    ((node_id, recorded),) = [
        item
        for item in checked.constructor_signatures.items()
        if isinstance(item[1].result_template, TraitType)
    ]

    argument = checked.argument_bindings.constructor_calls[node_id]["pick"]
    scheme = recorded.field_schemes[0]
    assert scheme is not None
    assert scheme.type_params != ("B",)
    assert recorded.field_templates[0] == checked.node_types[argument.node_id]
    assert free_type_vars(recorded.field_templates[0]) == {"B", *scheme.type_params}
