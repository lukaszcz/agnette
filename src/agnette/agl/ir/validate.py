"""Structural IR validator for the AgL typeless execution IR.

Two tiers (validate_ir runs ONLY when explicitly called):

- **cheap** — node-local structural invariants that need no cross-reference tables
  (a direct call reads only its callee's leading-operand count from ``program.functions``):
    * Location fields: ``start_offset >= 0``, ``start_line >= 1``,
      ``start_col >= 0``, ``start_offset <= end_offset``.
    * ``IrSequence`` and ``IrBlock`` must be non-empty.
    * An ``IrTry`` with no handlers has a finalizer.

- **deep** — cheap checks PLUS cross-reference checks against the
  ``ExecutableProgram`` tables:
    1. ``program.entry_module`` exists in ``program.modules``; each
       ``ExecutableModule.module_id`` equals its dict key.
    2. Each ``program.symbols`` entry: ``descriptor.symbol_id`` equals its
       key; ``descriptor.owner``, when a ``ModuleId``, exists in
       ``program.modules``; a ``FunctionId`` owner must exist in the
       functions table.
    3. Each ``program.nominals`` entry: ``descriptor.nominal`` equals its key.
       An EXCEPTION descriptor's ``base`` is ``None`` or an EXCEPTION
       descriptor present in the table, and the base chain is acyclic;
       RECORD and ENUM descriptors have ``base is None``.
    4. Every ``SymbolId`` referenced by ``IrLoad``/``IrBind``/``IrAssign``
       exists in ``program.symbols``.
    5. The root symbol of every ``IrAssign`` is mutable (``mutable=True``).
    6. Every ``Location`` on every node: its ``source_id`` is
       ``HOST_SOURCE_ID`` or exists in ``program.sources``; and
       ``0 <= start_offset <= end_offset <= len(normalized_text)``.
    7. ``program.functions`` contains every callable descriptor. A reference
       from ``IrMakeClosure``/``IrDirectCall`` (or a symbol owner) must resolve
       there; extern boundary contracts are checked for internal consistency
       (registered nominals, type-variable positions matching their declared
       type parameters). A direct call to an extern leads with one
       ``IrTypeDescriptor``, ``IrComposeDescriptor``, or a load or ``IrField`` projection of
       evidence per written ``Decodable`` entry, a direct call to an evidence-taking function leads
       with one operand of any kind per ``evidence_count``, and no
       ``IrLoad`` reads the function symbol of a function taking leading operands (an extern
       with ``Decodable`` entries, an evidence-taking function). Every
       ``IrTypeDescriptor`` names an entry of ``program.type_descriptors`` and every
       ``IrComposeDescriptor`` an entry of ``program.descriptor_templates`` with as many
       parameters as arguments; a descriptor's decode recipes and type tree reference only
       their own definitions and registered nominals, and every term of a descriptor,
       template or shape names nominals that have a shape, applied to the right number of
       arguments.
    8. Every non-engine module-qualified ``IrBuiltinLoad``/``IrBuiltinStore``
       and declared builtin-default key identifies a loaded host-backed binding
       declaration, including its scope path. Canonical root ``std/config``
       engine keys (structured or string) are valid independently.
    9. Every ``IrField`` nominal is registered, field-bearing, and declares
       its projected field (on at least one enum payload shape for enums).
       Every ``IrFieldSet`` targets a declared mutable field of a registered
       record nominal.
    10. ``program_symbols`` and ``program_functions`` form a one-to-one, bidirectional index of
        linked ``program def`` entries with registered symbols and ``IrFunctionBody`` functions;
        when present, ``synthetic_main_symbol`` resolves through ``program_functions`` to exactly
        one marked synthetic ``FunctionDescriptor``.
    11. ``program_signatures`` is keyed by exactly the ``program_functions``
        symbols, and each entry's parameter count and required-ness agree
        with its function descriptor's own declared parameters.
    12. ``program_configs`` is sparse over ``program_functions`` symbols, with
        no duplicate target per entry, each ``std/config``-rooted target names
        a known engine setting, and each value expression validates.
    13. Each ``tests`` entry names a function with an ``IrFunctionBody``, taking one
        parameter when the entry carries cases and none otherwise; each case expression
        validates.

The expression dispatcher uses a closed structural ``match`` with a final
``assert_never(node)`` arm so that adding an ``IrExpr`` variant in a
future change without a validator arm produces a mypy exhaustiveness error.

``validate_ir`` raises ``InvalidIrError`` on the *first* violation found.

A caller may name modules whose own IR it already validated against identical tables;
their initializers and function bodies are not walked again, their table entries are.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeVar, assert_never, cast

from agnette.agl.ir.builtin_vars import BuiltinVarKey, is_engine_builtin_var_key
from agnette.agl.ir.contracts import (
    ArrayDecode,
    ArrayEncode,
    ConversionFailureMode,
    DecodeSchema,
    DictDecode,
    DictEncode,
    EncodeDefinition,
    EncodeSchema,
    EnumDecode,
    EnumEncode,
    ExceptionEncode,
    FieldDecode,
    FieldEncode,
    JsonEncoding,
    RecordDecode,
    RecordEncode,
    RefDecode,
    RefEncode,
    ScalarDecode,
    ScalarEncode,
    TypeDescriptor,
    TypeParameterEncode,
    forwarded_encode_key,
)
from agnette.agl.ir.ids import (
    HOST_SOURCE_ID,
    FunctionId,
    Location,
    NominalId,
    SourceId,
    SymbolId,
)
from agnette.agl.ir.nodes import (
    IrAnd,
    IrArith,
    IrAsk,
    IrAskRequest,
    IrAssign,
    IrBind,
    IrBlock,
    IrBreak,
    IrBuiltinLoad,
    IrBuiltinStore,
    IrCase,
    IrCaseArm,
    IrCatchHandler,
    IrCoerce,
    IrCompare,
    IrCompletions,
    IrComposeDescriptor,
    IrConstBool,
    IrConstDecimal,
    IrConstInt,
    IrConstJsonNull,
    IrConstText,
    IrConstUnit,
    IrContains,
    IrContinue,
    IrConvert,
    IrCopyValue,
    IrDecode,
    IrDerivedEvidence,
    IrDirectCall,
    IrExec,
    IrExpr,
    IrField,
    IrFieldSet,
    IrGenericCast,
    IrIf,
    IrIndex,
    IrIndexSet,
    IrIndirectCall,
    IrIterHasNext,
    IrIterInit,
    IrIterNext,
    IrLiteralCaseKey,
    IrLiteralKind,
    IrLoad,
    IrLoop,
    IrMakeArray,
    IrMakeClosure,
    IrMakeConstructor,
    IrMakeDict,
    IrMakeException,
    IrMakeJsonArray,
    IrMakeJsonObject,
    IrMakeRecord,
    IrNeg,
    IrNominalCaseKey,
    IrNominalCast,
    IrNominalIs,
    IrNot,
    IrOr,
    IrParse,
    IrParseComponent,
    IrParseReading,
    IrParseScope,
    IrParseValue,
    IrPrint,
    IrRaise,
    IrRenderTemplate,
    IrRenderValue,
    IrResource,
    IrReturn,
    IrSequence,
    IrSessionAsk,
    IrSessionDefault,
    IrSessionOp,
    IrSessionOpen,
    IrSessionOpKind,
    IrShell,
    IrShowEvidence,
    IrTemplateText,
    IrTemplateValue,
    IrTry,
    IrTypeDescriptor,
    IrTypeTerm,
    IrUpdateRecord,
    UseDefault,
    is_canonical_literal_scalar,
)
from agnette.agl.ir.operations import ArithKind, ArithOp
from agnette.agl.ir.program import (
    ExecutableProgram,
    ExternFunctionBody,
    FunctionDescriptor,
    IrFunctionBody,
    IrProgramParam,
    NominalKind,
    SourceFile,
)
from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey
from agnette.agl.ir.type_terms import (
    AliasTerm,
    EnumShape,
    ExceptionShape,
    NominalTerm,
    ParamTerm,
    RecordShape,
    TypeTerm,
    param_indices,
    shape_displays,
    shape_terms,
    term_children,
)
from agnette.agl.modules.ids import STD_CONFIG_ID, ModuleId
from agnette.config.engine_keys import ENGINE_KEY_NAMES

__all__ = ["InvalidIrError", "validate_ir"]

_EMPTY_PAYLOAD_REQUIREMENTS: frozenset[SymbolId] = frozenset()


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------


class InvalidIrError(Exception):
    """Raised by ``validate_ir`` when a structural invariant is violated.

    The message identifies the offending node or table entry so the caller
    can diagnose the problem without inspecting the full program.
    """


# ---------------------------------------------------------------------------
# Internal context — passed through recursive calls
# ---------------------------------------------------------------------------


class _Context:
    """Collects all program-level tables needed by deep checks.

    Kept as a small ``__slots__`` helper object rather than globals so that the
    validator is re-entrant and thread-safe.
    """

    __slots__ = (
        "active_exprs",
        "captured_symbols",
        "check_payload_dominance",
        "current_function",
        "deep",
        "dominating_payload_symbols",
        "dominators",
        "foreign_uses",
        "scoped_symbols",
        "payload_symbols",
        "program",
        "payload_requirements",
        "requirement_collectors",
        "leading_operand_symbols",
        "validated_modules",
    )

    def __init__(
        self,
        program: ExecutableProgram,
        *,
        deep: bool,
        check_payload_dominance: bool = False,
        validated_modules: frozenset[ModuleId] = frozenset(),
    ) -> None:
        self.program = program
        self.deep = deep
        self.validated_modules = validated_modules
        self.check_payload_dominance = check_payload_dominance
        # Function symbols of functions taking evidence as implicit leading arguments: never
        # loaded, as every value occurrence eta-expands around its own evidence. The
        # module-level closure of a function with evidence is the exception, built by the
        # program itself.
        self.leading_operand_symbols = frozenset(
            function.function_symbol
            for function in program.functions.values()
            if deep and function.impl.evidence_count > 0
        )
        # Every symbol bound by an IrCase arm, inventoried as the traversal
        # meets each arm; complete once the traversal finishes.
        self.payload_symbols: set[SymbolId] = set()
        self.dominating_payload_symbols: frozenset[SymbolId] = frozenset()
        self.active_exprs: set[int] = set()
        # A cached expression's free payload requirements are independent of
        # its incoming case-arm bindings.  This preserves DAG sharing while
        # still checking that every incoming path supplies those bindings.
        self.payload_requirements: dict[int, frozenset[SymbolId]] = {}
        # Per visited expression, the intersection of the payload symbols bound
        # on every path that reaches it — the symbols it may rely on.
        self.dominators: dict[int, frozenset[SymbolId]] = {}
        self.requirement_collectors: list[set[SymbolId]] = []
        # The function whose descriptor is being validated (``None`` at module level).
        self.current_function: FunctionId | None = None
        # Uses, by load, bind, assignment or closure capture, of a symbol owned by another
        # function, and the symbols each function's closures capture;
        # :func:`_check_foreign_uses` pairs them.
        self.foreign_uses: set[tuple[FunctionId | None, SymbolId]] = set()
        # Those the expressions being walked read from their parse scope.
        self.scoped_symbols: frozenset[SymbolId] = frozenset()
        self.captured_symbols: dict[FunctionId, set[SymbolId]] = {}


# ---------------------------------------------------------------------------
# Location validation helpers
# ---------------------------------------------------------------------------


def _check_location_cheap(loc: Location) -> None:
    """Validate local structural invariants on a ``Location``."""
    if loc.start_offset < 0:
        raise InvalidIrError(f"Location has negative start_offset={loc.start_offset!r}")
    if loc.start_offset > loc.end_offset:
        raise InvalidIrError(
            f"Location has start_offset={loc.start_offset!r} > end_offset={loc.end_offset!r}"
        )
    if loc.start_line < 1:
        raise InvalidIrError(f"Location has start_line={loc.start_line!r} (must be >= 1)")
    if loc.start_col < 0:
        raise InvalidIrError(f"Location has negative start_col={loc.start_col!r}")


def _check_location_deep(loc: Location, ctx: _Context) -> None:
    """Validate cross-reference invariants on a ``Location`` (deep tier).

    A :data:`~agnette.agl.ir.ids.HOST_SOURCE_ID` location has no source to check.
    """
    source_id: SourceId = loc.source_id
    if source_id == HOST_SOURCE_ID:
        return
    source: SourceFile | None = ctx.program.sources.get(source_id)
    if source is None:
        raise InvalidIrError(
            f"Location references source_id={source_id!r} which is not in program.sources"
        )
    text_len = len(source.normalized_text)
    if loc.end_offset > text_len:
        raise InvalidIrError(
            f"Location has end_offset={loc.end_offset!r} which exceeds"
            f" source length {text_len!r} for source_id={source_id!r}"
        )


def _validate_location(loc: Location, ctx: _Context) -> None:
    """Run cheap (and optionally deep) location checks."""
    _check_location_cheap(loc)
    if ctx.deep:
        _check_location_deep(loc, ctx)


def _validate_builtin_key(key: BuiltinVarKey | str, ctx: _Context) -> None:
    """Validate a structured host-backed binding key or an engine string key."""
    if isinstance(key, str):
        if not ctx.deep:
            return
        if key not in ENGINE_KEY_NAMES:
            raise InvalidIrError(f"unknown engine builtin-var key {key!r}")
        return
    module_id, scope_path, name = key
    if not ctx.deep:
        return
    if is_engine_builtin_var_key(key):
        return
    if module_id == STD_CONFIG_ID and not scope_path:
        raise InvalidIrError(f"IR builtin-var node has unknown engine key {name!r}")
    if module_id not in ctx.program.modules:
        raise InvalidIrError(f"IR builtin-var key references unloaded module {module_id!r}")
    if key not in ctx.program.builtin_var_declarations:
        raise InvalidIrError(f"IR builtin-var key has no matching declaration: {key!r}")


# ---------------------------------------------------------------------------
# Nominal completeness check helpers (deep tier)
# ---------------------------------------------------------------------------


def _check_nominal_in_table(nominal: NominalId, ctx: _Context) -> None:
    """Raise ``InvalidIrError`` if *nominal* is not in ``program.nominals``."""
    if nominal not in ctx.program.nominals:
        raise InvalidIrError(
            f"IR node references nominal {nominal!r} which is not in program.nominals"
        )


def _validate_use_default_slot(
    context: str,
    noun: str,
    value: UseDefault,
    index: int,
    ctx: _Context,
    has_default: "bool | None",
) -> None:
    """Validate one ``UseDefault`` sentinel: shared by call arguments and
    constructor field slots.

    The sentinel's ``param_index`` must equal its list position -- a
    structural, node-local invariant with no program-table dependency, so it
    is checked unconditionally, in both tiers. Whether the referenced slot
    actually carries a default requires the callee's/nominal's resolved
    parameter table, so it is checked only under ``ctx.deep`` and only when
    *has_default* is supplied (``None`` when the caller has no such table to
    resolve, e.g. an unresolved ``function_id``/nominal under the cheap tier).
    *context* is prose already naming the call/construction (e.g.
    ``"IrDirectCall to function_id=3"``); *noun* is ``"parameter"`` or
    ``"field"``.
    """
    if value.param_index != index:
        raise InvalidIrError(
            f"{context}: UseDefault at position {index} has param_index="
            f"{value.param_index} (must equal its position)"
        )
    if ctx.deep and has_default is False:
        raise InvalidIrError(f"{context}: UseDefault for {noun} {index} which has no default")


def _validate_constructor_fields(
    nominal: NominalId,
    fields: "tuple[tuple[str, IrExpr | UseDefault], ...]",
    ctx: _Context,
    node_name: str,
) -> None:
    """Validate an ``IrMakeRecord``/``IrMakeException``'s field slots.

    Mirrors ``IrDirectCall``'s argument checks: field-slot count and name
    parity against the constructed nominal's own declared fields, then each
    ``UseDefault`` slot through :func:`_validate_use_default_slot` (deep tier
    only, since both need the resolved ``NominalDescriptor``). Every other
    slot is a plain expression.
    """
    if ctx.deep:
        _check_nominal_in_table(nominal, ctx)
    desc = ctx.program.nominals[nominal] if ctx.deep else None
    context = f"{node_name} for nominal {nominal!r}"
    if desc is not None:
        if len(fields) != len(desc.fields):
            raise InvalidIrError(
                f"{context} has {len(fields)} field slots but the nominal declares"
                f" {len(desc.fields)} fields"
            )
        for index, (fname, _fexpr) in enumerate(fields):
            if fname != desc.fields[index]:
                raise InvalidIrError(
                    f"{context}: field slot {index} is named {fname!r} but the nominal"
                    f" declares {desc.fields[index]!r} at that position"
                )
    for index, (_fname, fexpr) in enumerate(fields):
        if isinstance(fexpr, UseDefault):
            _validate_use_default_slot(
                context,
                "field",
                fexpr,
                index,
                ctx,
                desc.field_defaults[index] is not None if desc is not None else None,
            )
        else:
            _validate_expr(fexpr, ctx)


def _check_nominal_field(nominal: NominalId, field: str, ctx: _Context, node_name: str) -> None:
    """Reject a field reference outside the declaring nominal's field shape."""
    desc = ctx.program.nominals[nominal]
    if desc.kind is NominalKind.ENUM:
        known_fields = {name for variant in desc.variants for name in variant.fields}
    else:
        known_fields = set(desc.fields)
    if field not in known_fields:
        raise InvalidIrError(
            f"{node_name} references unknown field {field!r} of nominal {nominal!r}"
        )


