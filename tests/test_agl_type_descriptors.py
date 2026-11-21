"""Program-level type descriptors: table deduplication and IR validation of the operands."""

from __future__ import annotations

import json
import pickle
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from agnette.agl.ir.contracts import (
    ConversionFailureMode,
    DecodeSource,
    JsonContractRequest,
    TextContractRequest,
    TypeDescriptor,
    TypeNodeKind,
    UnitContractRequest,
)
from agnette.agl.ir.ids import DescriptorId, Location, SourceId
from agnette.agl.ir.nodes import (
    IrAsk,
    IrAskRequest,
    IrConstBool,
    IrConstInt,
    IrConstText,
    IrDecode,
    IrExec,
    IrExpr,
    IrSessionAsk,
    IrSessionDefault,
    IrTypeDescriptor,
)
from agnette.agl.ir.program import ExecutableModule, ExecutableProgram, SourceFile
from agnette.agl.ir.validate import InvalidIrError, validate_ir
from agnette.agl.lower.descriptors import merge_table
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.type_derivation import derive_type_tree
from tests.agl.ir_harness import lower_inline_ir, lower_modules, program_nodes

_LOC = Location(source_id=SourceId(0), start_offset=0, end_offset=1, start_line=1, start_col=0)
_AGENT = 'let impl = AgentCommand("impl")\n'


def _ask_descriptors(program: ExecutableProgram) -> list[IrTypeDescriptor]:
    return [
        node.descriptor
        for node in program_nodes(program, IrAsk)
        if isinstance(node.descriptor, IrTypeDescriptor)
    ]


def test_ask_sites_of_one_type_share_one_table_entry() -> None:
    program = lower_inline_ir(
        _AGENT
        + 'let a: int = ask("one", agent = impl)\n'
        + 'let b: int = ask("two", agent = impl)\n'
        + 'let c: text = ask("three", agent = impl)\n()'
    )
    ids = [operand.descriptor_id for operand in _ask_descriptors(program)]
    assert len(ids) == 3
    assert ids[0] == ids[1] != ids[2]
    assert {ids[0], ids[2]} <= set(program.type_descriptors)
    assert all(isinstance(d, TypeDescriptor) for d in program.type_descriptors.values())


def test_every_use_of_a_type_reads_the_same_entry() -> None:
    """Ask, exec, request and cast positions of one type share its single entry."""
    program = lower_inline_ir(
        _AGENT
        + 'let a: int = ask("one", agent = impl)\n'
        + 'let b: int = exec("echo 1")\n'
        + 'let c = "1" as? int\n()'
    )
    operands = [
        node.descriptor
        for node in (*program_nodes(program, IrAsk), *program_nodes(program, IrExec))
        if isinstance(node.descriptor, IrTypeDescriptor)
    ]
    converts = program_nodes(program, IrDecode)
    assert len(operands) == 2 and len(converts) == 1
    assert len({op.descriptor_id for op in operands}) == 1
    assert cast(IrTypeDescriptor, converts[0].descriptor).descriptor_id == operands[0].descriptor_id
    assert sum(1 for d in program.type_descriptors.values() if d.label == "int") == 1


def test_modules_share_descriptor_entries(tmp_path: Path) -> None:
    lib = 'def from-lib() -> int = ask("lib", agent = AgentCommand("impl"))\n'
    entry = "import lib\n" + _AGENT + 'let mine: int = ask("entry", agent = impl)\nlib::from-lib()'
    program = lower_modules(entry, {"lib": lib}, tmp_path)
    assert len({op.descriptor_id for op in _ask_descriptors(program)}) == 1
    assert sum(1 for d in program.type_descriptors.values() if d.label == "int") == 1


def test_unit_and_text_targets_have_descriptors() -> None:
    program = lower_inline_ir(
        _AGENT + 'ask("fire", agent = impl)\nlet t: text = ask("t", agent = impl)'
    )
    labels = {d.label for d in program.type_descriptors.values()}
    assert {"unit", "text"} <= labels


