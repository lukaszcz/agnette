"""Selection-table coverage for methods on built-in receiver types."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.modules.ids import ENTRY_ID, STD_PRELUDE_ID, ModuleId
from agnette.agl.modules.roots import RootSet
from agnette.agl.semantics.type_table import MethodDef, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DecimalType,
    DictType,
    FunctionType,
    IntType,
    JsonType,
    TextType,
    Type,
    UnitType,
)
from agnette.agl.semantics.values import IntValue
from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._agl_helpers import agl_std_package_roots, preflight_arguments
from tests.agl.ir_harness import evaluate_ir_graph, evaluate_ir_output, run_inline_ir

_FIXTURE_STDLIB = Path(__file__).parent / "agl" / "program_modules" / "builtin_method_stdlib"
_FIXTURE_ROOTS = RootSet(roots=frozenset(), stdlib_roots=frozenset({_FIXTURE_STDLIB}))


@pytest.mark.parametrize(
    ("constructor", "receiver"),
    (
        ("array", ArrayType(IntType())),
        ("dict", DictType(TextType(), TextType())),
        ("text", TextType()),
        ("json", JsonType()),
        ("int", IntType()),
        ("decimal", DecimalType()),
        ("bool", BoolType()),
    ),
)
def test_builtin_method_table_selects_by_receiver_constructor(
    constructor: str, receiver: Type
) -> None:
    table = TypeTable()
    method = MethodDef(
        module_id=ModuleId(("std", "test")),
        scope_path=(constructor,),
        name="selected",
        decl_node_id=1,
        signature=FunctionType(params=(receiver,), result=IntType()),
        receiver_type_param_arity=1 if constructor in {"array", "dict"} else 0,
    )

    table.register_builtin_method(constructor, method)

    assert table.method_candidates(receiver, "selected") == (method,)
    assert table.method_candidates(UnitType(), "selected") == ()

    merged = TypeTable()
    merged.merge_from(table)
    assert merged.method_candidates(receiver, "selected") == (method,)


def test_prelude_exposes_receiver_methods_by_route_and_by_dot() -> None:
    output = evaluate_ir_output(
        "program def main() -> unit =\n"
        '  print(text::trim(" value "))\n'
        "  print(array::size([1, 2, 3]))\n"
        "  print(int::abs(-1))\n"
        '  print(" value ".trim())\n'
        "  print([1, 2, 3].size())\n"
        "  print((-1).abs())\n"
    )

    assert output.splitlines() == ["value", "3", "1"] * 2


@pytest.mark.parametrize(
    ("source", "owner_import", "column"),
    (
        ("def get-size() -> int = [1].size()\n", "std/array", 25),
        ('def get-trimmed() -> text = " value ".trim()\n', "std/text", 29),
        ("def get-absolute() -> int = (-1).abs()\n", "std/math", 29),
    ),
)
def test_receiver_methods_require_an_import_without_the_prelude(
    source: str, owner_import: str, column: int
) -> None:
    unavailable = PipelineDriver.prepare_program(source, default_stdlib=False)

    rejected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        unavailable
    )

    assert rejected.checked is None
    assert [(d.line, d.column) for d in rejected.diagnostics] == [(1, column)]

    available = PipelineDriver.prepare_program(
        f"import {owner_import}\n{source}", default_stdlib=False
    )
    selected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        available
    )

    assert selected.checked is not None, selected.diagnostics


def test_local_receiver_scope_coexists_with_the_prelude_reexport() -> None:
    output = evaluate_ir_output(
        "scope text\n"
        "  def shout(value: text) -> text = value.upper()\n"
        "end text\n"
        "\n"
        "program def main() -> unit =\n"
        '  print(text::shout("value"))\n'
        '  print(text::trim(" value "))\n'
    )

    assert output == "VALUE\nvalue\n"


@pytest.mark.parametrize("hidden", ("text", "text::trim"))
def test_prelude_hiding_receiver_scope_routes_resolves(hidden: str) -> None:
    prepared = PipelineDriver.prepare_program(
        f"import std/prelude::* hiding {hidden}\ndef value() -> unit = ()\n"
    )

    assert prepared.resolved is not None, prepared.diagnostics


@pytest.mark.parametrize(
    "entry",
    [
        """\