def _check_parse_definition(definition: SymbolId, ctx: _Context) -> None:
    if definition not in ctx.program.parse_definitions:
        raise InvalidIrError(
            f"parse definition symbol_id={definition.value!r} is not in parse_definitions"
        )


def _check_record_nominal(nominal: NominalId, ctx: _Context, node_name: str) -> None:
    """Require a nominal-dispatch target to be a member-record identity."""
    _check_nominal_in_table(nominal, ctx)
    if ctx.program.nominals[nominal].kind is not NominalKind.RECORD:
        raise InvalidIrError(f"{node_name} references non-record nominal {nominal!r}")


def _check_downcast_nominals(nominals: tuple[NominalId, ...], ctx: _Context) -> None:
    """Require a downcast's accepted set: all RECORD, or exactly one EXCEPTION."""
    for nominal in nominals:
        _check_nominal_in_table(nominal, ctx)
    kinds = {ctx.program.nominals[n].kind for n in nominals}
    if kinds == {NominalKind.RECORD}:
        return
    if kinds == {NominalKind.EXCEPTION} and len(nominals) == 1:
        return
    raise InvalidIrError(
        f"IrNominalCast nominals {nominals!r} must be RECORD members or exactly one EXCEPTION"
    )


def _check_nominal_is_target(nominal: NominalId, ctx: _Context) -> None:
    """Require an `is`-test target to be a record or exception identity."""
    _check_nominal_in_table(nominal, ctx)
    if ctx.program.nominals[nominal].kind not in (NominalKind.RECORD, NominalKind.EXCEPTION):
        raise InvalidIrError(f"IrNominalIs references non-record/non-exception nominal {nominal!r}")


def _check_mutable_record_field(nominal: NominalId, field: str, ctx: _Context) -> None:
    """Require a mutable field on the precise record declaration for a store."""
    _check_record_nominal(nominal, ctx, "IrFieldSet")
    _check_nominal_field(nominal, field, ctx, "IrFieldSet")
    if field not in ctx.program.nominals[nominal].mutable_fields:
        raise InvalidIrError(
            f"IrFieldSet references immutable field {field!r} of nominal {nominal!r}"
        )


def _unique_defs[D](defs: "tuple[tuple[str, D], ...]", owner: str) -> dict[str, D]:
    """Return *defs* as a mapping, rejecting a duplicate key of *owner*'s definitions."""
    defs_map: dict[str, D] = {}
    for key, entry in defs:
        if key in defs_map:
            raise InvalidIrError(f"{owner} has duplicate $defs key {key!r}")
        defs_map[key] = entry
    return defs_map


def _check_decode_nominals(
    decode: DecodeSchema, defs: "tuple[tuple[str, DecodeSchema], ...]", ctx: _Context
) -> None:
    """Deep tier: every nominal referenced by a decode schema (root + ``defs``) must be registered.

    Walks *decode* (the root) and every DISTINCT ``defs`` entry exactly once:
    a ``RefDecode`` node is checked for key membership and its ref chain is
    required to reach a non-ref body, but that body is not walked inline from
    the ref — each entry is instead walked once from the loop below, so a
    normal self- or mutually-recursive decode body terminates while malformed
    ref-only cycles are rejected.
    """
    defs_map = _unique_defs(defs, "DecodeSchema")
    _walk_decode_schema(decode, defs_map, ctx)
    for key, entry in defs:
        _walk_decode_schema(entry, defs_map, ctx)


class _EncodeWalk:
    """The definition table one encode-plan walk resolves against, and what it reached.

    Reachability is accumulated across the whole plan rather than per body: a
    definition is legitimate only if some reference — from the root or from
    another reached definition — names it.
    """

    __slots__ = ("ctx", "definitions", "reached")

    def __init__(self, definitions: "Mapping[str, EncodeDefinition]", ctx: _Context) -> None:
        self.definitions = definitions
        self.ctx = ctx
        self.reached: set[str] = set()


