"""Instance headers: the type table's instance index, the journal and the module interface."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.semantics.instances import (
    first_paterson_violation,
    heads_equivalent,
    heads_overlap,
)
from agnette.agl.semantics.type_table import ConstraintSpec, InstanceDef, TraitDef
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DictType,
    FunctionType,
    IntType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
)
from agnette.agl.typecheck.env import InstanceFact, TypeEnvironment
from agnette.agl.typecheck.program import _prepare_program, check_program
from tests.agl.ir_harness import make_inline_graph_from_files

_LIB_ID = ModuleId.from_path("lib")
_LIB = """\
trait Show[A]
  def show(x: A) -> text

record Box[T]
  value: T

instance Show[int]
instance[A]{Show[A]} Show[array[A]]
instance show-box[B]{b: Show[B]}: Show[Box[B]]
instance def show-text: Show[text] = Show(show = fn (x: text) => x)

scope Kit
  instance Show[bool]
end Kit
"""
_ENTRY = "import lib\n()"


def _resolved(tmp_path: Path) -> ResolvedProgram:
    graph = make_inline_graph_from_files(
        tmp_path, {"entry": _ENTRY, "lib": _LIB}, default_stdlib=False
    )
    return resolve_program(graph)


def _show(env: TypeEnvironment) -> TraitDef:
    show = env.type_table.trait_named((_LIB_ID, (), "Show"))
    assert show is not None
    return show


def _instances(env: TypeEnvironment) -> dict[str, InstanceDef]:
    return {
        instance.name: instance for instance in env.type_table.instances_of(_show(env).decl_node_id)
    }


def test_headers_register_each_instance_under_the_trait_it_provides(tmp_path: Path) -> None:
    env = _prepare_program(_resolved(tmp_path)).module_envs[ENTRY_ID]
    show = _show(env)
    found = _instances(env)
    assert set(found) == {
        "instance Show[int]",
        "instance Show[array[#0]]",
        "show-box",
        "show-text",
        "instance Show[bool]",
    }
    unnamed = found["instance Show[array[#0]]"]
    assert (unnamed.is_named, unnamed.type_params) == (False, ("A",))
    assert unnamed.head == show.handle((ArrayType(TypeVarType("A")),))
    assert unnamed.context == (ConstraintSpec(show.handle((TypeVarType("A"),)), None),)
    named = found["show-box"]
    assert named.is_named
    assert [spec.name for spec in named.context] == ["b"]
    assert found["show-text"].context == () and found["show-text"].type_params == ()
    assert found["instance Show[bool]"].scope_path == ("Kit",)
    assert all(instance.module_id == _LIB_ID for instance in found.values())
    assert env.type_table.instances_of(show.decl_node_id + 1_000_000) == ()
    assert set(instance.name for instance in env.type_table.instances()) == set(found)


def test_the_module_interface_carries_only_its_own_instances(tmp_path: Path) -> None:
    prepared = _prepare_program(_resolved(tmp_path))
    assert {i.name for i in prepared.module_envs[_LIB_ID].module_interface().instances} == set(
        _instances(prepared.module_envs[_LIB_ID])
    )
    assert prepared.module_envs[ENTRY_ID].module_interface().instances == ()


def test_header_preparation_journals_an_instance_fact_for_each_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _resolved(tmp_path)
    retainable = artifact_cache.retained_module_sources(resolved.graph)
    from_source = _prepare_program(resolved)
    _prepare_program(resolved, retainable=retainable)
    served = []
    lookup = artifact_cache.retained_module_headers
    monkeypatch.setattr(
        "agnette.agl.typecheck.program.retained_module_headers",
        lambda *args: served.append(lookup(*args)) or served[-1],
    )
    replayed = _prepare_program(resolved, retainable=retainable)

    journal = served[0][_LIB_ID].entries
    assert {fact.instance.name for fact in journal if isinstance(fact, InstanceFact)} == set(
        _instances(from_source.module_envs[_LIB_ID])
    )
    assert _instances(replayed.module_envs[ENTRY_ID]) == _instances(
        from_source.module_envs[ENTRY_ID]
    )


def test_a_cached_interface_republishes_its_instances(tmp_path: Path) -> None:
    resolved = _resolved(tmp_path)
    prepared = _prepare_program(resolved)
    checked = check_program(
        resolve_program(
            make_inline_graph_from_files(
                tmp_path, {"entry": _ENTRY, "lib": "def one() -> int = 1\n"}, default_stdlib=False
            )
        )
    )
    show = _show(prepared.module_envs[ENTRY_ID])
    instance = InstanceDef(
        "instance Show[thunk]",
        _LIB_ID,
        (),
        7,
        (),
        (),
        show.handle((FunctionType((), IntType()),)),
        False,
        "instance Show[thunk]",
    )
    cached = checked.modules[_LIB_ID]
    cached = replace(cached, interface=replace(cached.interface, instances=(instance,)))
    reloaded = _prepare_program(resolved, cached_checked_modules={_LIB_ID: cached})
    assert instance in reloaded.module_envs[ENTRY_ID].type_table.instances()


def test_forking_and_merging_a_type_table_keeps_its_instances(tmp_path: Path) -> None:
    table = _prepare_program(_resolved(tmp_path)).module_envs[ENTRY_ID].type_table
    names = {i.name for i in table.instances()}
    assert {i.name for i in table.fork().instances()} == names
    merged = TypeEnvironment().type_table
    merged.merge_from(table)
    assert {i.name for i in merged.instances()} == names


# --- Paterson conditions and overlap over trait applications ---


def _show_of(*args: Type) -> TraitType:
    return TraitType("Show", args, decl_id=1)


def _cmp_of(*args: Type) -> TraitType:
    return TraitType("Cmp", args, decl_id=2)


_A, _B = TypeVarType("A"), TypeVarType("B")


def _context(*traits: TraitType) -> tuple[ConstraintSpec, ...]:
    return tuple(ConstraintSpec(trait) for trait in traits)


def test_a_smaller_context_satisfies_the_paterson_conditions() -> None:
    head = _show_of(ArrayType(_A))
    assert first_paterson_violation(head, _context(_show_of(_A))) is None
    assert first_paterson_violation(head, ()) is None


def test_a_context_that_is_not_smaller_is_a_size_violation() -> None:
    head = _show_of(ArrayType(_A))
    violation = first_paterson_violation(head, _context(_show_of(_A), _show_of(ArrayType(_A))))
    assert violation is not None
    assert (violation.entry, violation.kind, violation.variable) == (1, "size", None)


def test_a_variable_more_frequent_than_in_the_head_is_an_occurrence_violation() -> None:
    head = _show_of(DictType(_A, IntType()))
    violation = first_paterson_violation(head, _context(_cmp_of(_A, _A)))
    assert violation is not None
    assert (violation.entry, violation.kind, violation.variable) == (0, "occurrence", "A")


@pytest.mark.parametrize(
    ("left", "right", "overlap"),
    [
        (_show_of(ArrayType(_A)), _show_of(ArrayType(IntType())), True),
        (_show_of(_A), _show_of(TextType()), True),
        (_show_of(ArrayType(_A)), _show_of(ArrayType(_A)), True),
        (_show_of(ArrayType(IntType())), _show_of(ArrayType(TextType())), False),
        (_show_of(ArrayType(_A)), _show_of(DictType(_A, _B)), False),
        (_show_of(ArrayType(_A)), _show_of(BoolType()), False),
        (_show_of(DictType(_A, _A)), _show_of(DictType(IntType(), TextType())), False),
        (_cmp_of(_A, ArrayType(_A)), _cmp_of(_B, _B), False),
        (_cmp_of(_A, _B), _cmp_of(_B, _A), True),
        (
            _show_of(FunctionType((_A,), _A)),
            _show_of(FunctionType((IntType(),), TextType())),
            False,
        ),
    ],
)
def test_heads_overlap_when_their_variables_can_be_chosen_to_make_them_equal(
    left: TraitType, right: TraitType, overlap: bool
) -> None:
    assert heads_overlap(left, right) is overlap
    assert heads_overlap(right, left) is overlap


@pytest.mark.parametrize(
    ("left", "left_params", "right", "right_params", "equivalent"),
    [
        (_show_of(ArrayType(_A)), ("A",), _show_of(ArrayType(_B)), ("B",), True),
        (_show_of(ArrayType(IntType())), (), _show_of(ArrayType(IntType())), (), True),
        (_show_of(ArrayType(_A)), ("A",), _show_of(ArrayType(IntType())), (), False),
        (_show_of(ArrayType(IntType())), (), _show_of(ArrayType(_A)), ("A",), False),
        (_cmp_of(_A, _A), ("A",), _cmp_of(_A, _B), ("A", "B"), False),
        (_cmp_of(_A, _B), ("A", "B"), _cmp_of(_B, _A), ("A", "B"), True),
    ],
)
def test_heads_are_equivalent_exactly_when_they_differ_only_in_parameter_names(
    left: TraitType,
    left_params: tuple[str, ...],
    right: TraitType,
    right_params: tuple[str, ...],
    equivalent: bool,
) -> None:
    assert heads_equivalent(left, left_params, right, right_params) is equivalent
    assert heads_equivalent(right, right_params, left, left_params) is equivalent


def test_a_reference_to_a_named_instance_is_typed_by_its_head(tmp_path: Path) -> None:
    source = (
        "trait Show[A]\n  def show(x: A) -> text\n\n"
        "instance si: Show[int]\ninstance sp[A]{Show[A]}: Show[array[A]]\n\n"
        "def f() = si\n"
    )
    graph = make_inline_graph_from_files(tmp_path, {"entry": source}, default_stdlib=False)
    prepared = _prepare_program(resolve_program(graph))
    env = prepared.module_envs[ENTRY_ID]
    show = env.type_table.trait_named((ENTRY_ID, (), "Show"))
    assert show is not None
    (record,) = (r for r in prepared.candidate_records.values() if r.name == "f")
    assert record.signature.result == show.handle((IntType(),))