def _lowered_descriptor(source: str, label: str) -> TypeDescriptor:
    program = lower_inline_ir(source)
    return next(d for d in program.type_descriptors.values() if d.label == label)


def test_output_contracts_follow_the_target_type() -> None:
    program = _AGENT + 'let a: int = ask("p", agent = impl)\nlet t: text = ask("t", agent = impl)\n'
    int_descriptor = _lowered_descriptor(program, "int")
    assert isinstance(int_descriptor.output_contract("", is_exec=False), JsonContractRequest)
    assert int_descriptor.output_contract("json", is_exec=True) == int_descriptor.output_contract(
        "", is_exec=False
    )
    text_descriptor = _lowered_descriptor(program, "text")
    assert isinstance(text_descriptor.output_contract("", is_exec=False), TextContractRequest)
    unit_descriptor = _lowered_descriptor(_AGENT + 'ask("fire", agent = impl)\n()', "unit")
    assert unit_descriptor.output_contract("", is_exec=True) == UnitContractRequest()


def test_exec_of_exec_result_is_structured_and_ask_is_not() -> None:
    descriptor = _lowered_descriptor('let r = exec("echo")\n()', "ExecResult")
    structured = descriptor.output_contract("", is_exec=True)
    assert isinstance(structured, TextContractRequest) and structured.structured_exec
    assert isinstance(descriptor.output_contract("", is_exec=False), JsonContractRequest)


def test_unit_and_value_descriptors_hold_each_piece_once() -> None:
    program = _AGENT + 'ask("fire", agent = impl)\nlet a: int = ask("p", agent = impl)\n()'
    unit = _lowered_descriptor(program, "unit")
    assert unit.decode is None and derive_type_tree(unit.term, {}).root.kind is TypeNodeKind.UNIT
    value = _lowered_descriptor(program, "int")
    assert value.decode is not None
    assert value.decode.json_schema == json.dumps(
        json.loads(value.decode.json_schema), sort_keys=True
    )


def _output_operands_of(program: ExecutableProgram, source: str) -> list[tuple[str, bool | None]]:
    """Format/strict-json operands of the asks written in *source*, not in imported modules."""
    entry = {id_ for id_, file in program.sources.items() if file.normalized_text == source}
    return [
        (
            cast(IrConstText, node.format).value,
            None if node.strict_json is None else cast(IrConstBool, node.strict_json).value,
        )
        for node in program_nodes(program, IrAsk)
        if node.location.source_id in entry
    ]


def test_format_and_strict_json_lower_as_written() -> None:
    source = (
        _AGENT
        + 'let a: int = ask("p", agent = impl)\n'
        + 'let b: int = ask("p", agent = impl, format = "json")\n'
        + 'let c: int = ask("p", agent = impl, strict-json = true)\n'
        + 'let d: int = ask("p", agent = impl, format = "json", strict-json = false)\n()'
    )
    assert _output_operands_of(lower_inline_ir(source), source) == [
        ("", None),
        ("json", None),
        ("", True),
        ("json", False),
    ]


def test_merge_rejects_one_key_naming_two_descriptors() -> None:
    first = _lowered_descriptor(_AGENT + 'let a: int = ask("p", agent = impl)', "int")
    other = _lowered_descriptor(_AGENT + 'let a: text = ask("p", agent = impl)', "text")
    table = {DescriptorId("k"): first}
    merge_table(table, {DescriptorId("k"): first})
    with pytest.raises(InvalidIrError):
        merge_table(table, {DescriptorId("k"): other})


def test_validation_rejects_a_codec_that_disagrees_with_its_decode() -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    broken = replace(descriptor, decode=None)
    with pytest.raises(InvalidIrError):
        validate_ir(_program(_askprogram_nodes(operand)[0], {key: broken}), deep=True)