def _check_encode_nominals(
    encode: EncodeSchema, definitions: "tuple[EncodeDefinition, ...]", ctx: _Context
) -> None:
    """Validate the root and every reachable definition body of one encode plan.

    Each definition is walked under its own arity, so a
    ``TypeParameterEncode`` inside it is checked against the parameters it can
    actually bind; the root binds none. A definition no reference reaches is
    rejected rather than validated in isolation.
    """
    by_key: dict[str, EncodeDefinition] = {}
    for definition in definitions:
        if definition.key in by_key:
            raise InvalidIrError(f"EncodeSchema has duplicate $defs key {definition.key!r}")
        if definition.parameter_count < 0:
            raise InvalidIrError(
                f"EncodeDefinition {definition.key!r} has a negative parameter count"
            )
        by_key[definition.key] = definition
    walk = _EncodeWalk(by_key, ctx)
    _walk_encode_schema(encode, walk, 0)
    pending = list(walk.reached)
    while pending:
        definition = by_key[pending.pop()]
        before = set(walk.reached)
        _walk_encode_schema(definition.body, walk, definition.parameter_count)
        pending.extend(walk.reached - before)
    if walk.reached != set(by_key):
        raise InvalidIrError("EncodePlan has unreachable definitions")


def _walk_encode_schema(encode: EncodeSchema, walk: _EncodeWalk, parameter_count: int) -> None:
    """Walk one encode-schema node without expanding the definitions it references."""
    ctx = walk.ctx
    match encode:
        case ScalarEncode():
            return
        case TypeParameterEncode(index=index):
            if index < 0 or index >= parameter_count:
                raise InvalidIrError(
                    f"TypeParameterEncode index {index} is outside its definition arity"
                )
        case RefEncode(key=key, arguments=arguments):
            target = _check_ref_chain(
                key,
                walk.definitions,
                forwarded_encode_key,
                ref_kind="EncodeSchema RefEncode",
            )
            if len(arguments) != target.parameter_count:
                raise InvalidIrError(
                    f"RefEncode supplies {len(arguments)} arguments for the"
                    f" {target.parameter_count} parameters of $defs key {key!r}"
                )
            walk.reached.add(key)
            for argument in arguments:
                _walk_encode_schema(argument, walk, parameter_count)
        case ArrayEncode(elem=elem):
            _walk_encode_schema(elem, walk, parameter_count)
        case DictEncode(key=key_schema, value=value_schema):
            _walk_encode_schema(key_schema, walk, parameter_count)
            _walk_encode_schema(value_schema, walk, parameter_count)
        case RecordEncode(nominal=nominal, fields=fields):
            _check_nominal_in_table(nominal, ctx)
            desc = ctx.program.nominals[nominal]
            if desc.kind is not NominalKind.RECORD:
                raise InvalidIrError(f"RecordEncode references non-record nominal {nominal!r}")
            _check_nominal_fields(fields, desc.fields, desc.field_json_names, "RecordEncode")
            for fenc in fields:
                _walk_encode_schema(fenc.schema, walk, parameter_count)
        case ExceptionEncode(nominal=nominal):
            _check_nominal_in_table(nominal, ctx)
            if ctx.program.nominals[nominal].kind is not NominalKind.EXCEPTION:
                raise InvalidIrError(
                    f"ExceptionEncode references non-exception nominal {nominal!r}"
                )
        case EnumEncode(nominal=nominal, variants=variants):
            _check_nominal_in_table(nominal, ctx)
            desc = ctx.program.nominals[nominal]
            if desc.kind is not NominalKind.ENUM:
                raise InvalidIrError(f"EnumEncode references non-enum nominal {nominal!r}")
            if len(variants) != len(desc.variants):
                raise InvalidIrError(f"EnumEncode variants disagree with enum nominal {nominal!r}")
            for variant, expected in zip(variants, desc.variants, strict=True):
                if (
                    variant.name != expected.name
                    or variant.nominal != expected.member
                    or variant.json_name != expected.json_name
                ):
                    raise InvalidIrError(
                        f"EnumEncode variant {variant.name!r} disagrees with"
                        f" enum nominal {nominal!r}"
                    )
                _check_nominal_in_table(variant.nominal, ctx)
                member_desc = ctx.program.nominals[variant.nominal]
                _check_nominal_fields(
                    variant.fields,
                    member_desc.fields,
                    member_desc.field_json_names,
                    "EnumEncode variant",
                )
                for fenc in variant.fields:
                    _walk_encode_schema(fenc.schema, walk, parameter_count)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def _check_nominal_fields(
    fields: "tuple[FieldDecode, ...] | tuple[FieldEncode, ...]",
    expected_names: tuple[str, ...],
    expected_json_names: tuple[str, ...],
    owner: str,
) -> None:
    """Require an encoder or decoder to select exactly its linked declaration's own fields.

    Checks both the declared name and the JSON name of every field, against
    the descriptor that OWNS the field's declaration: a record/exception's
    own descriptor, or an enum member's own descriptor (never the enclosing
    enum's ``VariantDescriptor``, which is checked separately for agreement).
    """
    if (
        tuple(f.name for f in fields) != expected_names
        or tuple(f.json_name for f in fields) != expected_json_names
    ):
        raise InvalidIrError(f"{owner} fields disagree with its nominal descriptor")


def _check_field_decode_defaults(
    fields: "tuple[FieldDecode, ...]", field_defaults: "tuple[object | None, ...]", owner: str
) -> None:
    """Require each ``FieldDecode.default_index`` to agree with its declaring descriptor.

    Mirrors :func:`_validate_use_default_slot`'s construction-side check on the
    decode side: a set ``default_index`` must equal the field's own position,
    and the descriptor's ``field_defaults`` entry at that index must not be
    ``None``.
    """
    for index, fdec in enumerate(fields):
        if fdec.default_index is None:
            continue
        if fdec.default_index != index:
            raise InvalidIrError(
                f"{owner} field {fdec.name!r} has default_index={fdec.default_index}"
                f" (must equal its position {index})"
            )
        if field_defaults[index] is None:
            raise InvalidIrError(
                f"{owner} field {fdec.name!r} has default_index set but its nominal"
                " declares no default at that position"
            )


def _walk_decode_schema(
    decode: DecodeSchema, defs: "Mapping[str, DecodeSchema]", ctx: _Context
) -> None:
    """Walk one decode-schema node (never re-entering a ``RefDecode`` target)."""
    match decode:
        case ScalarDecode():
            return
        case RefDecode(key=key):
            _check_ref_chain(
                key,
                defs,
                lambda t: t.key if isinstance(t, RefDecode) else None,
                ref_kind="DecodeSchema RefDecode",
            )
        case ArrayDecode(elem=elem):
            _walk_decode_schema(elem, defs, ctx)
        case DictDecode(key=key_schema, value=value_schema):
            _walk_decode_schema(key_schema, defs, ctx)
            _walk_decode_schema(value_schema, defs, ctx)
        case RecordDecode(nominal=nominal, display_name=display_name, fields=fields, name=name):
            _check_nominal_in_table(nominal, ctx)
            record = ctx.program.nominals[nominal]
            if record.kind is not NominalKind.RECORD:
                raise InvalidIrError(f"RecordDecode references non-record nominal {nominal!r}")
            if display_name != record.display_name:
                raise InvalidIrError(
                    f"RecordDecode display name disagrees with nominal {nominal!r}"
                )
            if name != record.declared_name:
                raise InvalidIrError(f"RecordDecode name disagrees with nominal {nominal!r}")
            _check_nominal_fields(fields, record.fields, record.field_json_names, "RecordDecode")
            _check_field_decode_defaults(fields, record.field_defaults, "RecordDecode")
            for rdec in fields:
                _walk_decode_schema(rdec.schema, defs, ctx)
        case EnumDecode(nominal=nominal, display_name=display_name, variants=variants, name=name):
            _check_nominal_in_table(nominal, ctx)
            enum = ctx.program.nominals[nominal]
            if enum.kind is not NominalKind.ENUM:
                raise InvalidIrError(f"EnumDecode references non-enum nominal {nominal!r}")
            if display_name != enum.display_name or len(variants) != len(enum.variants):
                raise InvalidIrError(f"EnumDecode disagrees with enum nominal {nominal!r}")
            if name != enum.declared_name:
                raise InvalidIrError(f"EnumDecode name disagrees with nominal {nominal!r}")
            for variant, expected in zip(variants, enum.variants, strict=True):
                if (
                    variant.name != expected.name
                    or variant.nominal != expected.member
                    or variant.json_name != expected.json_name
                ):
                    raise InvalidIrError(
                        f"EnumDecode variant {variant.name!r} disagrees with"
                        f" enum nominal {nominal!r}"
                    )
                _check_nominal_in_table(variant.nominal, ctx)
                member = ctx.program.nominals[variant.nominal]
                if variant.display_name != member.display_name:
                    raise InvalidIrError(
                        f"EnumDecode variant {variant.name!r} display name disagrees with"
                        f" member nominal {variant.nominal!r}"
                    )
                if variant.name != member.declared_name:
                    raise InvalidIrError(
                        f"EnumDecode variant {variant.name!r} name disagrees with"
                        f" member nominal {variant.nominal!r}"
                    )
                _check_nominal_fields(
                    variant.fields, member.fields, member.field_json_names, "EnumDecode variant"
                )
                _check_field_decode_defaults(
                    variant.fields, member.field_defaults, "EnumDecode variant"
                )
                for vdec in variant.fields:
                    _walk_decode_schema(vdec.schema, defs, ctx)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


_RefT = TypeVar("_RefT")


def _check_ref_chain(
    key: str,
    defs: "Mapping[str, _RefT]",
    follow: "Callable[[_RefT], str | None]",
    *,
    ref_kind: str,
) -> "_RefT":
    """Resolve a chain of ``$defs`` refs to the non-ref body it must reach.

    *follow* returns the next key when its argument is itself a ref node
    (``RefDecode``), or ``None`` at a concrete body where the
    chain terminates.  A key absent from *defs* or revisited (a cycle) is an
    IR invariant violation; *ref_kind* names the schema flavour in the message.
    The resolved entry is returned for callers that must also check it against
    the reference itself.
    """
    seen: set[str] = set()
    current = key
    while True:
        if current in seen:
            raise InvalidIrError(f"{ref_kind} cycle reaches no body at $defs key {current!r}")
        seen.add(current)
        target = defs.get(current)
        if target is None:
            raise InvalidIrError(f"{ref_kind} references unknown $defs key {current!r}")
        next_key = follow(target)
        if next_key is None:
            return target
        current = next_key


