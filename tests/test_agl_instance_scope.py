"""Instance declarations in scope: keys, exports, route visibility, hiding and attributes."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.scope.instance_keys import declaration_name
from agnette.agl.scope.program import ResolvedModule, ResolvedProgram, resolve_program
from agnette.agl.scope.symbols import BinderKind, BindingRef, DuplicateDeclarationError
from agnette.agl.syntax.nodes import InstanceDef, InstanceValueDef, VarRef, static_instance_items
from agnette.agl.syntax.visitor import walk
from tests.agl.ir_harness import make_inline_graph_from_files

_LIB_ID = ModuleId.from_path("lib")
_LIB = """\
trait Show[A]
  def show(x: A) -> text

@doc("ints")
instance Show[int]
instance show-text: Show[text]
instance[A] Show[array[A]]
instance def show-dict[K]: Show[dict[K, int]] = Show(show = fn (d: dict[K, int]) => "d")

scope Kit
  instance Show[bool]
  instance def show-kit: Show[text] = Show(show = fn (x: text) => x)
end Kit
"""
_NAMED_TEXT = (_LIB_ID, (), "show-text")
_UNNAMED_INT = (_LIB_ID, (), "instance Show[int]")
_UNNAMED_SCOPED = (_LIB_ID, ("Kit",), "instance Show[bool]")


def _resolve(tmp_path: Path, entry: str) -> ResolvedProgram:
    graph = make_inline_graph_from_files(
        tmp_path, {"entry": entry, "lib": _LIB}, default_stdlib=False
    )
    return resolve_program(graph)


def _reachable(tmp_path: Path, entry: str) -> frozenset[tuple[ModuleId, tuple[str, ...], str]]:
    return frozenset(_resolve(tmp_path, entry).modules[ENTRY_ID].resolved.reachable_declarations)


def _rejection(tmp_path: Path, source: str) -> AglError:
    with pytest.raises(AglError) as caught:
        resolve_program(make_inline_graph_from_files(tmp_path, {"entry": source}))
    return caught.value


def _unnamed(resolved: ResolvedModule) -> dict[int, str]:
    """Each unnamed instance of *resolved*'s module, by node id, with its declaration name."""
    items = static_instance_items(resolved.source.body.items)
    return {item.node_id: declaration_name(item) for item in items if item.name is None}


def _atoms(resolved: ResolvedModule) -> dict[str, BinderKind]:
    return {key[2]: ref.kind for key, ref in resolved.resolved.declarations.items()}


def test_unnamed_instances_are_declared_under_their_spelling(tmp_path: Path) -> None:
    lib = _resolve(tmp_path, "import lib\n()").modules[_LIB_ID]
    assert sorted(_unnamed(lib).values()) == [
        "instance Show[array[#0]]",
        "instance Show[bool]",
        "instance Show[int]",
    ]


def test_every_instance_is_declared_as_an_instance_binding(tmp_path: Path) -> None:
    lib = _resolve(tmp_path, "import lib\n()").modules[_LIB_ID]
    instances = {i.node_id: i for i in static_instance_items(lib.source.body.items)}
    kinds = {ref.decl_node_id: ref.kind for ref in lib.resolved.declarations.values()}
    assert {kinds[node_id] for node_id in instances} == {BinderKind.instance_binding}
    assert len(instances) == 6
    assert lib.resolved.declarations[(_LIB_ID, (), "show-text")].decl_node_id in instances


def test_every_instance_is_exported(tmp_path: Path) -> None:
    lib = _resolve(tmp_path, "import lib\n()").modules[_LIB_ID]
    named = {"show-text", "show-dict", ("Kit", "show-kit")}
    exported = set(lib.exports)
    assert named <= exported
    assert len(exported) >= len(named) + len(_unnamed(lib))


_SPELLINGS = [
    ("instance Show[int]", "instance Show[int]"),
    ("instance   Show[ int ]", "instance Show[int]"),
    ("instance lib::Show[int]", "instance lib::Show[int]"),
    ("instance[A] Show[array[A]]", "instance Show[array[#0]]"),
    ("instance[B] Show[array[B]]", "instance Show[array[#0]]"),
    ("instance[A, B] Show[dict[A, B]]", "instance Show[dict[#0, #1]]"),
    ("instance[B, A] Show[dict[B, A]]", "instance Show[dict[#0, #1]]"),
    ("instance[A] Show[dict[A, A]]", "instance Show[dict[#0, #0]]"),
    ("instance[A] Show[(A) -> A]", "instance Show[#0 -> #0]"),
]


@pytest.mark.parametrize(("declaration", "spelling"), _SPELLINGS)
def test_a_spelling_is_as_written_up_to_parameter_names_and_whitespace(
    tmp_path: Path, declaration: str, spelling: str
) -> None:
    source = f"import lib\nuse lib::Show\n{declaration}\n"
    entry = _resolve(tmp_path, source).modules[ENTRY_ID]
    assert list(_unnamed(entry).values()) == [spelling]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("instance Show[int]", "instance Show[int]"),
        ("instance[A] Show[array[A]]", "instance[B] Show[array[B]]"),
    ],
)
def test_instances_with_one_spelling_in_one_scope_collide(
    tmp_path: Path, first: str, second: str
) -> None:
    error = _rejection(tmp_path, f"{_TRAIT}{first}\n{second}\n")
    assert not isinstance(error, DuplicateDeclarationError)
    assert error.span is not None and error.span.start_line == 5