def _program(node: IrExpr, descriptors: dict[DescriptorId, TypeDescriptor]) -> ExecutableProgram:
    return ExecutableProgram(
        entry_module=ENTRY_ID,
        modules={ENTRY_ID: ExecutableModule(module_id=ENTRY_ID, initializers=(node,))},
        symbols={},
        nominals={},
        sources={SourceId(0): SourceFile(display_name="<test>", normalized_text="test")},
        type_descriptors=descriptors,
    )


def _text(value: str) -> IrConstText:
    return IrConstText(location=_LOC, value=value)


def _real_descriptor() -> tuple[DescriptorId, TypeDescriptor]:
    program = lower_inline_ir(_AGENT + 'let a: int = ask("one", agent = impl)')
    return next(
        (key, value) for key, value in program.type_descriptors.items() if value.label == "int"
    )


def _askprogram_nodes(
    descriptor: IrExpr,
    *,
    format: IrExpr | None = None,
    strict_json: IrExpr | None = None,
) -> list[IrExpr]:
    """One node of each descriptor-carrying ask kind, plus an exec."""
    fmt = _text("json") if format is None else format
    retries = IrConstInt(location=_LOC, value=0)
    return [
        IrAsk(
            location=_LOC,
            agent=_text("a"),
            prompt=_text("p"),
            descriptor=descriptor,
            format=fmt,
            strict_json=strict_json,
            parse_error_retries=retries,
            sandbox=None,
            env=_text("e"),
        ),
        IrAskRequest(
            location=_LOC,
            agent=_text("a"),
            prompt=_text("p"),
            descriptor=descriptor,
            format=fmt,
            strict_json=strict_json,
            parse_error_retries=retries,
            sandbox=None,
        ),
        IrSessionAsk(
            location=_LOC,
            session=IrSessionDefault(location=_LOC, env=_text("e")),
            prompt=_text("p"),
            descriptor=descriptor,
            format=fmt,
            strict_json=strict_json,
            parse_error_retries=retries,
        ),
        IrExec(
            location=_LOC,
            command=_text("c"),
            env=_text("e"),
            cwd=_text("d"),
            timeout=_text("t"),
            descriptor=descriptor,
            format=fmt,
            strict_json=strict_json,
            parse_error_retries=retries,
            sandbox=_text("s"),
        ),
    ]


@pytest.mark.parametrize("index", range(4))
def test_validation_accepts_registered_descriptor_with_operands(index: int) -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    strict = IrConstBool(location=_LOC, value=True)
    node = _askprogram_nodes(operand, strict_json=strict)[index]
    validate_ir(_program(node, {key: descriptor}), deep=True)


@pytest.mark.parametrize("index", range(4))
def test_validation_rejects_unregistered_descriptor(index: int) -> None:
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=DescriptorId("missing"))
    node = _askprogram_nodes(operand)[index]
    with pytest.raises(InvalidIrError):
        validate_ir(_program(node, {}), deep=True)


@pytest.mark.parametrize("index", range(4))
def test_validation_walks_the_format_and_strict_json_operands(index: int) -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    bad = IrTypeDescriptor(location=_LOC, descriptor_id=DescriptorId("missing"))
    for node in (
        _askprogram_nodes(operand, format=bad)[index],
        _askprogram_nodes(operand, strict_json=bad)[index],
    ):
        with pytest.raises(InvalidIrError):
            validate_ir(_program(node, {key: descriptor}), deep=True)


def test_validation_requires_a_registered_descriptor_on_decode() -> None:
    key, descriptor = _real_descriptor()

    def decode(descriptor_id: DescriptorId) -> IrDecode:
        return IrDecode(
            location=_LOC,
            value=_text("1"),
            descriptor=IrTypeDescriptor(location=_LOC, descriptor_id=descriptor_id),
            source=DecodeSource.TEXT,
            source_label="text",
            failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
        )

    validate_ir(_program(decode(key), {key: descriptor}), deep=True)
    with pytest.raises(InvalidIrError):
        validate_ir(_program(decode(DescriptorId("missing")), {key: descriptor}), deep=True)