def _leading_operand_count(
    fn_id: FunctionId, arguments: tuple[IrExpr | UseDefault, ...], ctx: _Context
) -> int:
    """Return the direct call's evidence count, which ``UseDefault.param_index`` excludes.

    Both tiers reject a count beyond the arguments. Deep also checks arity and operand kinds.
    """
    fn_desc = _resolve_callable(fn_id, ctx) if ctx.deep else ctx.program.functions.get(fn_id)
    if fn_desc is None:
        return 0
    impl = fn_desc.impl
    evidence = impl.evidence_count
    if evidence > len(arguments):
        raise InvalidIrError(
            f"IrDirectCall to function_id={fn_id!r} has {len(arguments)} arguments"
            f" but the function takes {evidence} leading operands"
        )
    if not ctx.deep:
        return evidence
    operands = (IrTypeDescriptor, IrComposeDescriptor, IrTypeTerm, IrLoad, IrField)
    if len(arguments) != len(fn_desc.params):
        raise InvalidIrError(
            f"IrDirectCall to function_id={fn_id!r} has {len(arguments)}"
            f" arguments but the function has {len(fn_desc.params)} parameters"
        )
    if isinstance(impl, ExternFunctionBody):
        # The hidden entries, the last ones, are never passed to the companion.
        written = evidence - impl.hidden_count
        if not all(
            isinstance(arg, operands)
            for index, arg in enumerate(arguments[:written])
            if all(adapted.operand != index for adapted in impl.callables)
        ):
            raise InvalidIrError(
                f"IrDirectCall to function_id={fn_id!r}: each of its {written} written"
                " leading operands must be a descriptor operand or a load or projection of"
                " evidence"
            )
    return evidence


def _resolve_callable(fn_id: FunctionId, ctx: _Context) -> FunctionDescriptor:
    """Resolve *fn_id* through the unified ``program.functions`` table."""
    fn_desc = ctx.program.functions.get(fn_id)
    if fn_desc is not None:
        return fn_desc
    raise InvalidIrError(
        f"IrDirectCall references function_id={fn_id!r} which is not in program.functions"
    )


# ---------------------------------------------------------------------------
# IrCatchHandler validation (deep tier)
# ---------------------------------------------------------------------------


def _validate_catch_handler(handler: IrCatchHandler, ctx: _Context) -> None:
    """Validate a catch handler: nominal/symbol cross-references (deep) + body."""
    if ctx.deep:
        if handler.nominal is not None:
            _check_nominal_in_table(handler.nominal, ctx)
            if ctx.program.nominals[handler.nominal].kind is not NominalKind.EXCEPTION:
                raise InvalidIrError(
                    f"IrCatchHandler references non-EXCEPTION nominal {handler.nominal!r}"
                )
        if handler.symbol is not None:
            if handler.symbol not in ctx.program.symbols:
                raise InvalidIrError(
                    f"IrCatchHandler references symbol_id={handler.symbol.value!r}"
                    " which is not in program.symbols"
                )
    _validate_expr(handler.body, ctx)


# ---------------------------------------------------------------------------
# IrCase validation
# ---------------------------------------------------------------------------


def _is_payload_candidate(symbol: SymbolId, ctx: _Context) -> bool:
    """Report whether *symbol* has the shape an ``IrCase`` arm binding must have.

    A cheap over-approximation of the payload inventory, usable before the
    traversal has met every arm: other lowering temporaries share this shape, so
    :func:`_check_payload_dominance` re-tests the recorded requirements against
    the exact set of bound payload symbols.
    """
    descriptor = ctx.program.symbols[symbol]
    return descriptor.synthetic and not descriptor.mutable and descriptor.public_name is None


def _case_family(arm: IrCaseArm) -> tuple[str, object]:
    if isinstance(arm.key, IrNominalCaseKey):
        return "nominal", None
    return "literal", arm.key.kind


def _validate_case_arm(arm: IrCaseArm, ctx: _Context) -> None:
    match arm.key:
        case IrNominalCaseKey(nominal=nominal):
            if ctx.deep:
                _check_record_nominal(nominal, ctx, "IrNominalCaseKey")
                valid_fields = set(ctx.program.nominals[nominal].fields)
            else:
                valid_fields = None
        case IrLiteralCaseKey() as key:
            if not is_canonical_literal_scalar(key.kind, key.scalar_value):
                raise InvalidIrError(f"IrLiteralCaseKey has invalid scalar {key.scalar_value!r}")
            if arm.field_bindings:
                raise InvalidIrError("literal IrCaseArm must not bind payload fields")
            valid_fields = None
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)

    field_names: set[str] = set()
    binding_symbols: set[SymbolId] = set()
    for field_name, symbol in arm.field_bindings:
        if field_name in field_names:
            raise InvalidIrError(f"IrCaseArm binds field {field_name!r} more than once")
        field_names.add(field_name)
        if symbol in binding_symbols:
            raise InvalidIrError(
                f"IrCaseArm binds destination symbol {symbol.value!r} more than once"
            )
        binding_symbols.add(symbol)
        if valid_fields is not None and field_name not in valid_fields:
            raise InvalidIrError(f"IrCaseArm binds unknown immediate field {field_name!r}")
        if ctx.deep:
            symbol_descriptor = ctx.program.symbols.get(symbol)
            if symbol_descriptor is None:
                raise InvalidIrError(
                    f"IrCaseArm field binding references unknown symbol_id={symbol.value!r}"
                )
            if (
                symbol_descriptor.mutable
                or symbol_descriptor.public_name is not None
                or not symbol_descriptor.synthetic
            ):
                raise InvalidIrError(
                    "IrCaseArm field binding symbols must be private immutable "
                    "synthetic temporaries"
                )


def _validate_case(node: IrCase, ctx: _Context) -> None:
    _validate_location(node.location, ctx)
    _validate_expr(node.subject, ctx)
    seen_keys: set[object] = set()
    family: tuple[str, object] | None = None
    for arm in node.arms:
        arm_family = _case_family(arm)
        if family is None:
            family = arm_family
        elif arm_family != family:
            raise InvalidIrError("IrCase arms use incompatible discriminant families")
        _validate_case_arm(arm, ctx)
        ctx.payload_symbols.update(symbol for _field_name, symbol in arm.field_bindings)
        prior_payload_symbols = ctx.dominating_payload_symbols
        ctx.dominating_payload_symbols = prior_payload_symbols | frozenset(
            symbol for _field_name, symbol in arm.field_bindings
        )
        try:
            requirements = _validate_expr(arm.body, ctx, merge_requirements=False)
            ctx.requirement_collectors[-1].update(
                requirements - frozenset(symbol for _field_name, symbol in arm.field_bindings)
            )
        finally:
            ctx.dominating_payload_symbols = prior_payload_symbols
        if arm.key in seen_keys:
            raise InvalidIrError(f"IrCase contains duplicate runtime key {arm.key!r}")
        seen_keys.add(arm.key)
    if node.default is not None:
        _validate_expr(node.default, ctx)
    elif family == ("literal", IrLiteralKind.BOOL):
        bool_keys = {
            arm.key.scalar_value for arm in node.arms if isinstance(arm.key, IrLiteralCaseKey)
        }
        if bool_keys != {True, False}:
            raise InvalidIrError("IrCase has an incomplete boolean domain without a default")
    elif family is None or family[0] == "literal":
        raise InvalidIrError("IrCase over an open domain requires a default")


# ---------------------------------------------------------------------------
# Closed-union expression dispatcher
# ---------------------------------------------------------------------------


def _validate_expr(
    node: IrExpr, ctx: _Context, *, merge_requirements: bool = True
) -> frozenset[SymbolId]:
    """Validate a DAG node once and record its free payload requirements.

    Dominance itself is not decided here: whether a required symbol is a case
    payload is only known once every arm has been seen, so each visit narrows
    the node's dominator set and :func:`_check_payload_dominance` renders the
    verdict after the traversal.
    """
    identifier = id(node)
    if identifier in ctx.active_exprs:
        raise InvalidIrError("IR expression graph contains a cycle")

    requirements = ctx.payload_requirements.get(identifier)
    if requirements is None:
        ctx.active_exprs.add(identifier)
        ctx.requirement_collectors.append(set())
        try:
            _validate_expr_node(node, ctx)
            collector = ctx.requirement_collectors[-1]
            requirements = frozenset(collector) if collector else _EMPTY_PAYLOAD_REQUIREMENTS
        finally:
            ctx.requirement_collectors.pop()
            ctx.active_exprs.remove(identifier)
        ctx.payload_requirements[identifier] = requirements

    if ctx.check_payload_dominance:
        dominators = ctx.dominators.get(identifier)
        ctx.dominators[identifier] = (
            ctx.dominating_payload_symbols
            if dominators is None
            else dominators & ctx.dominating_payload_symbols
        )
    if requirements and merge_requirements and ctx.requirement_collectors:
        ctx.requirement_collectors[-1].update(requirements)
    return requirements


def _note_use(symbol: SymbolId, ctx: _Context) -> None:
    """Record a use of *symbol* from the current function when another function owns it."""
    owner = ctx.program.symbols[symbol].owner
    if (
        isinstance(owner, FunctionId)
        and owner != ctx.current_function
        and symbol not in ctx.scoped_symbols
    ):
        ctx.foreign_uses.add((ctx.current_function, symbol))


def _check_foreign_uses(ctx: _Context) -> None:
    """Every use of another function's symbol is by a closure that captures it.

    A use is a load, bind, assignment or capture. A parameter or local of a function is used
    only in its own body, or in a closure nested at any depth that captures it from each
    enclosing function in between.
    """
    for function, symbol in ctx.foreign_uses:
        if function is None or symbol not in ctx.captured_symbols.get(function, ()):
            raise InvalidIrError(
                f"symbol_id={symbol.value!r} is used outside its function"
                f" (in function_id={function!r}) without being captured"
            )


