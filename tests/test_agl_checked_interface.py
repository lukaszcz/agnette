"""Completed modules own stable interfaces; builders and new entries stay live."""

from __future__ import annotations

from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path

import pytest

from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.scope.program import ResolvedProgram, resolve_program
from agnette.agl.semantics.type_table import DeclKey
from agnette.agl.semantics.types import IntType, Type
from agnette.agl.semantics.values import IntValue, TextValue
from agnette.agl.typecheck.env import (
    CheckedModule,
    GenericAliasDef,
    GenericTypeDef,
    ModuleTypeInterface,
    TypeEnvironment,
)
from agnette.agl.typecheck.program import check_program
from tests.agl.ir_harness import make_file_graph_from_files, write_module_file

_LIB_ID = ModuleId.from_path("lib")
_SOURCE = """\
record Box[T]
  value: T

type Erased[T] = int
type Items[T] = array[T]
type Count = int

enum Choice[T]
  | empty
  | erased(value: Erased[T])
  | boxed(value: Box[T])

scope Region
  record Marker
    value: Count
end Region

def Box::get[T](self) = self.value
"""


@dataclass(frozen=True)
class _Compiled:
    resolved: ResolvedProgram
    module: CheckedModule


@pytest.fixture
def compiled(tmp_path: Path) -> _Compiled:
    """Compile ``lib`` without the standard library, so tests may mutate its program tables."""
    graph = make_file_graph_from_files(
        tmp_path,
        {"entry": "import lib::*\n", "lib": _SOURCE},
        default_stdlib=False,
    )
    resolved = resolve_program(graph)
    return _Compiled(resolved, check_program(resolved).modules[_LIB_ID])


def _assert_immutable(interface: ModuleTypeInterface) -> None:
    for table in (interface.types, interface.generics, interface.aliases):
        assert table
        assert not isinstance(table, MutableMapping)
        assert getattr(table, "__setitem__", None) is None


def test_completed_interface_owns_immutable_export_containers(compiled: _Compiled) -> None:
    interface = compiled.module.interface
    _assert_immutable(interface)
    assert {key[0] for key in interface.types} == {_LIB_ID}
    assert {definition.module_id for definition in interface.definitions} == {_LIB_ID}


def test_snapshot_includes_final_aliases_inline_arities_and_scoped_definitions(
    compiled: _Compiled,
) -> None:
    module = compiled.module
    interface = module.interface
    assert interface == module.type_env.module_interface()
    assert interface.types[(_LIB_ID, (), "Count")] == IntType()
    assert interface.aliases[(_LIB_ID, (), "Items")].type_params == ("T",)
    assert interface.generics[(_LIB_ID, ("Choice",), "erased")].type_params == ("T",)
    definitions = {(td.scope_path, td.name): td for td in interface.definitions}
    assert definitions[(("Choice",), "erased")].type_params == ("T",)
    assert definitions[(("Choice",), "boxed")].type_params == ("T",)
    assert definitions[(("Region",), "Marker")].fields == (("value", IntType()),)
    box = interface.generics[(_LIB_ID, (), "Box")].template
    assert definitions[((), "Box")].decl_node_id == box.decl_id


def test_builder_projection_remains_fresh_before_completion(compiled: _Compiled) -> None:
    source = compiled.module.interface
    types: dict[DeclKey, Type] = {}
    generics: dict[DeclKey, GenericTypeDef] = {}
    aliases: dict[DeclKey, GenericAliasDef] = {}
    env = TypeEnvironment(
        module_id=_LIB_ID,
        program_type_table=types,
        program_generic_table=generics,
        program_alias_table=aliases,
    )
    before = env.module_interface()
    types.update(source.types)
    generics.update(source.generics)
    aliases.update(source.aliases)
    for definition in source.definitions:
        env.type_table.register(definition)
    for alias in source.alias_defs:
        env.type_table.register_alias(alias)
    after = env.module_interface()

    assert not (before.types or before.generics or before.aliases or before.definitions)
    assert after == source
    assert after is not before
    _assert_immutable(after)


def test_repl_supersession_keeps_old_nominal_values() -> None:
    session = ReplSession(default_stdlib=False)
    session.open()
    try:
        assert session.eval_entry("record Item\n  value: int").ok
        assert session.eval_entry("let saved = Item(value = 7)").ok
        assert session.eval_entry("record Item\n  label: text").ok
        assert session.eval_entry("saved.value").value == IntValue(7)
        assert session.eval_entry('Item(label = "new").label').value == TextValue("new")
    finally:
        session.close()


@pytest.mark.parametrize("edit", ["module", "dependency"])
def test_source_and_dependency_edits_invalidate_the_owned_interface(
    tmp_path: Path, edit: str
) -> None:
    modules = {
        "entry": "import lib::*\n",
        "lib": "import dep::*\ntype Item = Payload\n",
        "dep": "record Payload\n  value: int\n",
    }
    first_graph = make_file_graph_from_files(tmp_path, modules, default_stdlib=False)
    first = check_program(resolve_program(first_graph)).modules[_LIB_ID]
    snapshot = first.interface
    if edit == "dependency":
        write_module_file(tmp_path / "root", "dep", "record Payload\n  value: text\n")
    else:
        write_module_file(tmp_path / "root", "lib", "import dep::*\ntype Item = text\n")
    second_graph = make_file_graph_from_files(
        tmp_path, modules, default_stdlib=False, module_root=tmp_path / "root"
    )
    second = check_program(resolve_program(second_graph)).modules[_LIB_ID]
    key = (_LIB_ID, (), "Item")
    assert second.resolved is not first.resolved
    assert second.interface.types[key] != snapshot.types[key]
    assert first.interface is snapshot
    assert second.interface is not snapshot