@pytest.mark.parametrize("is_exec", [False, True])
def test_descriptor_codec_is_the_types_default_codec(is_exec: bool) -> None:
    program = _AGENT + (
        'let t: text = ask("t", agent = impl)\n'
        'let a: array[int] = ask("a", agent = impl)\n'
        'ask("fire", agent = impl)\n()'
    )
    assert {
        label: _lowered_descriptor(program, label).codec for label in ("text", "array[int]", "unit")
    } == {"text": "text", "array[int]": "json", "unit": "none"}
    text_contract = _lowered_descriptor(program, "text").output_contract("", is_exec=is_exec)
    assert isinstance(text_contract, TextContractRequest) and not text_contract.structured_exec
    assert isinstance(
        _lowered_descriptor(program, "array[int]").output_contract("", is_exec=is_exec),
        JsonContractRequest,
    )


def test_validation_rejects_a_codec_that_disagrees_with_the_decode_recipe() -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    node = _askprogram_nodes(operand)[0]
    with pytest.raises(InvalidIrError):
        validate_ir(_program(node, {key: replace(descriptor, codec="none")}), deep=True)


def test_merge_keeps_the_first_object_of_an_equal_entry() -> None:
    first = _lowered_descriptor(_AGENT + 'let a: int = ask("p", agent = impl)', "int")
    equal = replace(first)
    assert equal is not first and equal == first
    table = {DescriptorId("k"): first}
    merge_table(table, {DescriptorId("k"): equal, DescriptorId("new"): equal})
    assert table[DescriptorId("k")] is first
    assert table[DescriptorId("new")] is equal


def test_equal_descriptors_hash_alike_and_survive_pickling() -> None:
    first = _lowered_descriptor(_AGENT + 'let a: int = ask("p", agent = impl)', "int")
    equal = replace(first)
    assert equal is not first and hash(equal) == hash(first)
    revived = pickle.loads(pickle.dumps(first))
    assert revived == first and hash(revived) == hash(first)


def _unit_descriptor() -> tuple[DescriptorId, TypeDescriptor]:
    program = lower_inline_ir(_AGENT + 'ask("fire", agent = impl)\n()')
    return next((key, d) for key, d in program.type_descriptors.items() if d.label == "unit")


def test_validation_requires_a_decode_recipe_on_decode() -> None:
    key, descriptor = _unit_descriptor()
    node = IrDecode(
        location=_LOC,
        value=_text("1"),
        descriptor=IrTypeDescriptor(location=_LOC, descriptor_id=key),
        source=DecodeSource.TEXT,
        source_label="text",
        failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
    )
    with pytest.raises(InvalidIrError):
        validate_ir(_program(node, {key: descriptor}), deep=True)


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("fmt", ["", "json"])
def test_validation_accepts_constant_formats_the_descriptor_selects(index: int, fmt: str) -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    node = _askprogram_nodes(operand, format=_text(fmt))[index]
    validate_ir(_program(node, {key: descriptor}), deep=True)


@pytest.mark.parametrize("index", range(4))
def test_validation_rejects_a_constant_format_the_descriptor_does_not_select(index: int) -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    node = _askprogram_nodes(operand, format=_text("text"))[index]
    with pytest.raises(InvalidIrError):
        validate_ir(_program(node, {key: descriptor}), deep=True)


def test_validation_rejects_a_constant_format_on_a_unit_descriptor() -> None:
    key, descriptor = _unit_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    with pytest.raises(InvalidIrError):
        validate_ir(
            _program(_askprogram_nodes(operand, format=_text("json"))[0], {key: descriptor}),
            deep=True,
        )


def test_validation_judges_a_structured_exec_format_by_the_descriptor() -> None:
    key, int_descriptor = _real_descriptor()
    descriptor = replace(int_descriptor, structured_exec=True)
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    exec_node = _askprogram_nodes(operand, format=_text(""))[3]
    validate_ir(_program(exec_node, {key: descriptor}), deep=True)
    for node in (
        _askprogram_nodes(operand, format=_text("text"))[3],
        _askprogram_nodes(
            operand, format=_text(""), strict_json=IrConstBool(location=_LOC, value=True)
        )[3],
    ):
        with pytest.raises(InvalidIrError):
            validate_ir(_program(node, {key: descriptor}), deep=True)
    ask = _askprogram_nodes(operand, format=_text("text"))[0]
    with pytest.raises(InvalidIrError):
        validate_ir(_program(ask, {key: descriptor}), deep=True)