def _validate_expr_node(node: IrExpr, ctx: _Context) -> None:
    """Dispatch validation over the closed ``IrExpr`` union.

    The final ``assert_never`` arm ensures mypy reports a type error when a
    new ``IrExpr`` variant is added without a corresponding arm here.
    """
    match node:
        case IrLoad():
            _validate_location(node.location, ctx)
            if ctx.deep:
                if node.symbol not in ctx.program.symbols:
                    raise InvalidIrError(
                        f"IrLoad references symbol_id={node.symbol.value!r}"
                        " which is not in program.symbols"
                    )
                if node.symbol in ctx.leading_operand_symbols:
                    raise InvalidIrError(
                        f"IrLoad of symbol_id={node.symbol.value!r} loads the raw closure of"
                        " a function taking implicit leading arguments"
                        " (descriptor evidence)"
                    )
                _note_use(node.symbol, ctx)
                if ctx.check_payload_dominance and _is_payload_candidate(node.symbol, ctx):
                    ctx.requirement_collectors[-1].add(node.symbol)

        case IrBind():
            _validate_location(node.location, ctx)
            if ctx.deep:
                if node.symbol not in ctx.program.symbols:
                    raise InvalidIrError(
                        f"IrBind references symbol_id={node.symbol.value!r}"
                        " which is not in program.symbols"
                    )
                _note_use(node.symbol, ctx)
            _validate_expr(node.value, ctx)

        case IrMakeClosure(function_id=fn_id, captures=captures):
            _validate_location(node.location, ctx)
            if ctx.deep:
                if fn_id not in ctx.program.functions:
                    raise InvalidIrError(
                        f"IrMakeClosure references function_id={fn_id!r}"
                        " which is not in program.functions"
                    )
                for cap in captures:
                    if cap.symbol not in ctx.program.symbols:
                        raise InvalidIrError(
                            f"IrMakeClosure capture references symbol_id={cap.symbol!r}"
                            " which is not in program.symbols"
                        )
                    _note_use(cap.symbol, ctx)
                    ctx.captured_symbols.setdefault(fn_id, set()).add(cap.symbol)
                    if ctx.check_payload_dominance and _is_payload_candidate(cap.symbol, ctx):
                        ctx.requirement_collectors[-1].add(cap.symbol)

        case IrConstInt():
            _validate_location(node.location, ctx)

        case IrConstDecimal():
            _validate_location(node.location, ctx)

        case IrConstBool():
            _validate_location(node.location, ctx)

        case IrConstText():
            _validate_location(node.location, ctx)

        case IrResource(path=path):
            _validate_location(node.location, ctx)
            if not Path(path).is_absolute():
                raise InvalidIrError("resource paths must be absolute")

        case IrConstUnit():
            _validate_location(node.location, ctx)

        case IrConstJsonNull():
            _validate_location(node.location, ctx)

        case IrMakeArray() | IrMakeJsonArray():
            _validate_location(node.location, ctx)
            for item in node.items:
                _validate_expr(item, ctx)

        case IrMakeDict() | IrMakeJsonObject():
            _validate_location(node.location, ctx)
            for key_expr, val_expr in node.entries:
                _validate_expr(key_expr, ctx)
                _validate_expr(val_expr, ctx)

        case IrAssign():
            _validate_location(node.location, ctx)
            if ctx.deep:
                if node.symbol not in ctx.program.symbols:
                    raise InvalidIrError(
                        f"IrAssign references symbol_id={node.symbol.value!r}"
                        " which is not in program.symbols"
                    )
                _note_use(node.symbol, ctx)
                desc = ctx.program.symbols[node.symbol]
                if not desc.mutable:
                    raise InvalidIrError(
                        f"IrAssign targets symbol_id={node.symbol.value!r}"
                        f" (public_name={desc.public_name!r}) which is not mutable"
                    )
            _validate_expr(node.value, ctx)

        case IrCoerce():
            _validate_location(node.location, ctx)
            _validate_expr(node.value, ctx)

        case IrSequence():
            _validate_location(node.location, ctx)
            if len(node.items) == 0:
                raise InvalidIrError("IrSequence must be non-empty (items is empty)")
            for item in node.items:
                _validate_expr(item, ctx)

        case IrBlock():
            _validate_location(node.location, ctx)
            if len(node.items) == 0:
                raise InvalidIrError("IrBlock must be non-empty (items is empty)")
            for item in node.items:
                _validate_expr(item, ctx)

        case IrArith(op=op, kind=kind, lhs=lhs, rhs=rhs):
            _validate_location(node.location, ctx)
            # DIV always returns decimal.
            if op is ArithOp.DIV and kind is not ArithKind.DECIMAL:
                raise InvalidIrError(f"IrArith: DIV op requires DECIMAL kind, got kind={kind!r}")
            _validate_expr(lhs, ctx)
            _validate_expr(rhs, ctx)

        case IrCompare(lhs=lhs, rhs=rhs):
            _validate_location(node.location, ctx)
            _validate_expr(lhs, ctx)
            _validate_expr(rhs, ctx)

        case IrContains(kind=_kind, item=item, container=container):
            _validate_location(node.location, ctx)
            _validate_expr(item, ctx)
            _validate_expr(container, ctx)

        case IrAnd(lhs=lhs, rhs=rhs):
            _validate_location(node.location, ctx)
            _validate_expr(lhs, ctx)
            _validate_expr(rhs, ctx)

        case IrOr(lhs=lhs, rhs=rhs):
            _validate_location(node.location, ctx)
            _validate_expr(lhs, ctx)
            _validate_expr(rhs, ctx)

        case IrNot(value=val):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)

        case IrNeg(value=val):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)

        case IrField(value=val, nominal=nominal, field=field):
            _validate_location(node.location, ctx)
            if not field:
                raise InvalidIrError("IrField field must be non-empty")
            if ctx.deep:
                _check_nominal_in_table(nominal, ctx)
                _check_nominal_field(nominal, field, ctx, "IrField")
            _validate_expr(val, ctx)

        case IrFieldSet(value=val, nominal=nominal, field=field, new=new):
            _validate_location(node.location, ctx)
            if not field:
                raise InvalidIrError("IrFieldSet field must be non-empty")
            if ctx.deep:
                _check_mutable_record_field(nominal, field, ctx)
            _validate_expr(val, ctx)
            _validate_expr(new, ctx)

        case IrUpdateRecord(value=val, updates=updates):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            for _fname, fexpr in updates:
                _validate_expr(fexpr, ctx)

        case IrIndex(kind=_kind, value=val, index=idx):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            _validate_expr(idx, ctx)

        case IrIndexSet(container=container, kind=_kind, index=idx, value=val):
            _validate_location(node.location, ctx)
            _validate_expr(container, ctx)
            _validate_expr(idx, ctx)
            _validate_expr(val, ctx)

        case IrRenderTemplate(segments=segs):
            _validate_location(node.location, ctx)
            for seg in segs:
                match seg:
                    case IrTemplateText():
                        pass
                    case IrTemplateValue(value=val, evidence=show):
                        _validate_expr(val, ctx)
                        if show is not None:
                            _validate_expr(show, ctx)
                    case _ as unreachable_seg:  # pragma: no cover
                        assert_never(unreachable_seg)

        case IrMakeRecord(nominal=nominal, fields=fields):
            _validate_location(node.location, ctx)
            _validate_constructor_fields(nominal, fields, ctx, "IrMakeRecord")

        case IrMakeException(nominal=nominal, fields=fields):
            _validate_location(node.location, ctx)
            _validate_constructor_fields(nominal, fields, ctx, "IrMakeException")

        case IrMakeConstructor(nominal=nominal):
            _validate_location(node.location, ctx)
            if ctx.deep:
                _check_record_nominal(nominal, ctx, "IrMakeConstructor")

        case IrNominalCast(nominals=nominals, value=val, evidence=show):
            _validate_location(node.location, ctx)
            if show is not None:
                _validate_expr(show, ctx)
            if ctx.deep:
                if not nominals:
                    raise InvalidIrError("IrNominalCast requires at least one nominal")
                _check_downcast_nominals(nominals, ctx)
            _validate_expr(val, ctx)

        case IrTypeTerm(term=term, display=display, args=args):
            _validate_location(node.location, ctx)
            for leaf in args:
                _validate_expr(leaf, ctx)
            if ctx.deep:
                _check_term(term, len(args), ctx)
                _check_term(display, len(args), ctx, display=True)

        case IrGenericCast(value=val, source=source, target=target, show=show, parse=parse):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            _validate_expr(source, ctx)
            _validate_expr(target, ctx)
            if show is not None:
                _validate_expr(show, ctx)
            if parse is not None:
                _validate_expr(parse, ctx)

        case IrNominalIs(nominal=nominal, value=val):
            _validate_location(node.location, ctx)
            if ctx.deep:
                _check_nominal_is_target(nominal, ctx)
            _validate_expr(val, ctx)

        case IrConvert(value=val, conversion=conversion, evidence=show):
            _validate_location(node.location, ctx)
            if show is not None:
                _validate_expr(show, ctx)
            if ctx.deep and isinstance(conversion, JsonEncoding):
                _check_encode_nominals(conversion.encode, conversion.definitions, ctx)
            _validate_expr(val, ctx)

        case IrDecode(value=val, descriptor=descriptor, evidence=show):
            _validate_location(node.location, ctx)
            if show is not None:
                _validate_expr(show, ctx)
            _validate_expr(descriptor, ctx)
            referenced = _literal_descriptor(descriptor, ctx)
            # A ``parse`` reads ``unit``, which has no recipe.
            if (
                referenced is not None
                and referenced.decode is None
                and node.failure_mode is not ConversionFailureMode.RAISE_VALUE_PARSE_ERROR
            ):
                raise InvalidIrError("IrDecode descriptor has no decode recipe")
            _validate_expr(val, ctx)

        case IrIf(branches=branches):
            _validate_location(node.location, ctx)
            for branch in branches:
                if branch.cond is not None:
                    _validate_expr(branch.cond, ctx)
                _validate_expr(branch.body, ctx)

        case IrRaise(exc=exc):
            _validate_location(node.location, ctx)
            if exc is not None:
                _validate_expr(exc, ctx)

        case IrReturn(value=value):
            _validate_location(node.location, ctx)
            _validate_expr(value, ctx)

        case IrTry(body=body, handlers=handlers, finalizer=finalizer):
            _validate_location(node.location, ctx)
            if not handlers and finalizer is None:
                raise InvalidIrError("IrTry without handlers must have a finalizer")
            _validate_expr(body, ctx)
            for handler in handlers:
                _validate_catch_handler(handler, ctx)
            if finalizer is not None:
                _validate_expr(finalizer, ctx)

        case IrCase():
            _validate_case(node, ctx)

        case IrLoop(body=body):
            _validate_location(node.location, ctx)
            _validate_expr(body, ctx)

        case IrBreak():
            _validate_location(node.location, ctx)

        case IrContinue():
            _validate_location(node.location, ctx)

        case IrIterInit(collection=collection):
            _validate_location(node.location, ctx)
            _validate_expr(collection, ctx)

        case IrIterHasNext(iterator=iterator):
            _validate_location(node.location, ctx)
            _validate_expr(iterator, ctx)

        case IrIterNext(iterator=iterator):
            _validate_location(node.location, ctx)
            _validate_expr(iterator, ctx)

        case IrDirectCall(function_id=fn_id, arguments=arguments):
            _validate_location(node.location, ctx)
            evidence = _leading_operand_count(fn_id, arguments, ctx)
            for descriptor_operand in cast("tuple[IrExpr, ...]", arguments[:evidence]):
                _validate_expr(descriptor_operand, ctx)
            params = ctx.program.functions[fn_id].params[evidence:] if ctx.deep else None
            for index, arg in enumerate(arguments[evidence:]):
                if isinstance(arg, UseDefault):
                    _validate_use_default_slot(
                        f"IrDirectCall to function_id={fn_id!r}",
                        "parameter",
                        arg,
                        index,
                        ctx,
                        params[index].default is not None if params is not None else None,
                    )
                else:
                    _validate_expr(arg, ctx)

        case IrTypeDescriptor(descriptor_id=descriptor_id):
            _validate_location(node.location, ctx)
            if ctx.deep and descriptor_id not in ctx.program.type_descriptors:
                raise InvalidIrError(
                    f"IrTypeDescriptor references descriptor_id={descriptor_id!r}"
                    " which is not in program.type_descriptors"
                )

        case IrComposeDescriptor(template_id=template_id, args=args):
            _validate_location(node.location, ctx)
            for arg in args:
                _validate_expr(arg, ctx)
            if ctx.deep:
                template = ctx.program.descriptor_templates.get(template_id)
                if template is None:
                    raise InvalidIrError(
                        f"IrComposeDescriptor references template_id={template_id!r}"
                        " which is not in program.descriptor_templates"
                    )
                if template.arity != len(args):
                    raise InvalidIrError(
                        f"IrComposeDescriptor has {len(args)} arguments"
                        f" but its template has {template.arity} parameters"
                    )

        case IrIndirectCall(callee=callee, arguments=arguments):
            _validate_location(node.location, ctx)
            _validate_expr(callee, ctx)
            for arg in arguments:
                _validate_expr(arg, ctx)

        case IrPrint(value=val, evidence=show):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            if show is not None:
                _validate_expr(show, ctx)

        case IrCompletions(evidence=evidence, prefix=prefix):
            _validate_location(node.location, ctx)
            _validate_expr(evidence, ctx)
            _validate_expr(prefix, ctx)

        case IrDerivedEvidence(nominal=nominal) | IrShowEvidence(nominal=nominal):
            _validate_location(node.location, ctx)
            if ctx.deep:
                _check_record_nominal(nominal, ctx, type(node).__name__)
            if isinstance(node, IrDerivedEvidence):
                if node.payload is not None:
                    _validate_expr(node.payload, ctx)
            else:
                for instance in node.instances:
                    # The rendering applies a contextual instance to its context itself.
                    if not (
                        isinstance(instance, IrLoad)
                        and instance.symbol in ctx.leading_operand_symbols
                    ):
                        _validate_expr(instance, ctx)
                for given in node.givens:
                    _validate_expr(given, ctx)

        case IrParseValue(value=val, target=target):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            _validate_expr(target, ctx)

        case IrParseComponent(definition=definition, scope=scope):
            _validate_location(node.location, ctx)
            if ctx.deep:
                _check_parse_definition(definition, ctx)
            if scope is not None:
                _validate_expr(scope, ctx)

        case IrParseReading(descriptor=descriptor, definition=definition, scope=scope):
            _validate_location(node.location, ctx)
            if ctx.deep:
                _check_parse_definition(definition, ctx)
            _validate_expr(descriptor, ctx)
            if scope is not None:
                _validate_expr(scope, ctx)

        case IrParseScope(symbol=symbol, captures=captures):
            _validate_location(node.location, ctx)
            if ctx.deep:
                for read in (symbol, *captures):
                    if read not in ctx.program.symbols:
                        raise InvalidIrError(
                            f"IrParseScope references symbol_id={read.value!r}"
                            " which is not in program.symbols"
                        )
                    _note_use(read, ctx)

        case IrParse(value=val, evidence=evidence, origin=origin):
            _validate_location(node.location, ctx)
            _validate_expr(evidence, ctx)
            _validate_expr(val, ctx)
            if origin is not None:
                _validate_expr(origin, ctx)

        case IrRenderValue(
            value=val, pretty=pretty, quote_strings=quote_strings, evidence=evidence
        ):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)
            if evidence is not None:
                _validate_expr(evidence, ctx)
            if pretty is not None:
                _validate_expr(pretty, ctx)
            if quote_strings is not None:
                _validate_expr(quote_strings, ctx)

        case IrCopyValue(value=val):
            _validate_location(node.location, ctx)
            _validate_expr(val, ctx)

        case IrAsk(
            agent=agent_expr,
            prompt=prompt_expr,
            parse_error_retries=retries_expr,
            sandbox=sandbox_expr,
            env=env_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(agent_expr, ctx)
            _validate_expr(prompt_expr, ctx)
            _validate_output_operands(node, ctx)
            _validate_expr(retries_expr, ctx)
            if sandbox_expr is not None:
                _validate_expr(sandbox_expr, ctx)
            _validate_expr(env_expr, ctx)

        case IrSessionOpen(
            agent=agent_expr,
            transport=transport_expr,
            name=name_expr,
            sandbox=sandbox_expr,
            env=env_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(agent_expr, ctx)
            if transport_expr is not None:
                _validate_expr(transport_expr, ctx)
            _validate_expr(name_expr, ctx)
            if sandbox_expr is not None:
                _validate_expr(sandbox_expr, ctx)
            _validate_expr(env_expr, ctx)

        case IrSessionDefault(env=env_expr):
            _validate_location(node.location, ctx)
            _validate_expr(env_expr, ctx)

        case IrSessionAsk(
            session=session_expr,
            prompt=prompt_expr,
            parse_error_retries=retries_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(session_expr, ctx)
            _validate_expr(prompt_expr, ctx)
            _validate_output_operands(node, ctx)
            _validate_expr(retries_expr, ctx)

        case IrSessionOp(session=session_expr, op=op, arg=arg_expr):
            _validate_location(node.location, ctx)
            _validate_expr(session_expr, ctx)
            if not isinstance(op, IrSessionOpKind):
                raise InvalidIrError(f"IrSessionOp has unknown operation {op!r}")
            if op is IrSessionOpKind.SET_NAME and arg_expr is None:
                raise InvalidIrError("IrSessionOp set-name requires an argument")
            if (
                op not in {IrSessionOpKind.CHAT, IrSessionOpKind.COMPACT, IrSessionOpKind.SET_NAME}
                and arg_expr is not None
            ):
                raise InvalidIrError(f"IrSessionOp {op} does not accept an argument")
            if arg_expr is not None:
                _validate_expr(arg_expr, ctx)

        case IrAskRequest(
            agent=agent_expr,
            prompt=prompt_expr,
            parse_error_retries=retries_expr,
            sandbox=sandbox_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(agent_expr, ctx)
            _validate_expr(prompt_expr, ctx)
            _validate_output_operands(node, ctx)
            _validate_expr(retries_expr, ctx)
            if sandbox_expr is not None:
                _validate_expr(sandbox_expr, ctx)

        case IrExec(
            command=command_expr,
            env=env_expr,
            cwd=cwd_expr,
            timeout=timeout_expr,
            parse_error_retries=retries_expr,
            sandbox=sandbox_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(command_expr, ctx)
            _validate_expr(env_expr, ctx)
            _validate_expr(cwd_expr, ctx)
            _validate_expr(timeout_expr, ctx)
            _validate_output_operands(node, ctx)
            _validate_expr(retries_expr, ctx)
            _validate_expr(sandbox_expr, ctx)

        case IrShell(
            command=command_expr,
            env=env_expr,
            cwd=cwd_expr,
            timeout=timeout_expr,
            sandbox=sandbox_expr,
        ):
            _validate_location(node.location, ctx)
            _validate_expr(command_expr, ctx)
            _validate_expr(env_expr, ctx)
            _validate_expr(cwd_expr, ctx)
            _validate_expr(timeout_expr, ctx)
            _validate_expr(sandbox_expr, ctx)

        case IrBuiltinLoad(key=key):
            _validate_location(node.location, ctx)
            _validate_builtin_key(key, ctx)

        case IrBuiltinStore(key=key, value=store_value):
            _validate_location(node.location, ctx)
            _validate_builtin_key(key, ctx)
            _validate_expr(store_value, ctx)

        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


# ---------------------------------------------------------------------------
# Deep tier — program-table checks
# ---------------------------------------------------------------------------


def _validate_program_tables(ctx: _Context) -> None:
    """Run deep cross-reference checks on the top-level program tables."""
    program = ctx.program

    if program.exception_shows is not None:
        shows = program.exception_shows
        for evidence in shows.own.values():
            _validate_expr(evidence, ctx)
        for symbol in shows.instances.values():
            if symbol not in program.symbols:
                raise InvalidIrError(
                    f"exception Show instance references unknown symbol {symbol!r}"
                )
        for fields in shows.fields.values():
            for plan, operands in fields.values():
                for instance in plan.instances:
                    if instance not in shows.instances:
                        raise InvalidIrError(
                            f"exception field Show plan references unknown instance {instance!r}"
                        )
                for operand in operands:
                    _validate_expr(operand, ctx)

    # 1. entry_module
    if program.entry_module not in program.modules:
        raise InvalidIrError(f"entry_module={program.entry_module!r} is not in program.modules")

    # 1b. module key/id consistency
    for key, em in program.modules.items():
        if em.module_id != key:
            raise InvalidIrError(
                f"program.modules entry keyed by {key!r} has module_id={em.module_id!r} (mismatch)"
            )

    # 1c. builtin-var defaults reference available bindings. Their expression
    # structure is checked with the module initializers below.
    for builtin_key in program.builtin_setting_defaults:
        _validate_builtin_key(builtin_key, ctx)

    # 2. symbol descriptor consistency
    for sym_key, sym_desc in program.symbols.items():
        if sym_desc.symbol_id != sym_key:
            raise InvalidIrError(
                f"program.symbols entry keyed by {sym_key!r} has"
                f" symbol_id={sym_desc.symbol_id!r} (mismatch)"
            )
        owner = sym_desc.owner
        if isinstance(owner, ModuleId):
            if owner not in program.modules:
                raise InvalidIrError(
                    f"SymbolDescriptor for symbol_id={sym_key!r} has owner={owner!r}"
                    " which is not in program.modules"
                )
        elif isinstance(owner, FunctionId):
            if owner not in program.functions:
                raise InvalidIrError(
                    f"SymbolDescriptor for symbol_id={sym_key!r} has owner={owner!r}"
                    " which is not in program.functions"
                )
        else:
            assert_never(owner)  # pragma: no cover

    # 3. nominal descriptor consistency
    for nom_key, nom_desc in program.nominals.items():
        if nom_desc.nominal != nom_key:
            raise InvalidIrError(
                f"program.nominals entry keyed by {nom_key!r} has"
                f" nominal={nom_desc.nominal!r} (mismatch)"
            )
        if nom_desc.kind is NominalKind.RECORD:
            unknown = nom_desc.mutable_fields - set(nom_desc.fields)
            if unknown:
                raise InvalidIrError(
                    f"record descriptor declares mutable fields {sorted(unknown)!r} it does"
                    f" not declare as fields for nominal {nom_key!r}"
                )
        elif nom_desc.mutable_fields:
            raise InvalidIrError(
                "enum and exception descriptors must have empty mutable_fields "
                f"for nominal {nom_key!r}"
            )

        if nom_desc.kind is NominalKind.ENUM:
            if nom_desc.field_json_names:
                raise InvalidIrError(
                    f"enum descriptor for nominal {nom_key!r} must have empty field_json_names"
                )
        elif len(nom_desc.field_json_names) != len(nom_desc.fields):
            raise InvalidIrError(
                f"{nom_desc.kind!r} descriptor for nominal {nom_key!r} has"
                f" {len(nom_desc.field_json_names)} field_json_names for"
                f" {len(nom_desc.fields)} fields"
            )

        if nom_desc.kind in (NominalKind.RECORD, NominalKind.EXCEPTION):
            if len(nom_desc.field_defaults) != len(nom_desc.fields):
                raise InvalidIrError(
                    f"{nom_desc.kind!r} descriptor for nominal {nom_key!r} has"
                    f" {len(nom_desc.field_defaults)} field_defaults but"
                    f" {len(nom_desc.fields)} fields"
                )
        elif nom_desc.field_defaults:
            raise InvalidIrError(
                f"enum descriptor for nominal {nom_key!r} must have empty field_defaults"
            )

        if nom_desc.kind is NominalKind.EXCEPTION:
            visited: set[NominalId] = {nom_key}
            current = nom_desc.base
            while current is not None:
                if current in visited:
                    raise InvalidIrError(
                        f"exception descriptor base chain starting at nominal {nom_key!r} is cyclic"
                    )
                visited.add(current)
                base_desc = program.nominals.get(current)
                if base_desc is None or base_desc.kind is not NominalKind.EXCEPTION:
                    raise InvalidIrError(
                        f"exception descriptor for nominal {nom_key!r} has base={current!r},"
                        " which is not an exception descriptor in program.nominals"
                    )
                current = base_desc.base
        elif nom_desc.base is not None:
            raise InvalidIrError(
                f"{nom_desc.kind!r} descriptor for nominal {nom_key!r} must not set base"
            )

        if nom_desc.kind is NominalKind.ENUM:
            variant_names: set[str] = set()
            member_nominals: set[NominalId] = set()
            for variant in nom_desc.variants:
                if variant.name in variant_names:
                    raise InvalidIrError(
                        f"enum descriptor has duplicate variant name {variant.name!r}"
                    )
                variant_names.add(variant.name)
                if variant.member in member_nominals:
                    raise InvalidIrError(
                        f"enum descriptor reuses member record nominal {variant.member!r}"
                    )
                member_nominals.add(variant.member)
                member = program.nominals.get(variant.member)
                if member is None or member.kind is not NominalKind.RECORD:
                    raise InvalidIrError(
                        f"enum variant {variant.name!r} links non-record member {variant.member!r}"
                    )
                if (
                    member.fields != variant.fields
                    or member.field_json_names != variant.field_json_names
                ):
                    raise InvalidIrError(
                        f"enum variant {variant.name!r} fields disagree with member"
                        f" {variant.member!r}"
                    )

    # 4. functions table consistency
    for fn_key, fn_desc in program.functions.items():
        if fn_desc.function_id != fn_key:
            raise InvalidIrError(
                f"program.functions entry keyed by {fn_key!r} has"
                f" function_id={fn_desc.function_id!r} (mismatch)"
            )
        if fn_desc.function_symbol not in program.symbols:
            raise InvalidIrError(
                f"FunctionDescriptor for {fn_key!r} has function_symbol={fn_desc.function_symbol!r}"
                " which is not in program.symbols"
            )
        if fn_desc.module_id not in program.modules:
            raise InvalidIrError(
                f"FunctionDescriptor for {fn_key!r} has module_id={fn_desc.module_id!r}"
                " which is not in program.modules"
            )
        ctx.current_function = fn_key
        walked = fn_desc.module_id not in ctx.validated_modules
        for param in fn_desc.params:
            if param.symbol not in program.symbols:
                raise InvalidIrError(
                    f"FunctionDescriptor for {fn_key!r}: param symbol {param.symbol!r}"
                    " is not in program.symbols"
                )
            if param.default is not None and walked:
                _validate_expr(param.default, ctx)
        if walked:
            match fn_desc.impl:
                case IrFunctionBody(body=body):
                    _validate_expr(body, ctx)
                case ExternFunctionBody() as extern:
                    _validate_extern_result(extern, ctx)
                case other:  # pragma: no cover
                    assert_never(other)
        ctx.current_function = None

    # 5. program-entry maps — each source declaration maps to a registered
    #    symbol and its matching public function. Together the maps are a
    #    bidirectional index of linked ``program def`` declarations.
    program_entry_symbols: set[SymbolId] = set()
    for declaration_id, symbol in program.program_symbols.items():
        if symbol in program_entry_symbols:
            raise InvalidIrError(
                f"program_symbols entries map multiple declaration IDs to symbol_id={symbol!r}"
            )
        program_entry_symbols.add(symbol)
        if symbol not in program.symbols:
            raise InvalidIrError(
                f"program_symbols entry for declaration_id={declaration_id!r} references"
                f" symbol_id={symbol!r} which is not in program.symbols"
            )
        if symbol not in program.program_functions:
            raise InvalidIrError(
                f"program_symbols entry for declaration_id={declaration_id!r} references"
                f" symbol_id={symbol!r} which has no program_functions entry"
            )

    synthetic_main_functions = tuple(
        function for function in program.functions.values() if function.is_synthetic_main
    )
    if program.synthetic_main_symbol is None:
        if synthetic_main_functions:
            raise InvalidIrError("synthetic main function exists without synthetic_main_symbol")
    elif (
        len(synthetic_main_functions) != 1
        or synthetic_main_functions[0].function_symbol != program.synthetic_main_symbol
    ):
        raise InvalidIrError(
            "synthetic_main_symbol must identify the sole marked synthetic main function"
        )
    elif program.synthetic_main_symbol not in program_entry_symbols:
        raise InvalidIrError("synthetic_main_symbol must be a linked program entry")
    else:
        synthetic_function_id = program.program_functions.get(program.synthetic_main_symbol)
        synthetic_function = (
            program.functions.get(synthetic_function_id)
            if synthetic_function_id is not None
            else None
        )
        if synthetic_function is None or not synthetic_function.is_synthetic_main:
            raise InvalidIrError(
                "synthetic_main_symbol must resolve through program_functions "
                "to its marked synthetic main descriptor"
            )

    for symbol, function_id in program.program_functions.items():
        if symbol not in program.symbols:
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} is not in program.symbols"
            )
        function = program.functions.get(function_id)
        if function is None:
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} references"
                f" function_id={function_id!r} which is not in program.functions"
            )
        if function.function_symbol != symbol:
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} references"
                f" function_id={function_id!r} whose function_symbol="
                f"{function.function_symbol!r} differs"
            )
        if not isinstance(function.impl, IrFunctionBody):
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} references"
                f" function_id={function_id!r} without an IrFunctionBody implementation"
            )
        if symbol not in program_entry_symbols:
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} has no program_symbols entry"
            )

    # 11. program_signatures — keyed by exactly the program_functions symbols;
    #     each entry's parameter count and required-ness agree with its
    #     function descriptor's own declared IrFunctionParam list.
    for symbol in program.program_functions:
        if symbol not in program.program_signatures:
            raise InvalidIrError(
                f"program_functions entry for symbol_id={symbol!r} has no program_signatures entry"
            )
    for symbol, program_params in program.program_signatures.items():
        if symbol not in program.program_functions:
            raise InvalidIrError(
                f"program_signatures entry for symbol_id={symbol!r} is not"
                " a linked program_functions entry"
            )
        function = program.functions[program.program_functions[symbol]]
        if len(program_params) != len(function.params):
            raise InvalidIrError(
                f"program_signatures entry for symbol_id={symbol!r} declares"
                f" {len(program_params)} parameter(s), but its function descriptor"
                f" declares {len(function.params)}"
            )
        for program_param, function_param in zip(program_params, function.params, strict=True):
            if program_param.required != (function_param.default is None):
                raise InvalidIrError(
                    f"program_signatures entry for symbol_id={symbol!r} parameter"
                    f" {program_param.name!r} disagrees with its function"
                    " descriptor's default"
                )
            _validate_program_param(program_param, ctx)

    # 12. program_configs — sparse: only a program def carrying '@config' has
    # an entry, with no target repeated within one program's entries, and
    # each value expression itself validates. A '@param' or function-parameter
    # target is not cross-checked against param_bindings here: a REPL's growing
    # entry module may declare that '@param' in an earlier entry, so
    # param_bindings -- built from only the modules and item lists the
    # current lowering call actually walks -- can lack it even though the
    # checker legitimately resolved it against the session's persistent
    # scope. A std/config-rooted target has no such cross-entry escape
    # (engine settings are declared once, in the standard library), so it
    # is cheaply checked against the closed engine-key catalog instead.
    for symbol, entries in program.program_configs.items():
        if symbol not in program.program_functions:
            raise InvalidIrError(
                f"program_configs entry for symbol_id={symbol!r} is not"
                " a linked program_functions entry"
            )
        seen_targets: set[HostParamKey] = set()
        for target, value in entries:
            if target in seen_targets:
                raise InvalidIrError(
                    f"program_configs entry for symbol_id={symbol!r} has duplicate target"
                    f" {target!r}"
                )
            seen_targets.add(target)
            if (
                not isinstance(target, FunctionParamKey)
                and target[0] == STD_CONFIG_ID
                and not target[1]
                and not is_engine_builtin_var_key(target)
            ):
                raise InvalidIrError(
                    f"program_configs entry for symbol_id={symbol!r} target {target!r} names"
                    " no known engine setting"
                )
            _validate_expr(value, ctx)

    for host_evidence in program.host_evidence.values():
        for host_operand in host_evidence.entries():
            _validate_expr(host_operand.expr, ctx)

    # 13. tests — each names a body-backed function taking the parameter its cases fill.
    for declaration_id, test in program.tests.items():
        entry = f"tests entry for declaration_id={declaration_id!r}"
        function = program.functions.get(test.function_id)
        if function is None or not isinstance(function.impl, IrFunctionBody):
            raise InvalidIrError(f"{entry} names no linked function")
        if len(function.params) != (0 if test.cases is None else 1):
            raise InvalidIrError(
                f"{entry} disagrees with its function's {len(function.params)} parameter(s)"
            )
        for expr in (test.cases, test.case_show):
            if expr is not None:
                _validate_expr(expr, ctx)

    # 6. type descriptor table — each entry must be consistent.
    for type_descriptor in program.type_descriptors.values():
        _validate_type_descriptor(type_descriptor, ctx)
    _validate_descriptor_tables(program, ctx)

    # (Sources table has no key/id consistency invariant beyond being keyed by
    # SourceId; key consistency is structural to dict construction.)