import shapes::*

scope Shape
  def text::area(self) -> int = self.side
end Shape

let area = Shape::text(3).area()
""",
        """\
import shapes
import shapes::{Shape::Box as text}

def text::area(self) -> int = self.side

let area = shapes::Shape::Box(3).area()
""",
    ],
    ids=["beneath-its-enum", "renamed"],
)
def test_an_enum_member_named_like_a_built_in_type_takes_methods(
    tmp_path: Path, entry: str
) -> None:
    shapes = "enum Shape\n  | text(side: int)\n  | Box(side: int)\n"
    assert evaluate_ir_graph(entry, {"shapes": shapes}, tmp_path)["area"] == IntValue(3)


def test_prelude_hiding_a_method_keeps_other_receiver_methods_visible() -> None:
    visible = PipelineDriver.prepare_program(
        'import std/prelude::* hiding text::trim\ndef value() -> int = "value".size()\n',
        roots=agl_std_package_roots(),
    )
    selected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        visible
    )

    assert selected.checked is not None, selected.diagnostics

    hidden = PipelineDriver.prepare_program(
        'import std/prelude::* hiding text::trim\ndef value() -> text = " value ".trim()\n',
        roots=agl_std_package_roots(),
    )
    rejected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        hidden
    )

    assert rejected.checked is None
    assert [(d.line, d.column) for d in rejected.diagnostics] == [(2, 23)]


def _run_with_fixture_stdlib(source: str) -> str:
    result, output = run_inline_ir(source, roots=_FIXTURE_ROOTS)
    assert result.ok, result.diagnostics
    return output


def test_builtin_direct_method_calls_select_the_receiver_scope_method() -> None:
    # The fixture's ``array::size`` returns 2 for any array.
    source = "program def main() -> unit =\n  print([1].size())\n  print(array::size([1]))\n"
    assert _run_with_fixture_stdlib(source) == "2\n2\n"


def test_builtin_receiver_host_methods_behave_as_values() -> None:
    output = _run_with_fixture_stdlib(
        "program def main() -> unit =\n"
        "  let emit = true.print\n"
        '  let show = "x".render\n'
        "  let clone = [[1]].copy\n"
        "  let shallow = decimal::shallow-copy\n"
        "  let copied = clone()\n"
        "  copied[0][0] := 9\n"
        "  emit()\n"
        "  print(show())\n"
        "  print(copied)\n"
        "  print(shallow(1.5))\n"
    )

    assert output == 'true\n"x"\n[[9]]\n1.5\n'


def test_builtin_receiver_copy_method_copies_deeply() -> None:
    output = _run_with_fixture_stdlib(
        "program def main() -> unit =\n"
        "  let xs = [[1]]\n"
        "  let ys = xs.copy()\n"
        "  ys[0][0] := 9\n"
        "  print(xs)\n"
        "  print(ys)\n"
    )

    assert output == "[[1]]\n[[9]]\n"


def test_generic_unbound_builtin_method_calls_infer_or_accept_receiver_type_args() -> None:
    output = _run_with_fixture_stdlib(
        "program def main() -> unit =\n"
        "  let inferred: array[int] = array::copy([1])\n"
        "  let explicit = array::copy::[int]([2])\n"
        "  print(inferred)\n"
        "  print(explicit)\n"
    )

    assert output == "[1]\n[2]\n"


def test_generic_unbound_builtin_method_rejects_too_many_type_args() -> None:
    result, _ = run_inline_ir(
        "program def main() -> unit = array::copy::[int, text]([1])\n", roots=_FIXTURE_ROOTS
    )

    assert not result.ok
    assert [(d.line, d.column) for d in result.diagnostics] == [(1, 30)]


@pytest.mark.parametrize(
    ("receiver", "method", "argument", "receiver_call"),
    (
        ("array", "first", "[7]", "[8].first()"),
        ("dict", "value", '{"value": 7}', '{"value": 8}.value()'),
    ),
)
def test_applied_receiver_scope_is_reexportable_and_selectable_by_route(
    tmp_path: Path, receiver: str, method: str, argument: str, receiver_call: str
) -> None:
    (tmp_path / "facade.agl").write_text(
        f"export std/{receiver}::{{{receiver}}}\n", encoding="utf-8"
    )
    result, output = run_inline_ir(
        f"import facade::{{{receiver}}}\n"
        "program def main() -> unit =\n"
        f"  print({receiver}::{method}({argument}))\n"
        f"  print({receiver_call})\n",
        roots=RootSet(roots=frozenset({tmp_path}), stdlib_roots=_FIXTURE_ROOTS.stdlib_roots),
    )

    assert result.ok, result.diagnostics
    assert output == "7\n8\n"


def test_prelude_method_modules_are_inferred_before_consumers() -> None:
    """Prelude scope exports make method modules ordinary dependencies."""
    prepared = PipelineDriver.prepare_program(
        "def generic-first[E](values: array[E]) = values.first()\n"
        "program def main() = print(generic-first([9]))\n",
        roots=_FIXTURE_ROOTS,
    )

    assert prepared.resolved is not None, prepared.diagnostics
    graph = prepared.resolved.graph
    component_index = {
        mid: index for index, component in enumerate(graph.sccs) for mid in component
    }
    assert ModuleId.from_path("std/array") in graph.adjacency[STD_PRELUDE_ID]
    assert component_index[ModuleId.from_path("std/array")] < component_index[ENTRY_ID]

    selected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert selected.checked is not None, selected.diagnostics


def test_method_modules_reached_through_source_imports_wire_their_externs(
    tmp_path: Path,
) -> None:
    """A method module reached only through an intermediary import still wires."""
    stdlib = tmp_path / "stdlib"
    std = stdlib / MODULE_TREE_DIRNAME
    std.mkdir(parents=True)
    (std / "prelude.agl").write_text(
        "export std/math::{int}\n\nbuiltin def print[T](@arg-pos value: T) -> unit\n"
    )
    (std / "math.agl").write_text(
        "extern def helper() -> int\ndef int::external(self) -> int = helper()\n"
    )
    (std / "math.py").write_text("def helper():\n    return 3\n")
    (tmp_path / "bridge.agl").write_text("import std/math\n")

    prepared = PipelineDriver.prepare_program(
        "import bridge\nprogram def main() -> unit = ()\n",
        roots=RootSet(roots=frozenset({tmp_path}), stdlib_roots=frozenset({stdlib})),
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    discovery = runtime.discover_programs(prepared)

    assert prepared.resolved is not None, prepared.diagnostics
    assert ModuleId.from_path("std/math") in prepared.resolved.graph.adjacency[STD_PRELUDE_ID]
    assert discovery.compiled is not None, discovery.diagnostics
    (program,) = discovery.programs
    preflight = preflight_arguments(runtime, prepared, program)
    assert preflight.result.ok, preflight.result.diagnostics


def test_receiver_methods_are_available_but_owning_module_free_functions_are_not() -> None:
    prepared = PipelineDriver.prepare_program(
        'program def main() -> unit = print("value".surround("[", "]"))\n',
        roots=_FIXTURE_ROOTS,
    )

    selected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert selected.checked is not None, selected.diagnostics

    unavailable = PipelineDriver.prepare_program(
        "program def main() -> unit = unavailable()\n",
        roots=_FIXTURE_ROOTS,
    )
    rejected = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        unavailable
    )

    assert rejected.checked is None
    assert [(d.line, d.column) for d in rejected.diagnostics] == [(1, 30)]


@pytest.mark.parametrize(
    ("call", "suggested"),
    [
        ("[1].siz()", "size"),
        ('{"a": 1}.sizee()', "size"),
        ('"a".start-with("a")', "starts-with"),
        ("(1).signum()", "sign"),
    ],
)
def test_a_misspelled_method_is_reported_with_the_receivers_closest_one(
    call: str, suggested: str
) -> None:
    result = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).run(
        f"program def main() -> unit = print({call})", check_only=True
    )

    [diagnostic] = result.diagnostics
    assert (diagnostic.line, diagnostic.column) == (1, 36)
    assert f"'{suggested}'" in diagnostic.message
