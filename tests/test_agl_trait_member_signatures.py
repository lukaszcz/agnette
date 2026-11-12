"""Trait member signatures: header preparation, the environment accessors, redundancy."""

from __future__ import annotations

import pytest

from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.traits import ConstraintSpec
from agnette.agl.semantics.type_table import TraitDef, TypeTable
from agnette.agl.semantics.types import TextType, TypeVarType
from agnette.agl.typecheck.env import AglTypeError, CheckedModule
from agnette.agl.typecheck.function_inference import first_redundant_entry
from tests.agl.module_graph import check_resolved, resolve_and_check_entry, resolve_inline_entry

_SOURCE = """\
trait Show[A]
  def show(x: A) -> text
  def show-all[B](xs: array[A], tag: B) -> text
"""


def _show(checked: CheckedModule) -> TraitDef:
    trait = checked.type_env.type_table.trait_named((ENTRY_ID, (), "Show"))
    assert trait is not None
    return trait


def test_module_checked_alone_resolves_trait_members() -> None:
    checked = check_resolved(resolve_inline_entry(_SOURCE))

    trait = _show(checked)
    assert [member.name for member in trait.members] == ["show", "show-all"]
    signature = checked.type_env.member_signature(trait.members[0])
    assert signature.result == TextType()
    assert signature.type_params == ("A",)


def test_module_checked_alone_rejects_member_name_clashes() -> None:
    source = _SOURCE + "\ntrait Both[A] extends Show[A]\n  def show(x: A) -> text\n"
    with pytest.raises(AglTypeError, match="show"):
        check_resolved(resolve_inline_entry(source))


def test_member_attributes_reach_the_signature() -> None:
    source = (
        "trait Quote[A]\n"
        '  @exempts("unquoted-exec-hole")\n'
        "  @shell-quoted\n"
        "  def quote(x: A) -> text\n"
    )
    checked = resolve_and_check_entry(source)
    trait = checked.type_env.type_table.trait_named((ENTRY_ID, (), "Quote"))
    assert trait is not None

    signature = checked.type_env.member_signature(trait.members[0])

    assert signature.exempts == frozenset({"unquoted-exec-hole"})
    assert signature.shell_quoted


class TestFirstRedundantEntry:
    """The implicit leading entry is never reported, whatever entails it."""

    @staticmethod
    def _table() -> tuple[TypeTable, TraitDef, TraitDef]:
        table = TypeTable()
        base = TraitDef("Base", ENTRY_ID, (), 1, ("A",))
        sub = TraitDef(
            "Sub", ENTRY_ID, (), 2, ("A",), supertraits=(base.handle((TypeVarType("A"),)),)
        )
        table.register_trait(base)
        table.register_trait(sub)
        return table, base, sub

    def test_a_declared_entry_the_implicit_one_entails_is_redundant(self) -> None:
        table, base, sub = self._table()
        a = (TypeVarType("A"),)

        specs = (ConstraintSpec(sub.handle(a)), ConstraintSpec(base.handle(a)))

        assert first_redundant_entry(specs, 1, table) == (1, 0)

    def test_a_declared_entry_that_entails_the_implicit_one_is_not_an_error(self) -> None:
        table, base, sub = self._table()
        a = (TypeVarType("A"),)

        specs = (ConstraintSpec(base.handle(a)), ConstraintSpec(sub.handle(a)))

        assert first_redundant_entry(specs, 1, table) is None
        assert first_redundant_entry(specs, 0, table) == (0, 1)