def _validate_program_param(param: IrProgramParam, ctx: _Context) -> None:
    """Validate a single ``IrProgramParam`` descriptor.

    Called only from :func:`_validate_program_tables`, itself run only in the
    deep tier.
    """
    decoder = param.external_decoder
    if decoder.decode is not None:
        _check_decode_nominals(decoder.decode, decoder.defs, ctx)


_CONSTANT_NODES = (
    IrConstInt,
    IrConstDecimal,
    IrConstBool,
    IrConstText,
    IrConstUnit,
    IrConstJsonNull,
)


def _literal_descriptor(operand: IrExpr, ctx: _Context) -> TypeDescriptor | None:
    """Deep tier: the table entry a literal descriptor operand names, else ``None``.

    A composition's descriptor is known only at run time.
    """
    if ctx.deep and isinstance(operand, IrTypeDescriptor):
        return ctx.program.type_descriptors.get(operand.descriptor_id)
    return None


def _validate_output_operands(
    node: IrAsk | IrAskRequest | IrSessionAsk | IrExec, ctx: _Context
) -> None:
    """Validate the ``descriptor``, ``format`` and ``strict_json`` operands of an output node.

    Deep tier: constant ``format`` / ``strict_json`` operands must be of their type and, against
    a literal descriptor, must not conflict with it (``TypeDescriptor.option_conflict``).
    Non-constant operands are not constrained.
    """
    _validate_expr(node.descriptor, ctx)
    _validate_expr(node.format, ctx)
    if node.strict_json is not None:
        _validate_expr(node.strict_json, ctx)
    if not ctx.deep:
        return
    if isinstance(node.format, _CONSTANT_NODES) and not isinstance(node.format, IrConstText):
        raise InvalidIrError("output format operand constant must be text")
    if isinstance(node.strict_json, _CONSTANT_NODES) and not isinstance(
        node.strict_json, IrConstBool
    ):
        raise InvalidIrError("output strict_json operand constant must be bool")
    referenced = _literal_descriptor(node.descriptor, ctx)
    if (
        referenced is not None
        and isinstance(node.format, IrConstText)
        and (node.strict_json is None or isinstance(node.strict_json, IrConstBool))
    ):
        strict = None if node.strict_json is None else node.strict_json.value
        conflict = referenced.option_conflict(node.format.value, strict)
        if conflict is not None:
            raise InvalidIrError(f"output operands conflict with the descriptor: {conflict}")


