"""Declaration coverage for methods on built-in receiver types."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.modules.roots import RootSet
from agnette.agl.parser.parser import parse_program
from agnette.agl.pipeline import PreparedProgram
from agnette.agl.semantics.types import ArrayType, DictType, IntType, TextType, TypeVarType
from agnette.agl.syntax.nodes import FuncDef
from agnette.agl.typecheck.env import FunctionSignature
from agnette.agl.typecheck.program import CheckedProgram


def _prepare_stdlib_module(tmp_path: Path, module: str, source: str) -> PreparedProgram:
    root = tmp_path / "stdlib"
    module_path = root / f"{module}.agl"
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text(source, encoding="utf-8")
    if "extern def" in source:
        module_path.with_suffix(".py").write_text("", encoding="utf-8")
    return PipelineDriver.prepare_program(
        f"import {module}\nprogram def main() -> unit = ()\n",
        roots=RootSet(roots=frozenset({root})),
        default_stdlib=False,
    )


def _rejected_spans(prepared: PreparedProgram) -> list[tuple[str, int, int, int]]:
    """Check *prepared* and return each error's source file name and one-line span."""
    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )
    assert discovery.checked is None
    assert all(d.line == d.end_line for d in discovery.diagnostics)
    return [
        (Path(d.source_label).name, d.line, d.column, d.end_column) for d in discovery.diagnostics
    ]


@pytest.mark.parametrize(
    ("source", "end_column"),
    (
        ("def array[int]::copy(self) -> array[int] = self\n", 15),
        ("def dict[text, array[int]]::copy(self) -> unit = ()\n", 27),
        ("def bytes[int]::copy(self) -> unit = ()\n", 15),
    ),
)
def test_invalid_builtin_method_receivers_are_rejected(source: str, end_column: int) -> None:
    prepared = PipelineDriver.prepare_program(source, default_stdlib=False)

    assert _rejected_spans(prepared) == [("<code>", 1, 5, end_column)]


@pytest.mark.parametrize("receiver", ("array", "dict"))
def test_bare_generic_scope_is_not_a_builtin_receiver_head(receiver: str) -> None:
    prepared = PipelineDriver.prepare_program(
        f"def {receiver}::copy(self) -> int = 0\nprogram def main() -> unit = ()\n",
        default_stdlib=False,
    )

    assert _rejected_spans(prepared) == [("<code>", 1, 5, 5 + len(receiver))]


def _signature_for(checked: CheckedProgram, module_path: str) -> FunctionSignature:
    module = next(
        module
        for module_id, module in checked.modules.items()
        if module_id.path_str() == module_path
    )
    declaration = module.resolved.program.body.items[0]
    assert isinstance(declaration, FuncDef)
    signature = module.type_env.get_function_signature_by_node_id(declaration.node_id)
    assert signature is not None
    return signature


@pytest.mark.parametrize(
    ("module", "source"),
    (
        ("std/array", "def array[E]::ordinary(self) -> array[E] = self\n"),
        ("std/array", "builtin def array[E]::copy(self) -> array[E]\n"),
        ("std/array", "extern def array[E]::external(self) -> array[E]\n"),
        ("std/dict", "def dict[text, V]::ordinary(self) -> dict[text, V] = self\n"),
        ("std/dict", "builtin def dict[text, V]::copy(self) -> dict[text, V]\n"),
        ("std/dict", "extern def dict[text, V]::external(self) -> dict[text, V]\n"),
        ("std/text", "def text::ordinary(self) -> text = self\n"),
        ("std/text", "builtin def text::copy(self) -> text\n"),
        ("std/text", "extern def text::external(self) -> text\n"),
        ("std/json", "def json::ordinary(self) -> json = self\n"),
        ("std/json", "builtin def json::copy(self) -> json\n"),
        ("std/json", "extern def json::external(self) -> json\n"),
        ("std/math", "def int::ordinary(self) -> int = self\n"),
        ("std/math", "builtin def int::copy(self) -> int\n"),
        ("std/math", "extern def int::external(self) -> int\n"),
        ("std/math", "def decimal::ordinary(self) -> decimal = self\n"),
        ("std/math", "builtin def decimal::copy(self) -> decimal\n"),
        ("std/math", "extern def decimal::external(self) -> decimal\n"),
        ("std/math", "def bool::ordinary(self) -> bool = self\n"),
        ("std/math", "builtin def bool::copy(self) -> bool\n"),
        ("std/math", "extern def bool::external(self) -> bool\n"),
    ),
)
def test_owning_stdlib_modules_accept_builtin_method_declarations(
    tmp_path: Path, module: str, source: str
) -> None:
    prepared = _prepare_stdlib_module(tmp_path, module, source)

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics


def test_builtin_receiver_declaration_accepts_any_module(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/math",
        "def array[E]::wrong-owner(self) -> array[E] = self\n",
    )

    assert prepared.resolved is not None, prepared.diagnostics

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics


def test_builtin_receiver_host_declaration_requires_a_supported_route(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/text",
        "builtin def text::host(self) -> text\n",
    )

    assert _rejected_spans(prepared) == [("text.agl", 1, 1, 37)]


@pytest.mark.parametrize(
    "source",
    ("builtin def int::print(self) -> json\n", "builtin def int::copy(self) -> decimal\n"),
)
def test_builtin_receiver_host_declaration_must_match_its_route(
    tmp_path: Path, source: str
) -> None:
    prepared = _prepare_stdlib_module(tmp_path, "std/math", source)

    assert _rejected_spans(prepared) == [("math.agl", 1, 1, len(source))]


def test_builtin_receiver_wildcard_uses_a_private_rigid_type_parameter(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/array",
        "def array[_]::count(self) -> int = 0\n",
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics
    signature = _signature_for(discovery.checked, "std/array")
    (type_parameter,) = signature.type_params
    assert type_parameter.startswith("__method_type_slot_")
    assert signature.params[0].type == ArrayType(TypeVarType(type_parameter))


def test_unknown_applied_receiver_uses_its_head_name_as_its_scope() -> None:
    (declaration,) = parse_program("def bytes[E]::copy(self) -> unit = ()\n").body.items
    assert isinstance(declaration, FuncDef)

    assert tuple(segment.name for segment in declaration.scope_path) == ("bytes",)


def test_unknown_applied_receiver_is_rejected_at_its_head(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/array",
        "def bytes[E]::copy(self) -> unit = ()\n",
    )

    assert prepared.resolved is None
    (diagnostic,) = prepared.diagnostics
    assert (diagnostic.line, diagnostic.column, diagnostic.end_column) == (1, 5, 13)


@pytest.mark.parametrize(
    ("alias", "rejected_at"),
    [("  type array[T] = int\n\n", [(4, 7, 15)]), ("", [])],
    ids=["beside-an-own-alias", "alone"],
)
def test_a_method_beneath_an_own_alias_named_as_a_builtin_type_is_rejected(
    alias: str, rejected_at: list[tuple[int, int, int]]
) -> None:
    """A region's own alias named ``array`` takes a sibling head: nothing is declared beneath it.

    Alone, the same head is the builtin receiver.
    """
    prepared = PipelineDriver.prepare_program(
        f"scope region\n{alias}  def array[E]::constant(self) -> int = 1\nend region\n",
        default_stdlib=False,
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert (discovery.checked is None) == bool(rejected_at)
    assert [(d.line, d.column, d.end_column) for d in discovery.diagnostics] == rejected_at


def test_generic_builtin_receiver_binds_its_receiver_slot(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/array",
        "def array[E]::map[U](self, f: (E) -> U) -> array[U] = []\n",
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics
    signature = _signature_for(discovery.checked, "std/array")
    assert signature.params[0].type == ArrayType(TypeVarType("E"))
    assert signature.result == ArrayType(TypeVarType("U"))


def test_builtin_dict_receiver_wildcard_uses_a_private_rigid_type_parameter(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/dict",
        "def dict[text, _]::size(self) -> int = 0\n",
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics
    signature = _signature_for(discovery.checked, "std/dict")
    (type_parameter,) = signature.type_params
    assert type_parameter.startswith("__method_type_slot_")
    assert signature.params[0].type == DictType(TextType(), TypeVarType(type_parameter))


def test_generic_dict_receiver_binds_its_value_slot(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/dict",
        "def dict[text, V]::size(self) -> int = 0\n",
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics
    signature = _signature_for(discovery.checked, "std/dict")
    assert signature.params[0].type == DictType(TextType(), TypeVarType("V"))


def test_scalar_builtin_receiver_may_be_declared_in_a_named_region() -> None:
    prepared = PipelineDriver.prepare_program(
        "scope Ext\n"
        "  def int::twice(self) -> int = self + self\n"
        "end Ext\n\n"
        "program def main() -> unit =\n"
        "  let _: int = (1).twice()\n",
        default_stdlib=False,
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics


def test_scalar_builtin_receiver_has_its_declared_type(tmp_path: Path) -> None:
    prepared = _prepare_stdlib_module(
        tmp_path,
        "std/math",
        "builtin def int::copy(self) -> int\n",
    )

    discovery = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).discover_programs(
        prepared
    )

    assert discovery.checked is not None, discovery.diagnostics
    signature = _signature_for(discovery.checked, "std/math")
    assert signature.params[0].type == IntType()