def test_instances_with_one_spelling_in_different_scopes_do_not_collide(tmp_path: Path) -> None:
    source = f"{_TRAIT}instance Show[int]\nscope Kit\n  instance Show[int]\nend Kit\n"
    program = _resolve(tmp_path, f"import lib\n{source}")
    assert len(_unnamed(program.modules[ENTRY_ID])) == 2


def test_a_spelling_does_not_expand_aliases(tmp_path: Path) -> None:
    source = "import lib\nuse lib::Show\ntype Num = int\ninstance Show[Num]\ninstance Show[int]\n"
    keys = list(_unnamed(_resolve(tmp_path, source).modules[ENTRY_ID]).values())
    assert keys == ["instance Show[Num]", "instance Show[int]"]


@pytest.mark.parametrize(
    "header", ["import lib", "import lib::*", "import lib::Show", "import lib as other"]
)
def test_an_import_route_reaches_every_instance_of_the_module(tmp_path: Path, header: str) -> None:
    reachable = _reachable(tmp_path, f"{header}\n()")
    assert {_UNNAMED_INT, _NAMED_TEXT, _UNNAMED_SCOPED} <= reachable


def test_a_module_that_is_not_imported_reaches_no_instance(tmp_path: Path) -> None:
    assert not any(key[0] == _LIB_ID for key in _reachable(tmp_path, "()"))


def test_hiding_removes_a_named_instance_and_leaves_the_unnamed_ones(tmp_path: Path) -> None:
    reachable = _reachable(tmp_path, "import lib hiding show-text\n()")
    assert _NAMED_TEXT not in reachable
    assert {_UNNAMED_INT, _UNNAMED_SCOPED} <= reachable


def test_use_does_not_change_which_instances_are_reachable(tmp_path: Path) -> None:
    plain = _reachable(tmp_path, "import lib\n()")
    assert _reachable(tmp_path, "import lib\nuse lib::*\n()") == plain
    assert _reachable(tmp_path, "import lib\nuse lib::show-text\n()") == plain


def test_a_local_instance_is_reachable_where_it_is_declared(tmp_path: Path) -> None:
    source = "trait Show[A]\n  def show(x: A) -> text\n\ninstance Show[int]\n()"
    assert (ENTRY_ID, (), "instance Show[int]") in _reachable(tmp_path, source)


def test_walking_an_instance_visits_its_scope_head_members_and_value(tmp_path: Path) -> None:
    resolved = _resolve(tmp_path, "import lib\n()").modules[_LIB_ID]
    visited: list[object] = []
    walk(resolved.source.body, visited.append)
    scoped = [i for i in static_instance_items(resolved.source.body.items) if i.scope_path]
    assert {i.name for i in scoped} == {None, "show-kit"}
    assert all(segment in visited for i in scoped for segment in i.scope_path)
    assert all(i.head in visited for i in scoped)


def test_an_instance_documents_itself_with_doc(tmp_path: Path) -> None:
    resolved = _resolve(tmp_path, "import lib\n()").modules[_LIB_ID]
    instances = list(static_instance_items(resolved.source.body.items))
    documented = next(item for item in instances if declaration_name(item) == "instance Show[int]")
    assert resolved.resolved.attributes.docs[documented.node_id] == "ints"
    assert isinstance(documented, InstanceDef)
    assert any(isinstance(item, InstanceValueDef) for item in instances)


def test_a_named_instance_name_may_not_be_a_reserved_name(tmp_path: Path) -> None:
    source = "trait Show[A]\n  def show(x: A) -> text\n\ninstance print: Show[int]\n"
    assert _rejection(tmp_path, source).span is not None


def test_an_instance_is_only_allowed_at_the_root(tmp_path: Path) -> None:
    source = (
        "trait Show[A]\n  def show(x: A) -> text\n\n"
        "program def main() -> unit =\n  instance Show[int]\n"
    )
    error = _rejection(tmp_path, source)
    assert error.span is not None and error.span.start_line == 5


_TRAIT = "trait Show[A]\n  def show(x: A) -> text\n\n"


def _references(resolved: ResolvedModule, name: str) -> list[BindingRef]:
    """What each ``VarRef`` of *name* in *resolved*'s module resolves to."""
    found: list[BindingRef] = []

    def visit(node: object) -> None:
        if isinstance(node, VarRef) and node.name == name:
            found.append(resolved.resolved.resolution[node.node_id])

    walk(resolved.source.body, visit)
    return found


@pytest.mark.parametrize(
    "form",
    [
        "instance si: Show[int]",
        'instance def si: Show[int] = Show(show = fn (x: int) => "i")',
    ],
)
def test_a_named_instance_resolves_in_its_own_module_root(tmp_path: Path, form: str) -> None:
    source = f"{_TRAIT}{form}\ndef f() = si\n"
    (ref,) = _references(_resolve(tmp_path, source).modules[ENTRY_ID], "si")
    assert (ref.kind, ref.module_id) == (BinderKind.instance_binding, ENTRY_ID)


def test_a_named_instance_resolves_in_its_scope_region(tmp_path: Path) -> None:
    source = f"{_TRAIT}scope Kit\n  instance si: Show[int]\n  def f() = si\nend Kit\n"
    (ref,) = _references(_resolve(tmp_path, source).modules[ENTRY_ID], "si")
    assert (ref.kind, ref.scope_path) == (BinderKind.instance_binding, ("Kit",))


def test_a_named_instance_resolves_across_an_import(tmp_path: Path) -> None:
    resolved = _resolve(tmp_path, "import lib\ndef g() = lib::show-text\n").modules[ENTRY_ID]
    (ref,) = _references(resolved, "show-text")
    assert (ref.kind, ref.module_id) == (BinderKind.instance_binding, _LIB_ID)