def _validate_type_descriptor(descriptor: TypeDescriptor, ctx: _Context) -> None:
    """Validate a ``TypeDescriptor`` entry (deep tier).

    The decode walk and term reference only registered nominals.
    """
    if (descriptor.codec == "none") != (descriptor.decode is None):
        raise InvalidIrError(f"TypeDescriptor {descriptor.label!r} codec disagrees with its decode")
    if descriptor.decode is not None:
        _check_decode_nominals(descriptor.decode.decode, descriptor.decode.defs, ctx)
    _check_term(descriptor.term, None, ctx)
    _check_term(descriptor.display, None, ctx, display=True)


def _check_term(term: TypeTerm, arity: int | None, ctx: _Context, *, display: bool = False) -> None:
    """Deep tier: *term* only names shaped nominals, with the declared argument counts.

    A closed term (``arity`` ``None``) has no parameter leaf; an open one only leaves
    below *arity*. Only a *display* term names aliases.
    """
    shapes = ctx.program.nominal_shapes
    for index in param_indices(term):
        if arity is None or index >= arity:
            raise InvalidIrError(f"type term has a stray parameter ${index}")
    pending = [term]
    while pending:
        current = pending.pop()
        if isinstance(current, AliasTerm):
            if not display:
                raise InvalidIrError(f"type term names alias {current.name!r}")
            _check_term(current.target, len(current.args), ctx, display=True)
        if isinstance(current, NominalTerm):
            shape = shapes.get(current.nominal)
            if shape is None:
                raise InvalidIrError(
                    f"type term names nominal {current.nominal!r} which has no shape"
                )
            if len(current.args) != shape.param_count:
                raise InvalidIrError(
                    f"type term applies {shape.display.name} to {len(current.args)} arguments"
                )
        pending.extend(term_children(current))