def test_validation_judges_a_constant_strict_json_by_the_descriptor() -> None:
    key, json_descriptor = _real_descriptor()
    descriptor = replace(json_descriptor, codec="text")
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    for index in range(4):
        node = _askprogram_nodes(
            operand, format=_text(""), strict_json=IrConstBool(location=_LOC, value=True)
        )[index]
        with pytest.raises(InvalidIrError):
            validate_ir(_program(node, {key: descriptor}), deep=True)
        node = _askprogram_nodes(
            operand, format=_text(""), strict_json=IrConstBool(location=_LOC, value=False)
        )[index]
        validate_ir(_program(node, {key: descriptor}), deep=True)


@pytest.mark.parametrize("index", range(4))
def test_validation_rejects_constants_of_the_wrong_type_in_output_operands(index: int) -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    for node in (
        _askprogram_nodes(operand, format=IrConstInt(location=_LOC, value=1))[index],
        _askprogram_nodes(operand, strict_json=_text("true"))[index],
    ):
        with pytest.raises(InvalidIrError):
            validate_ir(_program(node, {key: descriptor}), deep=True)


def test_validation_leaves_non_constant_output_operands_unconstrained() -> None:
    key, descriptor = _real_descriptor()
    operand = IrTypeDescriptor(location=_LOC, descriptor_id=key)
    node = _askprogram_nodes(operand, format=operand, strict_json=operand)[0]
    validate_ir(_program(node, {key: descriptor}), deep=True)


@pytest.mark.parametrize("deep", [False, True])
def test_validation_leaves_a_non_literal_descriptor_operand_unchecked(deep: bool) -> None:
    ask = _askprogram_nodes(_text("computed"), format=_text("anything"))[0]
    decode = IrDecode(
        location=_LOC,
        value=_text("1"),
        descriptor=_text("computed"),
        source=DecodeSource.TEXT,
        source_label="text",
        failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
    )
    for node in (ask, decode):
        validate_ir(_program(node, {}), deep=deep)


def test_option_conflicts_follow_the_descriptors_codec() -> None:
    source = _AGENT + 'let a: int = ask("p", agent = impl)\nlet t: text = ask("t", agent = impl)\n'
    number = _lowered_descriptor(source, "int")
    text = _lowered_descriptor(source, "text")
    for fmt, strict in (("", None), ("json", None), ("", False), ("json", True)):
        assert number.option_conflict(fmt, strict, is_exec=False) is None
    assert number.option_conflict("text", None, is_exec=False) is not None
    assert number.option_conflict("yaml", None, is_exec=False) is not None
    assert text.option_conflict("text", False, is_exec=True) is None
    assert text.option_conflict("json", None, is_exec=True) is not None
    assert text.option_conflict("", True, is_exec=True) is not None


def test_option_conflicts_of_unit_reject_any_option() -> None:
    unit = _lowered_descriptor(_AGENT + 'ask("fire", agent = impl)\n()', "unit")
    assert unit.option_conflict("", None, is_exec=False) is None
    assert unit.option_conflict("", False, is_exec=True) is None
    assert unit.option_conflict("json", None, is_exec=False) is not None
    assert unit.option_conflict("", True, is_exec=True) is not None


def test_option_conflicts_of_a_structured_exec_reject_any_option() -> None:
    descriptor = _lowered_descriptor('let r = exec("echo")\n()', "ExecResult")
    assert descriptor.option_conflict("", False, is_exec=True) is None
    assert descriptor.option_conflict("text", None, is_exec=True) is not None
    assert descriptor.option_conflict("", True, is_exec=True) is not None
    assert descriptor.option_conflict("json", None, is_exec=False) is None