def _validate_extern_result(extern: ExternFunctionBody, ctx: _Context) -> None:
    """Deep tier: an extern's result is well formed; its leaves and callables name written
    operands, and no more entries are hidden than it takes.
    """
    if extern.hidden_count > extern.evidence_count:
        raise InvalidIrError(
            f"extern {extern.name!r} has {extern.hidden_count} hidden entries"
            f" but takes {extern.evidence_count} evidence operands"
        )
    written = extern.evidence_count - extern.hidden_count
    _check_term(extern.result, len(extern.result_leaves), ctx)
    _check_term(extern.result_display, len(extern.result_leaves), ctx, display=True)
    for operand in extern.result_leaves:
        if operand is not None and operand >= written:
            raise InvalidIrError(
                f"extern {extern.name!r} resolves a result leaf by operand {operand}"
                f" but takes {written} written evidence operands"
            )
    for adapted in extern.callables:
        if adapted.operand >= written:
            raise InvalidIrError(
                f"extern {extern.name!r} adapts operand {adapted.operand}"
                f" but takes {written} written evidence operands"
            )
        _validate_expr(adapted.closure, ctx)


def _validate_descriptor_tables(program: ExecutableProgram, ctx: _Context) -> None:
    """Deep tier: templates are well formed, shapes' terms, members and bases are shaped and
    every shaped nominal has facts.
    """
    missing = program.nominal_shapes.keys() - program.nominal_facts.keys()
    if missing:
        raise InvalidIrError(f"nominals {sorted(n.value for n in missing)!r} lack facts")
    for template in program.descriptor_templates.values():
        indices = set(param_indices(template.term)) | set(param_indices(template.display))
        if indices != set(range(template.arity)) or isinstance(template.display, ParamTerm):
            raise InvalidIrError(
                "a template does not number its parameters from 0, or is a bare parameter"
            )
        _check_term(template.term, template.arity, ctx)
        _check_term(template.display, template.arity, ctx, display=True)
    for shape in program.nominal_shapes.values():
        count = shape.param_count
        for term in shape_terms(shape):
            _check_term(term, count, ctx)
        for display in shape_displays(shape):
            _check_term(display, count, ctx, display=True)
        if isinstance(shape, EnumShape):
            for member in shape.members:
                member_shape = program.nominal_shapes.get(member.nominal)
                if not isinstance(member_shape, RecordShape):
                    raise InvalidIrError(
                        f"enum {shape.display.name} has a member without a record shape"
                    )
                if len(member.args) != member_shape.param_count:
                    raise InvalidIrError(
                        f"enum {shape.display.name} applies a member to"
                        f" {len(member.args)} arguments"
                    )
        elif isinstance(shape, ExceptionShape) and shape.base is not None:
            if not isinstance(program.nominal_shapes.get(shape.base), ExceptionShape):
                raise InvalidIrError(
                    f"exception {shape.display.name} has a base without an exception shape"
                )


# ---------------------------------------------------------------------------
# Payload dominance verdict (deep tier)
# ---------------------------------------------------------------------------


def _check_payload_dominance(ctx: _Context) -> None:
    """Check that every visited expression is dominated by the payloads it needs.

    Run once the traversal has met every arm, so ``ctx.payload_symbols`` is
    complete and the recorded requirements can be reduced to actual payload
    symbols. A node's dominators are the intersection over all incoming paths,
    so requiring a payload it does not dominate means at least one path to the
    node fails to bind that payload — independent of traversal order, which
    preserves DAG sharing.
    """
    for identifier, requirements in ctx.payload_requirements.items():
        if not requirements:
            continue
        missing = (requirements & ctx.payload_symbols) - ctx.dominators[identifier]
        if missing:
            symbol = next(iter(missing))
            raise InvalidIrError(
                f"IrLoad references payload symbol_id={symbol.value!r} outside a binding IrCaseArm"
            )


def _validate_exception_field_encodes(program: ExecutableProgram, ctx: _Context) -> None:
    """Check every exception nominal has a complete, well-formed field-encode table entry."""
    unencoded = sorted(
        nominal.value
        for nominal, descriptor in program.nominals.items()
        if descriptor.kind is NominalKind.EXCEPTION
        and nominal not in program.exception_field_encodes
    )
    if unencoded:
        raise InvalidIrError(f"exception nominals {unencoded!r} lack field encodes")
    for nominal, field_encodes in program.exception_field_encodes.items():
        descriptor = program.nominals.get(nominal)
        if descriptor is None or descriptor.kind is not NominalKind.EXCEPTION:
            raise InvalidIrError(
                "exception field encodes reference an unregistered non-exception nominal "
                f"{nominal!r}"
            )
        field_names: set[str] = set()
        json_names: set[str] = set()
        for field_encode in field_encodes:
            # A duplicate field name necessarily duplicates that one field's
            # single descriptor-declared JSON name too, so it always trips
            # the JSON-name checks below -- no separate check is needed here.
            field_names.add(field_encode.field_name)
            if field_encode.field_name not in descriptor.fields:
                raise InvalidIrError(
                    "exception field encodes reference unknown field "
                    f"{field_encode.field_name!r} of nominal {nominal!r}"
                )
            field_index = descriptor.fields.index(field_encode.field_name)
            if field_encode.json_name != descriptor.field_json_names[field_index]:
                raise InvalidIrError(
                    "exception field encode JSON name "
                    f"{field_encode.json_name!r} disagrees with nominal {nominal!r}'s"
                    f" own JSON name for field {field_encode.field_name!r}"
                )
            if field_encode.json_name in json_names:
                raise InvalidIrError(
                    "exception field encodes duplicate JSON name "
                    f"{field_encode.json_name!r} of nominal {nominal!r}"
                )
            json_names.add(field_encode.json_name)
            if field_encode.plan is not None:
                _check_encode_nominals(field_encode.plan.root, field_encode.plan.definitions, ctx)
        missing_fields = set(descriptor.fields) - field_names
        if missing_fields:
            raise InvalidIrError(
                f"exception field encodes for nominal {nominal!r} omit fields "
                f"{sorted(missing_fields)!r}"
            )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate_ir(
    program: ExecutableProgram,
    *,
    deep: bool = True,
    validated_modules: frozenset[ModuleId] = frozenset(),
) -> None:
    """Validate the structural integrity of ``program``.

    :param program: the ``ExecutableProgram`` to validate.
    :param deep: when ``True`` (default) runs cheap + deep checks; when
        ``False`` runs only the cheap node-local tier (no table lookups).
    :param validated_modules: modules whose own IR (initializers, function
        bodies, parameter defaults, extern results) was already validated
        against tables identical to these; it is not walked again. Their
        table entries are still checked.
    :raises InvalidIrError: on the first violation found, with a message
        identifying the offending node or table entry.
    """
    ctx = _Context(
        program, deep=deep, check_payload_dominance=deep, validated_modules=validated_modules
    )

    if deep:
        _validate_program_tables(ctx)

    for module_id, em in program.modules.items():
        if module_id in validated_modules:
            continue
        for node in em.initializers:
            _validate_expr(node, ctx)
    for symbol, definition in program.parse_definitions.items():
        if ctx.deep:
            if symbol not in program.symbols:
                raise InvalidIrError(f"parse definition symbol_id={symbol.value!r} has no symbol")
            for ref in definition.refs:
                _check_parse_definition(ref, ctx)
            if program.symbols[symbol].owner in validated_modules:
                continue
        _validate_location(definition.location, ctx)
        ctx.scoped_symbols = frozenset(definition.captures or ())
        for part in (definition.value, definition.descriptor):
            if part is not None:
                _validate_expr(part, ctx)
        ctx.scoped_symbols = frozenset()
    for default in program.builtin_setting_defaults.values():
        _validate_expr(default, ctx)

    if deep:
        _validate_exception_field_encodes(program, ctx)
        _check_payload_dominance(ctx)
        _check_foreign_uses(ctx)
