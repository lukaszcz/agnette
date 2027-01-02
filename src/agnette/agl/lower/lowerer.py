"""Per-module lowerer for the AgL typeless execution IR.

Lowers one checked module as a worker of whole-program linking. Every implicit
coercion is inserted explicitly at compile time via
``compile_coercion``; the evaluator switches only on pre-resolved ``Coercion``
descriptors and never inspects value types at runtime.

The lowerer trusts its checked input: side tables are indexed directly, and
checker-guaranteed shapes are narrowed with ``cast`` rather than re-checked.

Dispatch uses structural ``match`` with a final ``assert_never`` arm.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import assert_never, cast

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.ir.builtin_nominals import (
    NO_BUILTIN_DECLARATIONS,
    BuiltinNominals,
)
from agnette.agl.ir.builtin_vars import builtin_var_key
from agnette.agl.ir.contracts import (
    ConversionFailureMode,
    ConversionStrategy,
    DecodeSource,
    ExceptionFieldEncode,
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
    IrCapture,
    IrCase,
    IrCaseArm,
    IrCaseKey,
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
    IrFunctionParam,
    IrGenericCast,
    IrIf,
    IrIfBranch,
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
    IrParseDefinition,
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
    IrUpdateRecord,
    UseDefault,
)
from agnette.agl.ir.operations import (
    AS_DECIMAL_OPERATION,
    ArithKind,
    ArithOp,
    CmpOp,
    ContainsKind,
    CopyKind,
    IndexKind,
    IntToDecimal,
    MutableIndexKind,
    NumericKind,
)
from agnette.agl.ir.program import (
    DescriptorTables,
    EvidenceCallable,
    ExternFunctionBody,
    FunctionDescriptor,
    HostEvidence,
    HostOperand,
    IrFunctionBody,
    NominalDescriptor,
    ResolvedResource,
    SourceFile,
    SymbolDescriptor,
)
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id
from agnette.agl.lower.coercions import compile_coercion
from agnette.agl.lower.conversions import (
    ConversionCastKind,
    DecodingConversion,
    TotalConversion,
    plan_conversion,
)
from agnette.agl.lower.descriptors import DescriptorRegistry
from agnette.agl.lower.nominal_descriptors import (
    implied_slot_name,
    nominal_descriptor,
    trait_slot_names,
)
from agnette.agl.matchcompile import (
    BoolConstructor,
    CompiledMatchSite,
    Constructor,
    Decision,
    DecisionDecompose,
    DecisionLeaf,
    DecisionSwitch,
    FieldOccurrenceProvenance,
    LiteralKind,
    NominalConstructor,
    Occurrence,
    OccurrenceId,
)
from agnette.agl.modules.ids import (
    STD_CONFIG_ID,
    STD_ENV_ID,
    ModuleId,
)
from agnette.agl.scope.bindings import ModuleBindingReferences
from agnette.agl.scope.symbols import (
    BUILTIN_CALL_NAMES,
    BinderKind,
    BindingRef,
    BuiltinKind,
    BuiltinStaticKind,
    ConstructorRef,
    builtin_type_static_kind,
)
from agnette.agl.semantics.completion import derived_completion
from agnette.agl.semantics.evidence import (
    DecodableEv,
    DerivedEv,
    EvidenceTerm,
    ExplicitEv,
    GivenEv,
    HostEvidenceTerms,
    HostTerm,
    ImpliedEv,
    InstanceEv,
    ParseDefinitionEv,
    ParseEntryEv,
    ParseGroupEv,
    ParseReadingEv,
    ParseRefEv,
    TermEv,
    complete_instance,
    evidence_entries,
    evidence_reads,
    host_show_term,
    instance_decls,
    instance_terms,
    is_closed,
    member_implied,
    renders_custom,
    takes_evidence,
    term_operands,
    type_var_leaves,
    walk_evidence,
)
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.traits import ConstraintSpec, SuperStep
from agnette.agl.semantics.type_table import (
    RESERVED_FIELD_DEFAULT_VALUES,
    MethodDef,
    ReservedFieldDefault,
    TraitMember,
    TypeDef,
    TypeTable,
)
from agnette.agl.semantics.type_table import (
    InstanceDef as InstanceSignature,
)
from agnette.agl.semantics.types import (
    BUILTIN_EXCEPTIONS,
    BUILTIN_PRELUDE_TYPES,
    ArrayType,
    BoolType,
    BottomType,
    CastKind,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InternedTypeId,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypePool,
    TypeVarType,
    runtime_label,
    substitute,
)
from agnette.agl.semantics.values import BoolValue
from agnette.agl.syntax.nodes import (
    ArrayLit,
    AssignStmt,
    AssignTarget,
    BinaryOp,
    BinOp,
    Block,
    BoolLit,
    Break,
    BuiltinVarDecl,
    Call,
    CallArg,
    CallFields,
    Case,
    CaseBranch,
    Cast,
    CatchClause,
    CompleteCall,
    Constraint,
    Continue,
    DecimalLit,
    DictLit,
    ElseSentinel,
    EnumDef,
    EvidenceApply,
    ExceptionDef,
    ExportDecl,
    Expr,
    FieldAccess,
    FieldTarget,
    FuncDef,
    If,
    IfBranch,
    ImportDecl,
    IndexAccess,
    IndexTarget,
    InfixDecl,
    InstanceDeclaration,
    InstanceDef,
    InstanceValueDef,
    InterpSegment,
    IntLit,
    IsTest,
    Item,
    Lambda,
    LetDecl,
    Loop,
    NameTarget,
    NullLit,
    OperatorRef,
    Param,
    Pattern,
    Placeholder,
    Raise,
    RecordDef,
    RecordUpdate,
    Return,
    ScopeRegion,
    StringLit,
    Template,
    TextSegment,
    TraitDef,
    Try,
    TypeAlias,
    TypeApply,
    UnaryNeg,
    UnaryNot,
    UnitLit,
    UseDecl,
    VarDecl,
    VariantDef,
    VarRef,
    is_complete_call,
    pattern_binder_candidates,
    scoped_public_name,
    static_items,
)
from agnette.agl.syntax.resources import ResourceError, resolve_resource, resource_path
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.builtin_contracts import BUILTIN_TRAIT_MEMBERS
from agnette.agl.typecheck.env import (
    CheckedModule,
    FunctionSignature,
    MemberScheme,
    PartialCallSpec,
)
from agnette.agl.typecheck.member_evidence import (
    deferred_member_evidence,
    initialization_bindings,
    peel_applications,
)
from agnette.util.graph import toposort
from agnette.util.text import normalize_newlines

__all__ = ["InitializerOrigin", "_LinkState", "builtin_nominals_from_declarations"]


def reserved_fallback_superseded(name: str, type_table: TypeTable) -> bool:
    """Return whether a loaded standard declaration owns the built-in *name*.

    A reserved shape stands in for the standard declaration of its name. Once
    any standard-library module declares that name, the source declaration is
    the identity the host mints and the fallback is unreachable.
    """
    return type_table.standard_builtin_declaration(name) is not None


#: Location of host-constant IR, which has no source text and never raises.
_HOST_CONSTANT_LOCATION = Location(
    source_id=HOST_SOURCE_ID, start_offset=0, end_offset=0, start_line=1, start_col=0
)


def _derived_evidence(
    term: DerivedEv,
    args: tuple[IrExpr, ...],
    table: TypeTable,
    symbol_of: Callable[[int], SymbolId],
    location: Location,
) -> IrExpr:
    """Build the derived trait value of *term*, from the evidence *args* of its parts."""
    nominal = NominalId(table.builtin_trait(term.trait).decl_id)
    if term.plan is not None:
        return IrShowEvidence(
            location=location,
            nominal=nominal,
            plan=term.plan,
            instances=tuple(
                IrLoad(location=location, symbol=symbol_of(decl)) for decl in term.plan.instances
            ),
            givens=args,
        )
    if term.trait is BuiltinTrait.COMPLETE:
        completion = derived_completion(term.type, table)
        return IrDerivedEvidence(
            location=location,
            nominal=nominal,
            candidates=completion.own if completion.payload is None or args else (),
            payload=args[0] if args else None,
        )
    return IrDerivedEvidence(location=location, nominal=nominal)


def lower_closed_show(
    term: EvidenceTerm,
    table: TypeTable,
    symbol_of: Callable[[int], SymbolId],
    function_of: Callable[[int], FunctionId],
    descriptors: DescriptorRegistry,
) -> IrExpr:
    """Lower closed ``Show`` evidence where no module is being lowered: at linking, and for a
    session's listings.

    A contextual instance, or one with hidden entries, is built anew by its function; the
    type terms it takes publish their shapes through *descriptors*.
    """
    location = _HOST_CONSTANT_LOCATION
    if isinstance(term, TermEv):
        return descriptors.term_operand(term.type, {}, location)
    assert isinstance(term, InstanceEv | DerivedEv)
    args = tuple(
        lower_closed_show(arg, table, symbol_of, function_of, descriptors) for arg in term.args
    )
    if isinstance(term, DerivedEv):
        return _derived_evidence(term, args, table, symbol_of, location)
    if not term.args:
        return IrLoad(location=location, symbol=symbol_of(term.decl))
    return IrDirectCall(location=location, function_id=function_of(term.decl), arguments=args)


def _signature_labels(sig: FunctionSignature) -> tuple[tuple[str, ...], str]:
    """Return the descriptor display labels of *sig*'s parameters and result."""
    return tuple(runtime_label(spec.type) for spec in sig.params), runtime_label(sig.result)


def _host_constant_ir(value: ReservedFieldDefault) -> IrExpr:
    """Lower one host-side reserved field default to the IR that rebuilds it."""
    match value:
        case NominalId() as member:
            return IrMakeRecord(location=_HOST_CONSTANT_LOCATION, nominal=member, fields=())
        case BoolValue(value=flag):
            return IrConstBool(location=_HOST_CONSTANT_LOCATION, value=flag)
        case text:
            return IrConstText(location=_HOST_CONSTANT_LOCATION, value=text.value)


def reserved_field_defaults(typedef: TypeDef) -> tuple[IrExpr | None, ...] | None:
    """Lower a reserved record's host-side field defaults into its descriptor defaults.

    A reserved fallback has no source default expression; its descriptor
    instead gets the constants of
    :data:`~agnette.agl.semantics.type_table.RESERVED_FIELD_DEFAULT_VALUES`, the
    same values host engine-setting decode fills. ``None`` when *typedef*
    has none.
    """
    defaults = RESERVED_FIELD_DEFAULT_VALUES.get(typedef.decl_node_id)
    if defaults is None:
        return None
    return tuple(
        None if (value := defaults.get(index)) is None else _host_constant_ir(value)
        for index in range(len(typedef.fields))
    )


def _add_builtin_nominals(
    nominals: dict[NominalId, NominalDescriptor],
    type_table: TypeTable,
    field_defaults: "Mapping[NominalId, tuple[IrExpr | None, ...]]",
) -> None:
    """Register the host's reserved prelude and exception nominal descriptors.

    Record/enum field and variant names, and exception field names, are all
    resolved through *type_table* (every built-in prelude and exception type
    is seeded into every table by ``create_seeded_type_table``). *field_defaults*
    is the same accumulated link-state table every other nominal descriptor
    reads (see ``_LinkState.field_defaults``), holding a reserved identity's
    host-constant defaults (:func:`reserved_field_defaults`) once
    ``lower_program`` has registered them.

    A reserved identity a standard-library declaration supersedes is left out:
    the source declaration bears that name path, and nothing can reach the
    fallback.
    """
    for name, typ in BUILTIN_PRELUDE_TYPES.items():
        if reserved_fallback_superseded(name, type_table):
            continue
        nominal = NominalId(require_reserved_nominal_id(name))
        if isinstance(typ, ExceptionType):
            continue
        nominals[nominal] = nominal_descriptor(
            type_table.typedef_of(typ.decl_id),
            typ,
            type_table,
            bears_name_path=True,
            field_defaults=field_defaults,
            built=nominals,
        )

    for exc_name, exc_type in BUILTIN_EXCEPTIONS.items():
        if reserved_fallback_superseded(exc_name, type_table):
            continue
        descriptor = nominal_descriptor(
            type_table.exception_def(exc_type),
            exc_type,
            type_table,
            bears_name_path=True,
            field_defaults=field_defaults,
            built=nominals,
        )
        nominals[descriptor.nominal] = descriptor


def builtin_nominals_from_declarations(type_table: TypeTable) -> BuiltinNominals:
    """Return the built-in nominal table for every currently-resolved ``builtin`` declaration.

    Maps each bare name with a live ``builtin`` declaration to its own
    identity, read from
    :meth:`~agnette.agl.semantics.type_table.TypeTable.builtin_declarations`
    -- the SAME resolution (same forward-scan, last-match-wins tie-break,
    same orphan skip) the checker itself queries
    (:meth:`~agnette.agl.semantics.type_table.TypeTable.builtin_declaration`) to
    type a host call (e.g. ``shell``'s result type) against a
    program's selected declaration, rather than an independent walk of the
    modules' ASTs. Enum members are derived from those same definitions, with
    the loaded standard-library members retained separately for nested standard
    host representations. A name no declaration claims is absent and uses a
    reserved fallback (see
    :meth:`~agnette.agl.ir.builtin_nominals.BuiltinNominals.resolve`).
    """
    declarations = type_table.builtin_declarations()
    declared = {name: NominalId(typedef.decl_node_id) for name, typedef in declarations.items()}

    def member_nominals(
        definitions: Mapping[str, TypeDef],
    ) -> dict[tuple[str, str], NominalId]:
        return {
            (name, member.name): NominalId(member.decl_id)
            for name, typedef in definitions.items()
            for member in typedef.members
        }

    return BuiltinNominals(
        declared=declared,
        members=member_nominals(declarations),
        standard_members=member_nominals(type_table.standard_builtin_declarations()),
    )


# ---------------------------------------------------------------------------
# Internal lowerer state (one instance per module lowered)
# ---------------------------------------------------------------------------


def _nested_instance(term: EvidenceTerm) -> InstanceEv | DerivedEv | None:
    """Return the instance or derived value whose evidence *term* is, if it is one's."""
    return term if isinstance(term, (InstanceEv, DerivedEv)) else None


@dataclass(frozen=True, slots=True)
class InitializerOrigin:
    """Source item behind an initializer and its recorded leading-group status.

    ``is_function`` means the item contributed a function closure emitted in
    the leading group regardless of source position; it is recorded here so
    consumers do not re-derive that fact from the AST.
    """

    source_index: int
    is_function: bool


#: An evidence parameter of a function: a constraint entry, or a hidden entry.
type _EvidenceKey = int | ImpliedEv


type _InstanceShape = tuple[
    int | tuple[BuiltinTrait, Type | InternedTypeId],
    tuple[int | tuple[int, object] | EvidenceTerm, ...],
]


@dataclass(frozen=True, slots=True)
class _SharedInstance:
    """A module-level static holding the trait value of a closed block-instance term.

    ``build`` is the instance function's call that constructs it, bound to ``symbol``.
    """

    term: InstanceEv
    source_index: int
    symbol: SymbolId
    build: IrDirectCall


@dataclass(slots=True)
class _FreeUses:
    """An expression's free bindings, evidence reads and exits targeting enclosing code."""

    bindings: dict[int, BindingRef] = field(default_factory=dict)
    evidence: set[_EvidenceKey] = field(default_factory=set)
    return_exit: Return | None = None
    loop_exit: Break | Continue | None = None


@dataclass(slots=True)
class _ModuleAllocation:
    """The symbol and function id cursors of one module's own allocation namespace.

    The namespace is ``[program.node_id << 32, (program.node_id + 1) << 32)``. A parsed
    module's node ids are content-addressed, so the ids it allocates here do not depend
    on the program linking it: its lowered IR is reusable across programs and processes,
    and a module artifact is exactly the entries inside its namespace.
    """

    next_sym: int
    next_fn: int


@dataclass(slots=True)
class _LinkState:
    """The tables and id cursors one link accumulates over the modules it lowers.

    ``next_sym`` and ``next_fn`` are the link-local cursors a REPL entry allocates from;
    every other module allocates from its own :class:`_ModuleAllocation`, held in
    ``module_allocations`` by its program node id. ``next_source`` numbers REPL entry
    sources in the negative namespace below the host sentinel; modules use node ids. A session
    keeps one state across its entries and restores a :meth:`snapshot` to roll back.
    """

    next_sym: int = 0
    next_fn: int = 0
    next_source: int = 0
    module_allocations: dict[int, _ModuleAllocation] = field(default_factory=dict)
    decl_to_sym: dict[int, SymbolId] = field(default_factory=dict)
    fn_node_to_sym: dict[int, SymbolId] = field(default_factory=dict)
    fn_node_to_id: dict[int, FunctionId] = field(default_factory=dict)
    # The function holding each trait member's default body, by the member's node id.
    default_body_ids: dict[int, FunctionId] = field(default_factory=dict)
    symbols: dict[SymbolId, SymbolDescriptor] = field(default_factory=dict)
    functions: dict[FunctionId, FunctionDescriptor] = field(default_factory=dict)
    nominals: dict[NominalId, NominalDescriptor] = field(default_factory=dict)
    # Lowered constructor field defaults, keyed by the declaring record/
    # exception/enum-variant's own identity, one entry per field in
    # declaration order (``None`` for a required field). Populated while a
    # declaring module's own items are lowered (``_Lowerer._lower_field_defaults``)
    # and read back once every module has been processed, building nominal
    # descriptors (``record_descriptor``/``exception_descriptor`` in
    # ``lower/nominal_descriptors.py``) — the constructor counterpart of
    # ``IrFunctionParam.default``, persisted across REPL entries like
    # ``functions``/``symbols`` so an already-linked module's descriptors keep
    # their defaults without being lowered again.
    field_defaults: dict[NominalId, tuple[IrExpr | None, ...]] = field(default_factory=dict)
    parse_definitions: dict[SymbolId, IrParseDefinition] = field(default_factory=dict)
    builtin_nominals: BuiltinNominals = NO_BUILTIN_DECLARATIONS
    sources: dict[SourceId, SourceFile] = field(default_factory=dict)
    descriptor_tables: DescriptorTables = field(default_factory=DescriptorTables)
    exception_field_encodes: dict[NominalId, tuple[ExceptionFieldEncode, ...]] = field(
        default_factory=dict
    )
    # Lowering's published initializer-to-source-item mapping is the sole
    # source of that correspondence. REPL promotion reads it rather than
    # re-classifying source items; the entry mapping is overwritten before
    # promotion consumes it on each REPL entry.
    initializer_origins: dict[ModuleId, tuple[InitializerOrigin, ...]] = field(default_factory=dict)
    # The libraries whose IR was self-validated against these tables, which later entries
    # only add to.
    validated_libraries: frozenset[ModuleId] = frozenset()

    def snapshot(self) -> "_LinkState":
        """Return an independent copy for the REPL's rollback snapshot.

        Every mapping and mutable module cursor is copied; counters and
        immutable values are shared. Reflective (``dataclasses.fields``/``getattr``)
        copying is not an option under this repository's
        ``disallow_any_expr`` mypy setting -- every dynamic-attribute
        expression is typed ``Any``. Defined beside the field list so a newly added
        field is copied by the same edit that adds it, not by a distant caller that
        can silently forget it.
        """
        return _LinkState(
            next_sym=self.next_sym,
            next_fn=self.next_fn,
            next_source=self.next_source,
            module_allocations={
                key: replace(value) for key, value in self.module_allocations.items()
            },
            decl_to_sym=dict(self.decl_to_sym),
            fn_node_to_sym=dict(self.fn_node_to_sym),
            fn_node_to_id=dict(self.fn_node_to_id),
            default_body_ids=dict(self.default_body_ids),
            symbols=dict(self.symbols),
            functions=dict(self.functions),
            nominals=dict(self.nominals),
            field_defaults=dict(self.field_defaults),
            parse_definitions=dict(self.parse_definitions),
            builtin_nominals=self.builtin_nominals,
            sources=dict(self.sources),
            descriptor_tables=self.descriptor_tables.copy(),
            exception_field_encodes=dict(self.exception_field_encodes),
            initializer_origins=dict(self.initializer_origins),
            validated_libraries=self.validated_libraries,
        )


@dataclass(frozen=True, slots=True)
class _OwnEvidence:
    """The evidence a polymorphic trait member's value takes ahead of its arguments.

    ``entries`` are the constraint-block entries it supplies, numbered as the checker's
    givens are (``CheckedModule.member_evidence_bases``), then its hidden entries.
    """

    entries: tuple[_EvidenceKey, ...]


@dataclass(frozen=True, slots=True)
class _Operand:
    """A lowered binary-operator operand with its checked type and location."""

    ir: IrExpr
    type: Type
    location: Location


#: The host operations a built-in call, built-in value, or bound built-in
#: method can lower to. One closed space over the three classifications the
#: checker records: a free built-in, a built-in type static, and a session
#: lifecycle operation.
_BuiltinOp = BuiltinKind | BuiltinStaticKind | IrSessionOpKind

#: Every spelling of a ``builtin def`` -- free function or method -- that
#: dispatches a host operation, mapped to it.
_BUILTIN_OPS: dict[str, _BuiltinOp] = {
    **BUILTIN_CALL_NAMES,
    "shell": BuiltinKind.SHELL,
    **{op.value: op for op in IrSessionOpKind},
}

#: The argument name each session operation that takes one accepts. Every
#: other session operation is receiver-only.
_SESSION_OP_ARGUMENTS: dict[IrSessionOpKind, str] = {
    IrSessionOpKind.CHAT: "prompt",
    IrSessionOpKind.COMPACT: "instructions",
    IrSessionOpKind.SET_NAME: "name",
}


@dataclass(frozen=True, slots=True)
class _CallOperand:
    """An operand of a call or make, lowered ahead of the node that evaluates it.

    *position* is its place in the node's own order of evaluating operands, ``None`` when that
    order is unspecified.
    """

    ir: IrExpr
    observable: bool
    position: int | None = None


@dataclass(frozen=True, slots=True)
class _BuiltinOperands[T]:
    """The operands one built-in host operation reads: source expressions or lowered IR.

    ``value`` is the operation's leading operand: the printed, rendered,
    copied or parsed value, an ``ask`` prompt, an ``exec`` command, an
    ``open`` agent, or a session receiver. Every other slot is read by the
    operations that declare it, and ``None`` selects the host default.
    """

    value: T | None = None
    agent: T | None = None
    session: T | None = None
    argument: T | None = None
    transport: T | None = None
    name: T | None = None
    pretty: T | None = None
    quote_strings: T | None = None
    env: T | None = None
    cwd: T | None = None
    timeout: T | None = None
    sandbox: T | None = None
    path: str | None = None
    parse_error_retries: T | None = None
    format: T | None = None
    strict_json: T | None = None

    @property
    def subject(self) -> T:
        """The leading operand, which every operation that reads one is given."""
        return cast(T, self.value)

    def map[U](self, convert: Callable[[T], U]) -> "_BuiltinOperands[U]":
        """The same placement with every operand converted."""

        def lift(operand: T | None) -> U | None:
            return None if operand is None else convert(operand)

        return _BuiltinOperands(
            value=lift(self.value),
            agent=lift(self.agent),
            session=lift(self.session),
            argument=lift(self.argument),
            transport=lift(self.transport),
            name=lift(self.name),
            pretty=lift(self.pretty),
            quote_strings=lift(self.quote_strings),
            env=lift(self.env),
            cwd=lift(self.cwd),
            timeout=lift(self.timeout),
            sandbox=lift(self.sandbox),
            path=self.path,
            parse_error_retries=lift(self.parse_error_retries),
            format=lift(self.format),
            strict_json=lift(self.strict_json),
        )

    def with_receiver(
        self, op: "_BuiltinOp", receiver: T, *, is_session: bool
    ) -> "_BuiltinOperands[T]":
        """Place a built-in method's receiver in the slot *op* reads it from.

        An ``ask`` dispatches on its receiver (an agent, or a session it is
        asked on) while keeping the prompt as its leading operand; every other
        receiver method operates on the receiver itself.
        """
        if op is BuiltinKind.ASK or op is BuiltinKind.ASK_REQUEST:
            return replace(
                self,
                agent=None if is_session else receiver,
                session=receiver if is_session else None,
            )
        return replace(self, value=receiver)


@dataclass(frozen=True, slots=True)
class _BuiltinCall:
    """A call of a built-in: its operation, its arguments, and a method's receiver.

    *call* holds the arguments other than the receiver; *dotted* tells ``x.f(...)`` from
    the qualified ``T::f(x, ...)``.
    """

    op: _BuiltinOp
    call: Call
    receiver: CallArg | None = None
    is_session: bool = False
    dotted: bool = False


# Literals: expressions whose evaluation has no effect and does not depend on any.
_LITERALS = (IntLit, DecimalLit, BoolLit, StringLit, NullLit, UnitLit)

# The binders whose loads can be unobservable: see ``_Lowerer._is_observable``.
_IMMUTABLE_BINDER_KINDS = frozenset(
    {
        BinderKind.let_binding,
        BinderKind.param_binding,
        BinderKind.loop_var_binding,
        BinderKind.catch_binder,
        BinderKind.pattern_binding,
    }
)

_LITERAL_CASE_KINDS: dict[LiteralKind, IrLiteralKind] = {
    LiteralKind.NUMERIC: IrLiteralKind.NUMERIC,
    LiteralKind.TEXT: IrLiteralKind.TEXT,
    LiteralKind.NULL: IrLiteralKind.NULL,
}

_ARITH_OP_MAP: dict[BinOp, ArithOp] = {
    BinOp.ADD: ArithOp.ADD,
    BinOp.SUB: ArithOp.SUB,
    BinOp.MUL: ArithOp.MUL,
}

_CMP_OP_MAP: dict[BinOp, CmpOp] = {
    BinOp.LT: CmpOp.LT,
    BinOp.LE: CmpOp.LE,
    BinOp.GT: CmpOp.GT,
    BinOp.GE: CmpOp.GE,
}


def _int_against_decimal(operand: Type, expected: Type) -> bool:
    """Whether an *operand* compared at *expected* is an int compared with decimals, exactly."""
    return isinstance(expected, DecimalType) and isinstance(operand, IntType)


def _evidence_params(env: Mapping[_EvidenceKey, SymbolId]) -> tuple[IrFunctionParam, ...]:
    return tuple(IrFunctionParam(symbol=sym, default=None) for sym in env.values())


def _decodable_operand(
    constraints: Sequence[ConstraintSpec], evidence: tuple[int, ...], name: str, table: TypeTable
) -> int | None:
    """Return the operand of the extern's ``Decodable`` entry for type variable *name*, if any."""
    decodable = table.builtin_trait(BuiltinTrait.DECODABLE, (TypeVarType(name),))
    return next(
        (
            operand
            for operand, entry in enumerate(evidence)
            if constraints[entry].trait == decodable
        ),
        None,
    )


class _Lowerer:
    """Holds all mutable state for one lowering pass."""

    def __init__(
        self,
        checked: CheckedModule,
        link: _LinkState,
        module_id: ModuleId,
        source_id: SourceId,
        source_text: str,
        sites: Mapping[int, CompiledMatchSite],
        shape_builder: ShapeBuilder,
        resource_root: Path | None = None,
        *,
        has_std_env: bool = False,
        implied: Mapping[int, tuple[ImpliedEv, ...]],
        stable_ids: bool = False,
        import_peers: frozenset[ModuleId] = frozenset(),
    ) -> None:
        self._checked = checked
        # The other modules of this module's import cycle.
        self._import_peers = import_peers
        self._member_slot_table: dict[int, tuple[NominalId, str]] | None = None
        self._link = link
        seed = checked.resolved.program.node_id << 32
        self._allocation = (
            link.module_allocations.setdefault(
                checked.resolved.program.node_id, _ModuleAllocation(seed, seed)
            )
            if stable_ids
            else link
        )
        self.resources: list[ResolvedResource] = []
        # This module's own contribution to ``link.field_defaults``, kept
        # alongside it so the module cache can capture exactly what this
        # lowering pass added (mirrors how ``lowerer.resources`` feeds
        # ``module_cache.capture``).
        self.field_defaults: dict[NominalId, tuple[IrExpr | None, ...]] = {}
        # This module's own descriptor-table entries, captured like ``field_defaults``.
        self.descriptor_tables = DescriptorTables()
        self._module_id = module_id
        self._source_id = source_id
        self._source_text = normalize_newlines(source_text)
        self._compiled_sites = sites
        self._resource_root = resource_root
        self._has_std_env = has_std_env
        # Shared TypeTable built during checking; resolves record/enum field
        # and variant shapes for constructor lowering, nominal descriptors,
        # and contract/param schema derivation.
        self._type_table: TypeTable = checked.type_env.type_table
        self._shape_builder = shape_builder
        self._descriptors = DescriptorRegistry(
            shape_builder,
            self._link.descriptor_tables,
            self.descriptor_tables,
        )
        self._return_expected_stack: list[Type] = []
        # The function whose body is being lowered, if any. A binding declared
        # there is owned by that function: it lives in a per-invocation call
        # frame, not in the module frame.
        self._current_function: FunctionId | None = None
        self._local_scopes: list[dict[int, SymbolId]] = []
        # The constants bound so far by the self-contained expression being lowered, by
        # declaration; ``None`` outside one.
        self._bound_constants: dict[int, IrBind] | None = None
        # ``_free_bindings`` by function node id: each enclosing function rescans nested lambdas.
        self._free_bindings_by_node: dict[int, _FreeUses] = {}
        # The evidence parameters of the function being lowered.
        # A closure that uses one captures it like any other binding (``_compute_captures_for``).
        self._evidence_env: dict[_EvidenceKey, SymbolId] = {}
        # The program's hidden evidence entries, by declaration id.
        self._implied = implied
        # In a trait's default body or dispatcher, the trait and the hidden evidence its
        # values hold, read from the trait value (evidence entry 0).
        self._slot_evidence: tuple[NominalId, frozenset[ImpliedEv]] | None = None
        # Occurrences whose evidence is already lowered, by node id: their operands reuse it
        # (a load of what a closure captured at creation, or an operand lowered ahead of the
        # call) instead of lowering the evidence again. ``None`` marks an entry still to lower.
        self._lowered_evidence_irs: dict[int, tuple[IrExpr | None, ...]] = {}
        # The static of each closed block-instance term met so far, in creation order
        # (``_instance_key``), and, by function, the terms whose statics its body
        # loads outside nested closures: building a term runs the instance functions of its
        # construction closure, which load those.
        self._instance_shapes: dict[_InstanceShape, int] = {}
        self._type_pool = TypePool()
        self._instance_keys: dict[int, tuple[InstanceEv | DerivedEv, int]] = {}
        self._shared_instances: dict[int, _SharedInstance] = {}
        # Each entry a parse reference stands for, and the symbols of this module's parse
        # definitions, by exact type.
        self._parse_terms: dict[ParseRefEv, ParseEntryEv] = {}
        self._parse_symbols: dict[object, SymbolId] = {}
        # While lowering one parse group: how its references load, the plan definition of each
        # type read, those of them open, and whether a definition is being lowered.
        self._parse_refs: dict[ParseRefEv, IrParseComponent] = {}
        self._parse_readings: dict[object, tuple[SymbolId, IrExpr | None]] = {}
        self._closed_parse_groups: dict[
            int,
            tuple[
                ParseGroupEv,
                dict[ParseRefEv, IrParseComponent],
                dict[object, tuple[SymbolId, IrExpr | None]],
            ],
        ] = {}
        self._open_refs: frozenset[ParseRefEv] = frozenset()
        self._lowering_closed_definition = False
        self._lowering_definition = False
        self._source_index = 0
        self._static_loads: dict[FunctionId, set[int]] = {}
        self._closures: dict[int, frozenset[int]] = {}
        self._frozen_statics = False
        # The explicit ``::{…}`` entry expressions met so far, by node id (``ExplicitEv``).
        self._explicit_entries: dict[int, Expr] = {}
        # The constraint-block entry each named constraint entry binds, by its node id.
        self._named_entries: dict[int, int] = {}

    @contextmanager
    def _return_context(self, expected: Type) -> Iterator[None]:
        """Track the coercion target for ``return`` inside a function body."""
        self._return_expected_stack.append(expected)
        try:
            yield
        finally:
            self._return_expected_stack.pop()

    @contextmanager
    def _evidence_scope(self, env: dict[_EvidenceKey, SymbolId]) -> Iterator[None]:
        """Lower code that reads the evidence parameters *env* (key → symbol)."""
        previous = self._evidence_env
        self._evidence_env = env
        try:
            yield
        finally:
            self._evidence_env = previous

    @contextmanager
    def _own_evidence_scope(
        self, own: _OwnEvidence | None, symbols: Sequence[SymbolId]
    ) -> Iterator[None]:
        """Lower code reading the *own* evidence of a polymorphic member, passed in *symbols*."""
        if own is None:
            yield
            return
        env = dict(self._evidence_env)
        env.update(zip(own.entries, symbols, strict=True))
        with self._evidence_scope(env):
            yield

    @contextmanager
    def _trait_slot_scope(self, trait: NominalId) -> Iterator[None]:
        """Lower code that reads the hidden evidence a value of *trait* holds."""
        self._slot_evidence = (trait, frozenset(self._implied_constraints(trait.value)))
        try:
            yield
        finally:
            self._slot_evidence = None

    def _evidence_symbol(self, read: _EvidenceKey) -> SymbolId:
        """The symbol that reading the evidence *read* loads: that of its parameter, else that
        of the trait value whose slot holds it.
        """
        symbol = self._evidence_env.get(read)
        return self._evidence_env[0] if symbol is None else symbol

    def _load_implied(self, need: ImpliedEv, location: Location) -> IrExpr:
        """Load the hidden evidence *need*: a parameter, or a slot of the trait value."""
        loaded = IrLoad(location=location, symbol=self._evidence_symbol(need))
        if need in self._evidence_env:
            return loaded
        assert self._slot_evidence is not None
        return IrField(
            location=location,
            value=loaded,
            nominal=self._slot_evidence[0],
            field=implied_slot_name(need),
        )

    def _allocate_evidence_params(
        self,
        constraints: tuple[ConstraintSpec, ...],
        fn_id: FunctionId,
        implied: tuple[ImpliedEv, ...] = (),
    ) -> dict[_EvidenceKey, SymbolId]:
        """Allocate one parameter per evidence-taking entry of *constraints*, then of *implied*."""
        keys: tuple[_EvidenceKey, ...] = (
            *evidence_entries(constraints, self._type_table),
            *implied,
        )
        return {key: self._alloc_synthetic_sym(mutable=False, owner=fn_id) for key in keys}

    def _with_evidence_bound(
        self,
        node_id: int,
        span: SourceSpan,
        build: Callable[[tuple[IrExpr, ...], tuple[SymbolId, ...]], IrExpr],
        deferred: frozenset[int] = frozenset(),
    ) -> IrExpr:
        """Bind occurrence *node_id*'s evidence to symbols and lower the code reading them.

        *build* receives the evidence bindings, to be placed where the evidence is to be
        evaluated, and their symbols; the occurrence's operands load those symbols while
        *build* runs. Operands in the *deferred* slots are left to *build*'s code to evaluate.
        """
        loc = self._loc(span)
        terms = self._checked.evidence.get(node_id, ())

        def bind(slot: int, term: EvidenceTerm) -> SymbolId | None:
            if slot not in deferred:
                return self._alloc_synthetic_sym(mutable=False)
            if isinstance(term, ExplicitEv):
                self._reject_deferred_exit(self._explicit_entries[term.entry])
            return None

        symbols = tuple(bind(slot, term) for slot, term in enumerate(terms))
        binds = tuple(
            IrBind(location=loc, symbol=sym, value=self._evidence_operand(term, loc))
            for sym, term in zip(symbols, terms, strict=True)
            if sym is not None
        )
        with self._lowered_evidence(
            node_id,
            tuple(None if sym is None else IrLoad(location=loc, symbol=sym) for sym in symbols),
        ):
            return build(binds, tuple(sym for sym in symbols if sym is not None))

    @contextmanager
    def _lowered_evidence(
        self, node_id: int, evidence: tuple[IrExpr | None, ...]
    ) -> Iterator[None]:
        """Lower code reading occurrence *node_id*'s *evidence* as already lowered."""
        self._lowered_evidence_irs[node_id] = evidence
        try:
            yield
        finally:
            del self._lowered_evidence_irs[node_id]

    def _reject_deferred_exit(self, expr: Expr) -> None:
        """Reject moving an exit across the member closure boundary."""
        uses = self._free_bindings(expr, (), expr.node_id)
        exit_node = uses.return_exit or uses.loop_exit
        if exit_node is not None:
            keyword = type(exit_node).__name__.lower()
            raise AglTypeError(
                f"'{keyword}' cannot leave this evidence, which runs inside the trait member it is "
                "passed to; bind the evidence with 'let' first.",
                span=exit_node.span,
            )

    def _closure_over_evidence(
        self,
        node_id: int,
        span: SourceSpan,
        build: Callable[[tuple[IrExpr, ...], tuple[IrCapture, ...]], IrExpr],
        deferred: frozenset[int] = frozenset(),
    ) -> IrExpr:
        """Build a function value whose body reads occurrence *node_id*'s evidence.

        The evidence is evaluated once, when the value is created, into bound symbols
        the closure captures, so unsatisfiable evidence fails at creation and calls reuse
        it. *build* receives the evidence bindings to place before the closure and the
        captures to give it. Every function value of an occurrence with evidence is built
        through here. The evidence in *deferred* slots is evaluated at each call.
        """
        return self._with_evidence_bound(
            node_id,
            span,
            lambda binds, symbols: build(
                binds, tuple(IrCapture(symbol=sym, by_cell=False) for sym in symbols)
            ),
            deferred,
        )

    def case_show(self, typ: Type) -> tuple[IrExpr | None, tuple[int, ...]]:
        """The evidence naming the cases of a test taking *typ*, and the instances it uses.

        ``None`` and no instances where showing *typ* runs none.
        """
        term = host_show_term(typ, self._type_table, self._implied)
        if not renders_custom(term):
            return None, ()
        instances = tuple(sorted(set(instance_decls((term,)))))
        return self._evidence_operand(term, _HOST_CONSTANT_LOCATION), instances

    def _show_operand(self, node_id: int, span: SourceSpan) -> IrExpr | None:
        """Lower the ``Show`` evidence recorded for the rendering at *node_id*, if any."""
        return next(iter(self._evidence_operands(node_id, span)), None)

    def _is_observable(self, operand: Expr | EvidenceTerm) -> bool:
        """Whether evaluating *operand* can raise or have effects, or depends on any.

        Its position among a call's operands then matters. Literals, immutable local loads,
        givens, and instances with unobservable construction and context are unobservable.
        A module ``let`` load may run a pending initializer. A ``var`` or field read depends
        on prior assignments, an explicit entry is as observable as its expression, and a
        composed descriptor can fail.
        """
        if isinstance(operand, EvidenceTerm):
            return any(
                self._evidence_node_is_observable(term) for term in walk_evidence((operand,))
            )
        if isinstance(operand, _LITERALS):
            return False
        if not isinstance(operand, VarRef):
            return True
        ref = self._checked.binding_for(operand.node_id)
        return (
            ref is None
            or ref.kind not in _IMMUTABLE_BINDER_KINDS
            or (ref.kind is BinderKind.let_binding and ref.decl_node_id in self._link.decl_to_sym)
        )

    def _evidence_node_is_observable(self, term: EvidenceTerm) -> bool:
        """Whether the evidence node itself is observable, independently of its operands."""
        if isinstance(
            term,
            (
                GivenEv,
                ImpliedEv,
                TermEv,
                DerivedEv,
                ParseRefEv,
                ParseReadingEv,
                ParseEntryEv,
                ParseDefinitionEv,
                ParseGroupEv,
            ),
        ):
            return False
        if isinstance(term, ExplicitEv):
            return self._is_observable(self._explicit_entries[term.entry])
        if isinstance(term, DecodableEv):
            return bool(term.args)
        if not term.args and not self._instance_is_function(term.decl):
            return False  # Loading a static instance is unobservable.
        instance = self._instance_def(term.decl)
        trait = self._type_table.traits_by_id()[instance.head.decl_id]
        # Building supertrait evidence can fail (e.g. composing Decodable[array[T]]).
        return not instance.is_block or any(
            takes_evidence(base, self._type_table) for base in trait.supertraits
        )

    def _note_explicit_entries(self, entries: tuple[Expr | None, ...]) -> None:
        """Index the explicit ``::{…}`` *entries* of an occurrence about to be lowered."""
        self._explicit_entries.update(
            (entry.node_id, entry) for entry in entries if entry is not None
        )

    @staticmethod
    def _project_supertrait(
        value: IrExpr, path: tuple[SuperStep, ...], location: Location
    ) -> IrExpr:
        """Project the trait value *value* along *path* to the value of a supertrait."""
        for step in path:
            value = IrField(
                location=location,
                value=value,
                nominal=NominalId(step.trait),
                field=f"${step.position}",
            )
        return value

    def _evidence_operand(self, term: EvidenceTerm, location: Location) -> IrExpr:
        """Lower *term* to an operand, visiting its arguments in order before building it."""
        operands: list[IrExpr] = []
        # A saved offset marks a term whose arguments have been lowered.
        pending: list[tuple[EvidenceTerm, int | None]] = [(term, None)]
        while pending:
            current, offset = pending.pop()
            if isinstance(current, GivenEv):
                value = self._project_supertrait(
                    IrLoad(location=location, symbol=self._evidence_env[current.entry]),
                    current.path,
                    location,
                )
            elif isinstance(current, ImpliedEv):
                value = self._load_implied(current, location)
            elif isinstance(current, ExplicitEv):
                value = self.lower_expr(self._explicit_entries[current.entry])
            elif isinstance(current, ParseRefEv):
                value = replace(self._parse_refs[current], location=location)
            elif isinstance(current, ParseGroupEv):
                value = self._lower_parse_group(current, location)
            elif isinstance(current, ParseReadingEv):
                value = self._lower_reading(current, location)
            elif isinstance(current, ParseEntryEv):
                value = self._lower_entry(current, location)
            elif offset is not None:
                args = tuple(operands[offset:])
                del operands[offset:]
                value = self._combine_evidence(current, args, location)
            elif (
                isinstance(current, InstanceEv)
                and (load := self._load_instance_evidence(current, location)) is not None
            ):
                value = load
            else:
                pending.append((current, len(operands)))
                pending.extend((arg, None) for arg in reversed(term_operands(current)))
                continue
            operands.append(value)
        return operands[0]

    def _combine_evidence(
        self, term: EvidenceTerm, args: tuple[IrExpr, ...], location: Location
    ) -> IrExpr:
        """Build *term* from the operands *args* of its :func:`term_operands`."""
        match term:
            case InstanceEv():
                return self._build_instance_evidence(term, args, location)
            case DecodableEv():
                leaves = {
                    TypeVarType(name): arg
                    for name, arg in zip(
                        type_var_leaves(term.type, alias_args=True), args, strict=True
                    )
                }
                return self._descriptors.operand(term.type, leaves, location)
            case TermEv():
                return self._descriptors.term_operand(
                    term.type,
                    dict(zip(type_var_leaves(term.type, alias_args=True), args, strict=True)),
                    location,
                )
            case DerivedEv():
                return _derived_evidence(term, args, self._type_table, self._sym_for_decl, location)
            case _ as unreachable:  # pragma: no cover
                raise AssertionError(unreachable)

    def lower_host_evidence(self, terms: HostEvidenceTerms, span: SourceSpan) -> HostEvidence:
        """Lower what the host uses a parameter declared at *span* with."""
        location = self._loc(span)

        def operand(term: HostTerm | None) -> HostOperand | None:
            if term is None:
                return None
            return HostOperand(self._evidence_operand(term.evidence, location), term.wraps)

        return HostEvidence(
            parse=operand(terms.parse),
            complete=operand(terms.complete),
            payload_parse=operand(terms.payload_parse),
        )

    def _lower_reading(self, reading: ParseReadingEv, location: Location) -> IrExpr:
        """Lower what a ``Parse`` value reads."""
        if not reading.args:
            return IrConstText(location=location, value=runtime_label(reading.type))
        [decodable] = reading.args
        descriptor = (
            self._lower_descriptor(decodable, location)
            if self._lowering_definition
            else self._evidence_operand(decodable, location)
        )
        # A composed type may turn out to have no derived reading.
        if isinstance(descriptor, IrComposeDescriptor) and descriptor.args:
            descriptor = replace(descriptor, labelled=True)
        found = self._parse_readings.get(self._type_pool.exact_key(reading.type))
        if found is None:
            return descriptor
        symbol, scope = found
        return IrParseReading(
            location=location, descriptor=descriptor, definition=symbol, scope=scope
        )

    def _lower_descriptor(self, term: EvidenceTerm, location: Location) -> IrExpr:
        """Lower descriptor evidence that a parse definition holds.

        A closed type's descriptor is derived when first read: each holds all the types it
        reaches, so deriving one per definition ahead of time is quadratic in them.
        """
        if isinstance(term, DecodableEv) and not term.args:
            return self._descriptors.deferred(term.type, location)
        return self._evidence_operand(term, location)

    def _lower_entry(self, entry: ParseEntryEv, location: Location) -> IrExpr:
        """Build the ``Parse`` value of *entry*."""
        value: IrExpr
        if entry.value is None:
            nominal = NominalId(self._type_table.builtin_trait(BuiltinTrait.PARSE).decl_id)
            value = IrDerivedEvidence(location=location, nominal=nominal)
        else:
            value = self._evidence_operand(entry.value, location)
        target = self._lower_reading(entry.reading, location)
        return IrParseValue(
            location=location, value=value, target=target, reads_strings=entry.reads_strings
        )

    def _open_definitions(self, definitions: Mapping[object, ParseDefinitionEv]) -> set[object]:
        """The types whose definitions differ between evaluations: those that read a given or
        are observably built, and those referring to such.
        """
        key_of = self._type_pool.exact_key
        referrers: dict[object, list[object]] = {}
        opened: list[object] = []
        for key, definition in definitions.items():
            operands = term_operands(definition)
            if any(not is_closed(part) or self._is_observable(part) for part in operands):
                opened.append(key)
            refs = [key_of(ref) for ref in definition.refs]
            refs += [
                key_of(term.type)
                for term in walk_evidence(operands)
                if isinstance(term, ParseRefEv)
            ]
            for ref in refs:
                referrers.setdefault(ref, []).append(key)
        found = set(opened)
        while opened:
            for key in referrers.get(opened.pop(), ()):
                if key not in found:
                    found.add(key)
                    opened.append(key)
        return found

    def _lower_parse_group(self, group: ParseGroupEv, location: Location) -> IrExpr:
        """Lower *group*: its closed definitions become the module's parse definitions, the
        others those of a scope opened here.
        """
        cached = self._closed_parse_groups.get(id(group))
        if cached is not None:
            _, cached_refs, cached_readings = cached
            with self._parse_scope(cached_refs, cached_readings, frozenset()):
                return self._evidence_operand(group.root, location)
        key_of = self._type_pool.exact_key
        definitions: dict[object, ParseDefinitionEv] = {
            key_of(definition.type): definition
            for definition in group.definitions
            if definition.node is not None or definition.value is not None
        }
        if isinstance(group.root, ParseRefEv):
            root = definitions[key_of(group.root.type)]
            entry = root.value
            assert isinstance(entry, ParseEntryEv)
            if entry.value is None and root.node is None:
                # Nothing but this value refers to the definition.
                return self._lower_entry(entry, location)
        opened = self._open_definitions(definitions)
        symbols: dict[object, SymbolId] = {}
        for key in definitions:
            symbol = None if key in opened else self._parse_symbols.get(key)
            if symbol is None:
                symbol = self._alloc_synthetic_sym(mutable=False, owner=self._module_id)
                if key not in opened:
                    self._parse_symbols[key] = symbol
            symbols[key] = symbol
        scope_symbol: SymbolId | None = None
        scope: IrExpr | None = None
        captures: tuple[SymbolId, ...] = ()
        if opened:
            scope_symbol = self._alloc_synthetic_sym(mutable=False)
            scope = IrLoad(location=location, symbol=scope_symbol)
            reads = evidence_reads(
                part for key in opened for part in term_operands(definitions[key])
            )
            symbols_read: dict[SymbolId, None] = dict.fromkeys(map(self._evidence_symbol, reads))
            captures = tuple(symbols_read)
        refs: dict[ParseRefEv, IrParseComponent] = {}
        for key, definition in definitions.items():
            if isinstance(entry := definition.value, ParseEntryEv):
                decl = None if entry.value is None else entry.value.decl
                ref = ParseRefEv(definition.type, decl)
                self._parse_terms[ref] = entry
                refs[ref] = IrParseComponent(
                    location=location,
                    definition=symbols[key],
                    scope=scope if key in opened else None,
                )
        readings = {
            key: (symbols[key], scope if key in opened else None)
            for key, definition in definitions.items()
            if definition.node is not None
        }
        open_refs = frozenset(ref for ref in refs if key_of(ref.type) in opened)
        if not opened:
            self._closed_parse_groups[id(group)] = (group, refs, readings)
        with self._parse_scope(refs, readings, open_refs):
            for key, definition in definitions.items():
                closed = key not in opened
                known = self._link.parse_definitions.get(symbols[key])
                if known is not None and (
                    (known.value is not None or definition.value is None)
                    and (known.node is not None or definition.node is None)
                ):
                    continue
                with self._definition_scope(closed=closed):
                    value = descriptor = None
                    if definition.value is not None:
                        value = self._evidence_operand(definition.value, location)
                    if definition.decodable is not None:
                        descriptor = self._lower_descriptor(definition.decodable, location)
                self._link.parse_definitions[symbols[key]] = IrParseDefinition(
                    location=location,
                    node=definition.node,
                    refs=tuple(symbols[key_of(ref)] for ref in definition.refs),
                    value=value,
                    descriptor=descriptor,
                    captures=None if closed else (*captures, cast(SymbolId, scope_symbol)),
                )
            lowered = self._evidence_operand(group.root, location)
        if scope_symbol is None:
            return lowered
        bind = IrBind(
            location=location,
            symbol=scope_symbol,
            value=IrParseScope(location=location, symbol=scope_symbol, captures=captures),
        )
        return IrSequence(location=location, items=(bind, lowered))

    @contextmanager
    def _parse_scope(
        self,
        refs: dict[ParseRefEv, IrParseComponent],
        readings: dict[object, tuple[SymbolId, IrExpr | None]],
        open_refs: frozenset[ParseRefEv],
    ) -> Iterator[None]:
        """Lower the terms of one parse group, whose references load as *refs* say and whose
        types' plans are the definitions *readings* name.
        """
        outer = self._parse_refs, self._parse_readings, self._open_refs
        self._parse_refs, self._parse_readings, self._open_refs = refs, readings, open_refs
        try:
            yield
        finally:
            self._parse_refs, self._parse_readings, self._open_refs = outer

    @contextmanager
    def _definition_scope(self, *, closed: bool) -> Iterator[None]:
        """Lower the expressions of one parse definition."""
        outer = self._lowering_closed_definition, self._lowering_definition
        self._lowering_closed_definition, self._lowering_definition = (
            self._lowering_closed_definition or closed,
            True,
        )
        try:
            yield
        finally:
            self._lowering_closed_definition, self._lowering_definition = outer

    def _evidence_operands(self, node_id: int, span: SourceSpan) -> tuple[IrExpr, ...]:
        """Lower the evidence recorded for the occurrence *node_id*; empty if it takes none."""
        location = self._loc(span)
        terms = self._checked.evidence.get(node_id, ())
        created = self._lowered_evidence_irs.get(node_id, (None,) * len(terms))
        return tuple(
            self._evidence_operand(term, location) if lowered is None else lowered
            for term, lowered in zip(terms, created, strict=True)
        )

    def lower_constant(self, node: Expr, expected: Type) -> IrExpr:
        """Lower the constant *node*, coerced to *expected*, to a self-contained expression.

        It reads no module binding, so it may be evaluated before any initializer has run.
        Each evaluation evaluates every constant of this module that *node* reaches once: all
        references to a constant read one value, which no other evaluation shares.
        """
        return self._self_contained(lambda: self.lower_coerced(node, expected))

    def lower_constant_array(self, node: Expr, element_type: Type) -> IrExpr:
        """Lower the constant array *node* like :meth:`lower_constant`, items as *element_type*.

        The array is located at *node*, even when *node* names a constant. The item type of
        *node* must be assignable to *element_type*.
        """
        return self._self_contained(lambda: self._lower_array_items(node, element_type))

    def _self_contained(self, lower: Callable[[], IrExpr]) -> IrExpr:
        """Return what *lower* lowers, after the bindings of the constants that it reads."""
        bound: dict[int, IrBind] = {}
        self._bound_constants = bound
        value = lower()
        self._bound_constants = None
        if not bound:
            return value
        # A constant is entered once its value is lowered, so after those it reads.
        return IrSequence(location=value.location, items=(*bound.values(), value))

    def _bind_constant(self, declaration: LetDecl | VarDecl, bound: dict[int, IrBind]) -> SymbolId:
        """Return the symbol that the constant *declaration* has in *bound*, binding it if new."""
        binding = bound.get(declaration.node_id)
        if binding is None:
            binding = IrBind(
                location=self._loc(declaration.span),
                symbol=self._alloc_synthetic_sym(mutable=False),
                value=self.lower_coerced(
                    declaration.value, self._binding_type(declaration.node_id)
                ),
            )
            bound[declaration.node_id] = binding
        return binding.symbol

    @contextmanager
    def _function_body(self, fn_id: FunctionId) -> Iterator[None]:
        """Attribute every binding lowered inside a function body to *fn_id*."""
        previous = self._current_function
        self._current_function = fn_id
        try:
            yield
        finally:
            self._current_function = previous

    @contextmanager
    def _function_scope(self) -> Iterator[None]:
        """Scope the function-owned declaration symbols allocated inside to one lowered function.

        Parameters and local bindings belong to the lowering of their function: one declaration
        may be lowered as several functions (a trait member's dispatcher and default body, a
        function lowered again on retry), each with its own symbols. Lookups see the enclosing
        functions' scopes, so a nested function reads its enclosing function's declarations.
        ``decl_to_sym`` holds only module-owned symbols.
        """
        self._local_scopes.append({})
        try:
            yield
        finally:
            self._local_scopes.pop()

    # ------------------------------------------------------------------
    # SymbolId allocation
    # ------------------------------------------------------------------

    def _alloc_sym(
        self,
        decl_node_id: int,
        *,
        name: str,
        mutable: bool,
        public: bool = True,
        owner: "ModuleId | FunctionId | None" = None,
        synthetic: bool = False,
    ) -> SymbolId:
        """Allocate a fresh ``SymbolId`` for a declaration and register it.

        A function-owned symbol is registered in the innermost function scope
        (:meth:`_function_scope`), any other in ``decl_to_sym``.

        When ``public`` is ``False`` the ``SymbolDescriptor.public_name`` is set
        to ``None`` so the symbol is not exposed in ``_collect_results``; this is
        used for catch-clause binders that live in the flat module frame but are
        not top-level exported bindings. ``synthetic`` marks a host-generated AST
        declaration while retaining its ``decl_node_id`` symbol mapping.

        An omitted ``owner`` defaults to the function whose body is being
        lowered, or to the module when lowering module-level items.
        """
        sym = SymbolId(self._allocation.next_sym)
        self._allocation.next_sym += 1
        resolved_owner = self._default_owner(owner)
        if isinstance(resolved_owner, FunctionId):
            self._local_scopes[-1][decl_node_id] = sym
        else:
            self._link.decl_to_sym[decl_node_id] = sym
        self._link.symbols[sym] = SymbolDescriptor(
            symbol_id=sym,
            mutable=mutable,
            public_name=name if public else None,
            owner=resolved_owner,
            synthetic=synthetic,
        )
        return sym

    def _default_owner(self, owner: "ModuleId | FunctionId | None") -> "ModuleId | FunctionId":
        """Resolve an omitted symbol owner from the lowering context."""
        if owner is not None:
            return owner
        if self._current_function is not None:
            return self._current_function
        return self._module_id

    def _symbol_for_or_alloc_decl(
        self,
        decl_node_id: int,
        *,
        name: str,
        mutable: bool,
        public: bool,
    ) -> SymbolId:
        """Return a pre-allocated declaration symbol or allocate a nested one."""
        sym = self._lookup_decl(decl_node_id)
        if sym is not None:
            return sym
        return self._alloc_sym(
            decl_node_id,
            name=name,
            mutable=mutable,
            public=public,
        )

    def _alloc_synthetic_sym(
        self,
        *,
        mutable: bool,
        owner: "ModuleId | FunctionId | None" = None,
    ) -> SymbolId:
        """Allocate a fresh ``SymbolId`` for a lowering-internal synthetic binding.

        Unlike ``_alloc_sym``, this does NOT register an entry in ``decl_to_sym``
        (there is no AST declaration node).  ``public_name`` is ``None`` so the
        symbol is never exposed in ``_collect_results``.  Used for loop desugaring
        counters (``__count``, ``__n``) that must not be user-visible.
        """
        sym = SymbolId(self._allocation.next_sym)
        self._allocation.next_sym += 1
        self._link.symbols[sym] = SymbolDescriptor(
            symbol_id=sym,
            mutable=mutable,
            public_name=None,
            owner=self._default_owner(owner),
            synthetic=True,
        )
        return sym

    def _lookup_decl(self, decl_node_id: int) -> SymbolId | None:
        """The symbol of a declaration: one of an enclosing function, else a module-owned one."""
        for scope in reversed(self._local_scopes):
            sym = scope.get(decl_node_id)
            if sym is not None:
                return sym
        return self._link.decl_to_sym.get(decl_node_id)

    def _sym_for_decl(self, decl_node_id: int) -> SymbolId:
        sym = self._lookup_decl(decl_node_id)
        assert sym is not None, f"compiler bug: no symbol for declaration {decl_node_id!r}"
        return sym

    def _alloc_param_syms(self, params: "tuple[Param, ...]", fn_id: FunctionId) -> list[SymbolId]:
        """Allocate *fn_id*'s parameter symbols."""
        return [
            self._alloc_sym(
                param.node_id,
                name=param.name,
                mutable=False,
                public=False,
                owner=fn_id,
            )
            for param in params
        ]

    def _alloc_fn(self) -> FunctionId:
        fn_id = FunctionId(self._allocation.next_fn)
        self._allocation.next_fn += 1
        return fn_id

    def _output_operands(
        self,
        node_id: int,
        format_operand: IrExpr | None,
        strict_json: IrExpr | None,
        span: SourceSpan,
    ) -> tuple[IrExpr, IrExpr, IrExpr | None]:
        """Lower an ask/exec occurrence's ``descriptor``, ``format`` and ``strict_json`` operands.

        The descriptor is the target's, from the ``Decodable`` evidence recorded at *node_id*:
        a concrete target's table descriptor, or the one forwarded by the enclosing function.
        The other operands are the ``format`` and ``strict-json`` source expressions as written
        (literal or computed): an omitted ``format`` is ``""`` (the
        target's own codec) and an omitted ``strict-json`` is absent (the evaluator default).
        """
        return (
            self._evidence_operands(node_id, span)[0],
            format_operand or IrConstText(location=self._loc(span), value=""),
            strict_json,
        )

    def _prealloc_funcdef(self, funcdef: "FuncDef", *, trait_member: bool = False) -> None:
        """Pre-allocate SymbolId and FunctionId for a static ``FuncDef``.

        A trait member with a default body gets a second function id for that body.

        A scoped function's symbol has no public name, since its unqualified name is not
        its spelling (scoped ``let``/``var`` use ``scoped_public_name``); nor has a trait
        member's, which stands for the member's dispatcher.
        """
        self._prealloc_function_symbols(
            funcdef.node_id,
            funcdef.name,
            public=not funcdef.scope_path and not funcdef.is_synthetic and not trait_member,
            synthetic=funcdef.is_synthetic,
        )
        if trait_member and funcdef.body is not None:
            self._link.default_body_ids[funcdef.node_id] = self._alloc_fn()

    def _prealloc_function_symbols(
        self, declaration_id: int, name: str, *, public: bool, synthetic: bool = False
    ) -> None:
        """Allocate the function id and the symbol of the closure value of a function-like one."""
        fn_id = self._alloc_fn()
        sym = self._alloc_sym(
            declaration_id,
            name=name,
            mutable=False,
            public=public,
            owner=self._module_id,
            synthetic=synthetic,
        )
        self._link.fn_node_to_sym[declaration_id] = sym
        self._link.fn_node_to_id[declaration_id] = fn_id

    # Binder kinds whose values live in evaluation frames and can therefore be
    # captured by a closure.  function_binding is resolved through the function
    # table (via the base frame, which always contains all module-level bindings);
    # Constructor bindings are not frame values in the IR.
    # (host prep / constructors are handled elsewhere) so they are not captures here.
    _CAPTURABLE_KINDS = frozenset(
        {
            BinderKind.let_binding,
            BinderKind.var_binding,
            BinderKind.param_binding,
            BinderKind.catch_binder,
            BinderKind.pattern_binding,
            BinderKind.loop_var_binding,
        }
    )

    def _pattern_binding_ids(self, pattern: Pattern, out: set[int]) -> None:
        """Collect declaration ids for checker-selected source pattern binders.

        The pattern side table is total over selected binders, so every returned
        id comes directly from its uniform binder identity.
        """
        classifications = self._checked.pattern_classifications
        for candidate in pattern_binder_candidates(pattern):
            if candidate.is_as_pattern or classifications.get(candidate.node_id) is None:
                out.add(self._checked.pattern_binding_refs[candidate.node_id].decl_node_id)

    def _record_capture(self, node_id: int, local_ids: set[int], captured: _FreeUses) -> None:
        ref = self._checked.binding_for(node_id)
        if ref is not None and ref.kind is BinderKind.evidence_binding:
            captured.evidence.add(self._named_entries[ref.decl_node_id])
        elif (
            ref is not None
            and ref.decl_node_id not in local_ids
            and ref.kind in self._CAPTURABLE_KINDS
        ):
            captured.bindings[ref.decl_node_id] = ref

    def _scan_evidence_entries(
        self, entries: tuple[Expr | None, ...], local_ids: set[int], captured: _FreeUses
    ) -> None:
        """Scan the explicit ``::{…}`` *entries* of an occurrence for captures."""
        for entry in entries:
            if entry is not None:
                self._scan_captures(entry, local_ids, captured)

    def _scan_nested_lambda(self, node: Lambda, local_ids: set[int], captured: _FreeUses) -> None:
        """Propagate the free variables of a nested lambda to the enclosing function."""
        inner = self._free_bindings(node.body, node.params, node.node_id)
        for decl_id, ref in inner.bindings.items():
            if decl_id not in local_ids:
                captured.bindings[decl_id] = ref
        captured.evidence.update(inner.evidence)

    def _scan_captures(self, node: Item, local_ids: set[int], captured: _FreeUses) -> None:
        """Single boundary-aware pass collecting a function body's free-var captures.

        Registers every in-body binder (let/var/pattern/catch) into ``local_ids``
        BEFORE descending the scope it governs, and records in ``captured`` every
        reference that resolves to a CAPTURABLE binding declared OUTSIDE the body.
        A nested Lambda is a boundary whose own free variables (those not bound inside it)
        are captures here too, since its closure is built in this function's frame.
        A shared monotonically-growing ``local_ids`` set is safe: a reference can
        only resolve to a binder already in scope (declared earlier), so out-of-scope
        leakage into sibling branches can never produce a false local/false capture.
        Also records evidence reads and control exits targeting outside the scanned expression.
        """
        captured.evidence.update(evidence_reads(self._checked.evidence.get(node.node_id, ())))
        match node:
            case VarRef():
                self._record_capture(node.node_id, local_ids, captured)
            case Lambda():
                self._scan_nested_lambda(node, local_ids, captured)
            case LetDecl():
                local_ids.add(node.node_id)
                self._scan_captures(node.value, local_ids, captured)
            case VarDecl():
                local_ids.add(node.node_id)
                self._scan_captures(node.value, local_ids, captured)
            case AssignStmt():
                if isinstance(node.target, NameTarget):
                    # The assigned binding must be captured even when it is
                    # never otherwise read (e.g. `x := 5`).
                    self._record_capture(node.node_id, local_ids, captured)
                else:
                    # A non-name target has no binding of its own. Its receiver
                    # expression supplies its captures; indexed targets also
                    # have an ordinary index expression.
                    self._scan_captures(node.target.obj, local_ids, captured)
                    if isinstance(node.target, IndexTarget):
                        self._scan_captures(node.target.index, local_ids, captured)
                self._scan_captures(node.value, local_ids, captured)
            case Block():
                for item in node.items:
                    self._scan_captures(item, local_ids, captured)
            case If():
                for br in node.branches:
                    if not isinstance(br.cond, ElseSentinel):
                        self._scan_captures(br.cond, local_ids, captured)
                    self._scan_captures(br.body, local_ids, captured)
            case Case():
                self._scan_captures(node.subject, local_ids, captured)
                for cbr in node.branches:
                    self._pattern_binding_ids(cbr.pattern, local_ids)
                    self._scan_captures(cbr.body, local_ids, captured)
            case Try():
                self._scan_captures(node.body, local_ids, captured)
                for clause in node.handlers:
                    if clause.binding is not None:
                        local_ids.add(clause.node_id)
                    self._scan_captures(clause.body, local_ids, captured)
                if node.finalizer is not None:
                    self._scan_captures(node.finalizer, local_ids, captured)
            case Loop():
                if node.for_iter is not None:
                    self._scan_captures(node.for_iter, local_ids, captured)
                if node.for_range_to is not None:
                    self._scan_captures(node.for_range_to, local_ids, captured)
                if node.for_range_step is not None:
                    self._scan_captures(node.for_range_step, local_ids, captured)
                if node.bound is not None:
                    self._scan_captures(node.bound, local_ids, captured)
                if node.for_var is not None:
                    local_ids.add(node.node_id)
                # Only the guards and body are inside the loop's exit boundary.
                outer_exit = captured.loop_exit
                if node.while_cond is not None:
                    self._scan_captures(node.while_cond, local_ids, captured)
                self._scan_captures(node.body, local_ids, captured)
                if node.until_cond is not None:
                    self._scan_captures(node.until_cond, local_ids, captured)
                captured.loop_exit = outer_exit
            case BinaryOp():
                self._scan_captures(node.left, local_ids, captured)
                self._scan_captures(node.right, local_ids, captured)
            case UnaryNot() | UnaryNeg():
                self._scan_captures(node.operand, local_ids, captured)
            case Cast() | IsTest():
                self._scan_captures(node.expr, local_ids, captured)
            case TypeApply():
                self._scan_captures(node.expr, local_ids, captured)
            case EvidenceApply():
                self._scan_captures(node.expr, local_ids, captured)
                self._scan_evidence_entries(node.entries, local_ids, captured)
            case Call():
                self._scan_captures(node.callee, local_ids, captured)
                self._scan_evidence_entries(node.evidence, local_ids, captured)
                for arg in (*node.args, *(na.value for na in node.named_args)):
                    if not isinstance(arg, Placeholder):
                        self._scan_captures(arg, local_ids, captured)
            case FieldAccess():
                self._scan_captures(node.obj, local_ids, captured)
            case RecordUpdate():
                self._scan_captures(node.target, local_ids, captured)
                for update in node.updates:
                    self._scan_captures(update.value, local_ids, captured)
            case IndexAccess():
                self._scan_captures(node.obj, local_ids, captured)
                self._scan_captures(node.index, local_ids, captured)
            case ArrayLit():
                for elem in node.elements:
                    self._scan_captures(elem, local_ids, captured)
            case DictLit():
                for entry in node.entries:
                    self._scan_captures(entry.key, local_ids, captured)
                    self._scan_captures(entry.value, local_ids, captured)
            case Template():
                for seg in node.segments:
                    if isinstance(seg, InterpSegment):
                        captured.evidence.update(
                            evidence_reads(self._checked.evidence.get(seg.node_id, ()))
                        )
                        self._scan_captures(seg.expr, local_ids, captured)
            case Raise():
                if node.exc is not None:
                    self._scan_captures(node.exc, local_ids, captured)
            case Return():
                captured.return_exit = node
                if node.value is not None:
                    self._scan_captures(node.value, local_ids, captured)
            case Break() | Continue():
                captured.loop_exit = node
            case (
                OperatorRef()
                # Declarations bind no values, so they capture nothing.
                | FuncDef()
                | RecordDef()
                | EnumDef()
                | ExceptionDef()
                | TypeAlias()
                | TraitDef()
                | InstanceDef()
                | InstanceValueDef()
                | ScopeRegion()
                | BuiltinVarDecl()
                | ImportDecl()
                | ExportDecl()
                | UseDecl()
                | InfixDecl()
            ):
                pass  # leaf — no captures
            case UnitLit() | IntLit() | DecimalLit() | BoolLit() | NullLit() | StringLit():
                pass
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _free_bindings(
        self, body: Expr, params: "tuple[Param, ...]", self_node_id: int
    ) -> _FreeUses:
        """The capturable bindings and evidence entries a function (FuncDef or Lambda) uses.

        Scans *body* and each parameter default for references to bindings declared
        outside the function. Its parameters and *self_node_id* (so that it does not
        capture itself) are local.
        """
        cached = self._free_bindings_by_node.get(self_node_id)
        if cached is not None:
            return cached
        local_ids = {param.node_id for param in params}
        local_ids.add(self_node_id)
        captured = _FreeUses()
        self._scan_captures(body, local_ids, captured)
        for param in params:
            if param.default is not None:
                self._scan_captures(param.default, local_ids, captured)
        self._free_bindings_by_node[self_node_id] = captured
        return captured

    def _compute_captures_for(
        self, body: Expr, params: "tuple[Param, ...]", self_node_id: int
    ) -> "tuple[IrCapture, ...]":
        """Compute the captures for a function body (FuncDef or Lambda)."""
        captures: list[IrCapture] = []
        uses = self._free_bindings(body, params, self_node_id)
        for decl_id, ref in uses.bindings.items():
            sym = self._sym_for_decl(decl_id)
            # A static module binding lives in frames[0] for the whole run and is
            # resolved dynamically there. Capturing it would snapshot module lets
            # and require module vars to exist before a top-level function closure
            # can be hoisted. Every other binding — including one declared at the
            # top of a function body, which is owned by that function — lives in a
            # frame the closure may outlive, so it is captured.
            symbol_desc = self._link.symbols[sym]
            if isinstance(symbol_desc.owner, ModuleId) and symbol_desc.public_name is not None:
                continue
            captures.append(IrCapture(symbol=sym, by_cell=ref.mutable))
        # Evidence parameters are bindings of the enclosing function like its other
        # parameters: a nested function captures exactly those its occurrences read.
        used = uses.evidence
        if self._slot_evidence is not None and used & self._slot_evidence[1]:
            used = used | {0}  # The trait value holds them.
        captures.extend(
            IrCapture(symbol=sym, by_cell=False)
            for entry, sym in self._evidence_env.items()
            if entry in used
        )
        return tuple(captures)

    def _lower_declared_params(
        self, funcdef: "FuncDef", fn_id: FunctionId
    ) -> "tuple[tuple[IrFunctionParam, ...], FunctionSignature, tuple[str, ...], str]":
        """Allocate parameter symbols and lower them for a top-level FuncDef.

        Shared by ordinary and extern FuncDef lowering: allocates one SymbolId per
        parameter (owned by *fn_id*), lowers each parameter's default expression
        (coerced to the parameter's checked type), and fetches the checker's
        FunctionSignature for *funcdef*.

        Returns ``(ir_params, sig, param_labels, result_label)``, where ``param_labels`` /
        ``result_label`` are the descriptor's display-label fields derived from *sig*.
        """
        param_syms = self._alloc_param_syms(funcdef.params, fn_id)

        ir_params: list[IrFunctionParam] = []
        for param, psym in zip(funcdef.params, param_syms):
            if param.default is not None:
                param_type_for_default = self._binding_type(param.node_id)
                default_ir: IrExpr | None = self.lower_coerced(
                    param.default, param_type_for_default
                )
            else:
                default_ir = None
            ir_params.append(IrFunctionParam(symbol=psym, default=default_ir))

        sig = self._function_signature(funcdef.node_id)
        param_labels, result_label = _signature_labels(sig)
        return tuple(ir_params), sig, param_labels, result_label

    def _implied_constraints(self, declaration_id: int) -> tuple[ImpliedEv, ...]:
        """The hidden evidence entries of the declaration *declaration_id*."""
        return self._implied.get(declaration_id, ())

    def _lower_funcdef(self, funcdef: "FuncDef") -> IrExpr:
        """Lower a FuncDef to IrBind(sym, IrMakeClosure(fn_id, captures)).

        All root FuncDefs are pre-allocated before any body is lowered (phase 1),
        so the symbol + function-id are always present; nested ``def`` is rejected by
        the scope checker.
        """
        fn_id = self._link.fn_node_to_id[funcdef.node_id]
        fn_sym = self._link.fn_node_to_sym[funcdef.node_id]

        body = cast(Expr, funcdef.body)
        constraints = self._function_signature(funcdef.node_id).constraints
        self._note_named_entries(funcdef.constraints, constraints)
        captures = self._compute_captures_for(body, funcdef.params, funcdef.node_id)
        evidence_env = self._allocate_evidence_params(
            constraints, fn_id, self._implied_constraints(funcdef.node_id)
        )
        with self._function_scope():
            with (
                self._evidence_scope(evidence_env),
                self._function_body(fn_id),
            ):
                declared_params, sig, param_labels, result_label = self._lower_declared_params(
                    funcdef, fn_id
                )
            with (
                self._evidence_scope(evidence_env),
                self._return_context(sig.result),
                self._function_body(fn_id),
            ):
                body_ir: IrExpr
                if funcdef.is_synthetic:
                    block = cast(Block, body)
                    body_ir = self._lower_block(block.items, block.span, synthetic_main=True)
                else:
                    body_ir = self.lower_coerced(body, sig.result)

        self._register_evidence_function(
            funcdef.node_id,
            fn_id,
            evidence_env,
            declared_params,
            body_ir,
            param_labels=param_labels,
            result_label=result_label,
            is_synthetic_main=funcdef.is_synthetic,
        )

        loc = self._loc(funcdef.span)
        closure_ir = IrMakeClosure(location=loc, function_id=fn_id, captures=captures)
        return IrBind(location=loc, symbol=fn_sym, value=closure_ir)

    def _note_named_entries(
        self, written: tuple[Constraint, ...], constraints: tuple[ConstraintSpec, ...]
    ) -> None:
        """Index the constraint-block entry each named constraint of *written* binds.

        *constraints* are the entries of the declaration's whole constraint block.
        """
        entries = {spec.name: index for index, spec in enumerate(constraints)}
        self._named_entries.update(
            (constraint.node_id, entries[constraint.name])
            for constraint in written
            if constraint.name is not None
        )

    def _register_evidence_function(
        self,
        declaration_id: int,
        fn_id: FunctionId,
        evidence_env: dict[_EvidenceKey, SymbolId],
        declared_params: tuple[IrFunctionParam, ...],
        body: IrExpr,
        *,
        param_labels: tuple[str, ...],
        result_label: str,
        is_synthetic_main: bool = False,
        is_dispatcher: bool = False,
    ) -> None:
        """Publish *fn_id*'s descriptor for declaration *declaration_id*, evidence first."""
        self._link.functions[fn_id] = FunctionDescriptor(
            function_id=fn_id,
            function_symbol=self._link.fn_node_to_sym[declaration_id],
            module_id=self._module_id,
            params=(*_evidence_params(evidence_env), *declared_params),
            impl=IrFunctionBody(body=body, evidence_count=len(evidence_env)),
            param_labels=param_labels,
            result_label=result_label,
            is_synthetic_main=is_synthetic_main,
            is_dispatcher=is_dispatcher,
        )

    def _lower_trait_dispatchers(self, trait: TraitDef) -> list[IrBind]:
        """Lower each member of *trait* to its dispatcher function, bound like a ``def``.

        The dispatcher takes the trait value as its first evidence operand (then the
        member's own evidence), carries the member's parameters and defaults, and calls the
        member implementation its value stores, passing it the own evidence ahead of the
        arguments. A member's default body is lowered to a function of its own beforehand.
        """
        declared = self._type_table.trait_declared_at(trait.node_id)
        assert declared is not None
        nominal = NominalId(declared.decl_node_id)
        binds: list[IrBind] = []
        for member in trait.members:
            constraints = self._function_signature(member.node_id).constraints
            self._note_named_entries(member.constraints, constraints)
            if member.body is not None:
                self._lower_default_body(member, nominal)
            fn_id = self._link.fn_node_to_id[member.node_id]
            evidence_env = self._allocate_evidence_params(
                constraints, fn_id, self._implied_constraints(member.node_id)
            )
            with (
                self._function_scope(),
                self._evidence_scope(evidence_env),
                self._trait_slot_scope(nominal),
                self._function_body(fn_id),
            ):
                declared_params, _sig, param_labels, result_label = self._lower_declared_params(
                    member, fn_id
                )
            loc = self._loc(member.span)
            body = self._lower_slot_call(
                loc,
                IrLoad(location=loc, symbol=evidence_env[0]),
                nominal,
                member.name,
                tuple(
                    IrLoad(location=loc, symbol=symbol)
                    for symbol in (
                        *(sym for entry, sym in evidence_env.items() if entry != 0),
                        *(param.symbol for param in declared_params),
                    )
                ),
            )
            self._register_evidence_function(
                member.node_id,
                fn_id,
                evidence_env,
                declared_params,
                body,
                param_labels=param_labels,
                result_label=result_label,
                is_dispatcher=True,
            )
            binds.append(
                IrBind(
                    location=loc,
                    symbol=self._link.fn_node_to_sym[member.node_id],
                    value=IrMakeClosure(location=loc, function_id=fn_id, captures=()),
                )
            )
        return binds

    def _lower_default_body(self, member: "FuncDef", trait: NominalId) -> None:
        """Lower *member*'s default body to a function led by the trait value and own evidence.

        It is lowered once, here, in the trait's module; a construction that omits the
        member calls it by its id, whichever module that is in.
        """
        body = cast(Expr, member.body)
        fn_id = self._link.default_body_ids[member.node_id]
        sig = self._function_signature(member.node_id)
        evidence_env = self._allocate_evidence_params(
            sig.constraints, fn_id, self._implied_constraints(member.node_id)
        )
        with (
            self._function_scope(),
            self._evidence_scope(evidence_env),
            self._trait_slot_scope(trait),
            self._return_context(sig.result),
            self._function_body(fn_id),
        ):
            params = tuple(
                IrFunctionParam(symbol=symbol, default=None)
                for symbol in self._alloc_param_syms(member.params, fn_id)
            )
            body_ir = self.lower_coerced(body, sig.result)
        param_labels, result_label = _signature_labels(sig)
        self._register_evidence_function(
            member.node_id,
            fn_id,
            evidence_env,
            params,
            body_ir,
            param_labels=param_labels,
            result_label=result_label,
        )

    def _instance_def(self, decl_node_id: int) -> InstanceSignature:
        """Return the instance declared at *decl_node_id*."""
        instance = self._type_table.instance_declared_at(decl_node_id)
        assert instance is not None
        return instance

    def _instance_is_function(self, decl_node_id: int) -> bool:
        """Whether to call an instance instead of loading a prebuilt value."""
        return bool(self._instance_def(decl_node_id).context) or bool(
            self._implied_constraints(decl_node_id)
        )

    def _prealloc_instance(self, item: InstanceDeclaration) -> None:
        """Pre-allocate the symbol (and function) an instance is bound to.

        A contextual instance, or one taking hidden evidence, is bound like a ``def``, even if
        all evidence is erased. Any other instance is a static value. Only a named instance has a
        public name.
        """
        name = "" if item.name is None else scoped_public_name(item.scope_path, item.name)
        if self._instance_is_function(item.node_id):
            self._prealloc_function_symbols(item.node_id, name, public=item.is_named)
        else:
            self._alloc_sym(
                item.node_id,
                name=name,
                mutable=False,
                public=item.is_named,
                owner=self._module_id,
            )

    def _lower_instance(self, item: InstanceDeclaration) -> IrExpr:
        """Lower an instance to the binding of its trait value, or of its function of evidence.

        The value is the trait's construction (:meth:`_lower_instance_value`), reading the
        context's evidence as the givens. A static instance is initialised in place.
        """
        instance = self._instance_def(item.node_id)
        loc = self._loc(item.span)
        sym = self._sym_for_decl(item.node_id)
        if not self._instance_is_function(item.node_id):
            with self._evidence_scope({}):
                return IrBind(location=loc, symbol=sym, value=self._lower_instance_value(item))
        fn_id = self._link.fn_node_to_id[item.node_id]
        evidence_env = self._allocate_evidence_params(
            instance.context, fn_id, self._implied_constraints(item.node_id)
        )
        self._note_named_entries(item.constraints, instance.context)
        with (
            self._function_scope(),
            self._evidence_scope(evidence_env),
            self._function_body(fn_id),
        ):
            body = self._lower_instance_value(item)
        self._register_evidence_function(
            item.node_id,
            fn_id,
            evidence_env,
            (),
            body,
            param_labels=(),
            result_label=runtime_label(instance.head),
        )
        return IrBind(
            location=loc,
            symbol=sym,
            value=IrMakeClosure(location=loc, function_id=fn_id, captures=()),
        )

    def _lower_instance_value(self, item: InstanceDeclaration) -> IrExpr:
        """Lower the trait value of instance *item*, under its context's evidence.

        An ``instance def`` is its expression. A block instance constructs the value from its
        member defs, each lowered as the argument of that member (:meth:`_lower_instance_member`),
        with the supertrait evidence recorded at the instance.
        """
        instance = self._instance_def(item.node_id)
        if isinstance(item, InstanceValueDef):
            return self.lower_coerced(item.value, instance.head)
        slots = {
            member.name: self._lower_instance_member(member, item.node_id)
            for member in item.members
        }
        return self._lower_constructor_from_slots(
            instance.head, slots, item.span, evidence_node=item.node_id
        )

    def _lower_instance_member(self, member: "FuncDef", instance_id: int) -> IrExpr:
        """Lower a member def of a block instance to a closure over the instance's evidence.

        As for a lambda given for a polymorphic trait member, the closure takes the member's
        own evidence ahead of its parameters (:meth:`_own_evidence`).
        """
        constraints = self._function_signature(member.node_id).constraints
        self._note_named_entries(member.constraints, constraints)
        base = self._checked.member_evidence_bases[member.node_id]
        signature = self._function_signature(member.node_id)
        instance_params = self._instance_def(instance_id).type_params
        return self._lower_lambda(
            member.params,
            cast(Expr, member.body),
            member.span,
            member.node_id,
            own=self._own_evidence(
                constraints[base:], base, signature.type_params[len(instance_params) :]
            ),
        )

    def _own_evidence(
        self,
        constraints: Sequence[ConstraintSpec],
        base: int,
        type_params: Sequence[str],
    ) -> _OwnEvidence | None:
        """The own evidence of a member with *type_params* of its own.

        Its *constraints* take the entries from *base* on; its hidden entries follow.
        """
        entries: tuple[_EvidenceKey, ...] = (
            *evidence_entries(constraints, self._type_table, base=base),
            *member_implied(type_params, constraints, self._type_table),
        )
        return _OwnEvidence(entries) if entries else None

    def _lower_extern_funcdef(self, funcdef: "FuncDef") -> IrExpr:
        """Lower an ``extern def`` to a descriptor + closure binding.

        An extern has no body and no captures (there is nothing to capture: the
        boundary crossing reads only its own arguments).  Its top-level binding
        is initialized exactly like an ordinary function's — a closure value
        referencing its ``function_id`` — so forward references and exports are
        unchanged. A value occurrence of an extern with evidence is instead
        eta-expanded around its occurrence's evidence (``_lower_occurrence_value``).
        """
        fn_id = self._link.fn_node_to_id[funcdef.node_id]
        fn_sym = self._link.fn_node_to_sym[funcdef.node_id]

        constraints = self._function_signature(funcdef.node_id).constraints
        self._note_named_entries(funcdef.constraints, constraints)
        implied = self._implied_constraints(funcdef.node_id)
        evidence_env = self._allocate_evidence_params(constraints, fn_id, implied)
        with (
            self._function_scope(),
            self._evidence_scope(evidence_env),
            self._function_body(fn_id),
        ):
            ir_params, signature, param_labels, result_label = self._lower_declared_params(
                funcdef, fn_id
            )

        evidence = evidence_entries(constraints, self._type_table)
        loc = self._loc(funcdef.span)
        traits = ((entry, constraints[entry].trait) for entry in evidence)
        callables = tuple(
            self._member_callable(operand, kind, trait, evidence_env[entry], funcdef.span)
            for operand, (entry, trait) in enumerate(traits)
            if (kind := self._type_table.builtin_trait_kind(trait)) is not None and kind.has_members
        )
        result, leaf_names = self._descriptors.term(signature.result)
        result_display = self._descriptors.display(signature.result, result, leaf_names)
        desc = FunctionDescriptor(
            function_id=fn_id,
            function_symbol=fn_sym,
            module_id=self._module_id,
            params=(*_evidence_params(evidence_env), *ir_params),
            impl=ExternFunctionBody(
                name=funcdef.name,
                companion_name=self._checked.resolved.attributes.extern_names[funcdef.node_id],
                generation=self._checked.resolved.program.node_id,
                evidence_count=len(evidence_env),
                hidden_count=len(implied),
                result=result,
                result_display=result_display,
                result_leaves=tuple(
                    _decodable_operand(signature.constraints, evidence, name, self._type_table)
                    for name in leaf_names
                ),
                callables=callables,
            ),
            param_labels=param_labels,
            result_label=result_label,
        )
        self._link.functions[fn_id] = desc

        closure_ir = IrMakeClosure(location=loc, function_id=fn_id, captures=())
        return IrBind(location=loc, symbol=fn_sym, value=closure_ir)

    def _member_callable(
        self,
        operand: int,
        kind: BuiltinTrait,
        trait: TraitType,
        evidence: SymbolId,
        span: SourceSpan,
    ) -> EvidenceCallable:
        """Build the function an extern receives for its entry *trait* of *kind* at *operand*.

        It calls the trait's one member, with the member's required arguments.
        """
        loc = self._loc(span)
        [(member, contract)] = BUILTIN_TRAIT_MEMBERS[kind].items()
        subst = dict(zip(contract.type_params, trait.type_args, strict=True))
        function = FunctionType(
            params=tuple(
                substitute(param.type, subst) for param in contract.params if not param.has_default
            ),
            result=substitute(contract.result, subst),
        )
        closure = self._make_partial_closure(
            function,
            span,
            (IrCapture(symbol=evidence, by_cell=False),),
            lambda params: self._lower_slot_call(
                loc,
                IrLoad(location=loc, symbol=evidence),
                NominalId(trait.decl_id),
                member,
                tuple(IrLoad(location=loc, symbol=param) for param in params),
            ),
            is_dispatcher=True,
        )
        return EvidenceCallable(operand=operand, closure=closure)

    def _lower_lambda(
        self,
        params: "tuple[Param, ...]",
        body_expr: Expr,
        span: "SourceSpan",
        node_id: int,
        *,
        own: _OwnEvidence | None = None,
    ) -> IrMakeClosure:
        """Lower a Lambda expression to IrMakeClosure with a fresh FunctionDescriptor.

        Unlike a FuncDef, a lambda is an expression: the IrMakeClosure itself is the
        value; it is NOT wrapped in IrBind.  A fresh private function_symbol is
        allocated to satisfy the FunctionDescriptor + validator.

        Captures are computed relative to the lambda's own params (which become local
        to the lambda's frame) and body.  IrMakeClosure is evaluated in the ENCLOSING
        frame, so a lambda nested in a def or another lambda reads captured bindings from
        that frame; the enclosing function captures what the nested lambda needs from
        outside it (see ``_scan_nested_lambda``). *own* is the evidence the lambda takes ahead of
        its parameters, as a polymorphic trait member's argument does.
        """
        fn_id = self._alloc_fn()

        with self._function_scope():
            # A private symbol for the lambda's function_symbol entry. It is never loaded by
            # name; it exists only to satisfy the FunctionDescriptor.function_symbol field and
            # the validator.
            fn_sym = self._alloc_sym(
                node_id,  # the lambda node_id is the key
                name=f"<lambda@{node_id}>",
                mutable=False,
                public=False,
                owner=fn_id,
            )
            param_syms = self._alloc_param_syms(params, fn_id)

            captures = self._compute_captures_for(body_expr, params, node_id)

            fn_type = cast(FunctionType, self._node_type(node_id))

            evidence = tuple(
                self._alloc_synthetic_sym(mutable=False, owner=fn_id)
                for _entry in (() if own is None else own.entries)
            )
            ir_params = [
                IrFunctionParam(symbol=psym, default=None) for psym in (*evidence, *param_syms)
            ]

            # Result coercion is baked into the lowered body; the evaluator applies none.
            with (
                self._own_evidence_scope(own, evidence),
                self._return_context(fn_type.result),
                self._function_body(fn_id),
            ):
                body_ir = self.lower_coerced(body_expr, fn_type.result)

        desc = FunctionDescriptor(
            function_id=fn_id,
            function_symbol=fn_sym,
            module_id=self._module_id,
            params=tuple(ir_params),
            impl=IrFunctionBody(body=body_ir, evidence_count=len(evidence)),
            param_labels=tuple(runtime_label(param_type) for param_type in fn_type.params),
            result_label=runtime_label(fn_type.result),
        )
        self._link.functions[fn_id] = desc

        loc = self._loc(span)
        return IrMakeClosure(location=loc, function_id=fn_id, captures=captures)

    # ------------------------------------------------------------------
    # Location helpers
    # ------------------------------------------------------------------

    def _loc(self, span: SourceSpan) -> Location:
        """Build an IR ``Location`` from an AST ``SourceSpan``."""
        return Location(
            source_id=self._source_id,
            start_offset=span.start_offset,
            end_offset=span.end_offset,
            start_line=span.start_line,
            start_col=span.start_col,
        )

    def _source_slice(self, span: SourceSpan) -> str:
        """Return the source-text covered by *span*.

        Used to capture expression source text for runtime diagnostics, such as
        the ``condition`` field of ``MaxIterationsExceeded`` built during loop
        desugaring.
        """
        return self._source_text[span.start_offset : span.end_offset]

    # ------------------------------------------------------------------
    # Binding-type helpers
    # ------------------------------------------------------------------

    def _binding_type(self, decl_node_id: int) -> Type:
        return self._checked.type_env.binding_type_of(decl_node_id)

    def _function_signature(self, decl_node_id: int) -> FunctionSignature:
        return self._checked.type_env.function_signature_of(decl_node_id)

    def _lower_named_binding(
        self,
        *,
        decl_node_id: int,
        name: str,
        rhs: Expr,
        span: SourceSpan,
        binding_type: Type,
        mutable: bool,
        public: bool,
    ) -> IrBind:
        """Lower one named binding with its checker-selected coercion target.

        Static module bindings receive their symbols during the linker's
        pre-allocation phase, so function captures can refer to them while
        function bodies are lowered. Nested bindings still allocate on demand.
        """
        sym = self._symbol_for_or_alloc_decl(
            decl_node_id,
            name=name,
            mutable=mutable,
            public=public,
        )
        return IrBind(
            location=self._loc(span),
            symbol=sym,
            value=self.lower_coerced(rhs, binding_type),
        )

    def _node_type(self, node_id: int) -> Type:
        return self._checked.node_types[node_id]

    # ------------------------------------------------------------------
    # Core lowering with optional coercion wrapping
    # ------------------------------------------------------------------

    def _coerce_ir(
        self,
        ir: IrExpr,
        source: Type,
        expected: Type,
        location: Location,
        *,
        operation: str = AS_DECIMAL_OPERATION,
    ) -> IrExpr:
        """Wrap pre-lowered IR in ``IrCoerce`` when ``source`` needs ``expected``.

        *operation* labels an int-to-decimal widening's out-of-range error;
        see ``compile_coercion``.
        """
        op = compile_coercion(source, expected, operation=operation)
        if op is None:
            return ir
        return IrCoerce(location=location, value=ir, operation=op)

    def lower_coerced(self, node: Expr, expected: Type) -> IrExpr:
        """Lower *node* as an expression, then wrap in ``IrCoerce`` if needed.

        The node's own checked type is retrieved via ``node_types``; a coercion
        from that type to *expected* is compiled and, if non-``None``, wraps the
        result in ``IrCoerce``.
        """
        return self._coerce_lowered(node, self.lower_expr(node), expected)

    def _coerce_lowered(self, node: Expr, ir: IrExpr, expected: Type) -> IrExpr:
        """Wrap *node*'s lowered *ir* in ``IrCoerce`` if its checked type needs *expected*."""
        return self._coerce_ir(ir, self._node_type(node.node_id), expected, self._loc(node.span))

    def _lower_array_items(self, node: Expr, element_type: Type) -> IrMakeArray:
        """Lower the array literal that *node* is or names, items coerced to *element_type*."""
        literal = node
        while isinstance(literal, VarRef):
            named = self._binding_references.declaration_for(literal.node_id)
            assert named is not None
            literal = named.value
        array_type = self._node_type(literal.node_id)
        array = self.lower_expr(literal)
        assert isinstance(array_type, ArrayType) and isinstance(array, IrMakeArray)
        items = tuple(
            self._coerce_ir(item, array_type.elem, element_type, item.location)
            for item in array.items
        )
        return replace(array, location=self._loc(node.span), items=items)

    def lower_expr(self, node: Expr) -> IrExpr:
        """Lower an AST expression node to its own-typed IR (no outer coercion)."""
        match node:
            # ----------------------------------------------------------
            # Literals
            # ----------------------------------------------------------
            case IntLit(value=v, span=span):
                return IrConstInt(location=self._loc(span), value=v)

            case DecimalLit(value=v, span=span):
                return IrConstDecimal(location=self._loc(span), value=v)

            case BoolLit(value=v, span=span):
                return IrConstBool(location=self._loc(span), value=v)

            case StringLit(value=v, span=span):
                return IrConstText(location=self._loc(span), value=v)

            case NullLit(span=span):
                return IrConstJsonNull(location=self._loc(span))

            case UnitLit(span=span):
                return IrConstUnit(location=self._loc(span))

            # ----------------------------------------------------------
            # Container literals
            # ----------------------------------------------------------
            case ArrayLit() as array_node:
                return self._lower_array_lit(array_node)

            case DictLit() as dict_node:
                return self._lower_dict_lit(dict_node)

            # ----------------------------------------------------------
            # Variable reference — constructor ref or IrLoad
            # ----------------------------------------------------------
            case VarRef(node_id=nid, span=span):
                if self._checked.constructor_ref_for(nid) is not None:
                    if isinstance(self._node_type(nid), FunctionType):
                        return self._lower_constructor_function_value(nid, span)
                    # Fieldless or all-defaulted constructor as a value → construct now.
                    return self._lower_nullary_constructor(nid, span)

                ref = cast(BindingRef, self._checked.binding_for(nid))
                if ref.kind is BinderKind.builtin_var_binding:
                    # A ``builtin var`` read is keyed by its defining module
                    # and name; the interpreter routes ``std/config`` keys to
                    # engine registers and other keys to host-backed values.
                    return IrBuiltinLoad(
                        location=self._loc(span),
                        key=builtin_var_key(ref.module_id, ref.scope_path, ref.name),
                    )
                if ref.kind is BinderKind.evidence_binding:
                    return IrLoad(
                        location=self._loc(span),
                        symbol=self._evidence_env[self._named_entries[ref.decl_node_id]],
                    )
                if ref.kind is BinderKind.function_binding and ref.is_builtin:
                    return self._lower_builtin_value(ref, nid, span)
                if ref.kind is BinderKind.instance_binding:
                    return self._lower_instance_reference(ref, nid, span)
                if nid in self._checked.evidence:
                    return self._lower_occurrence_value(ref, nid, span)
                declaration = self._binding_references.declarations.get(ref.decl_node_id)
                if self._bound_constants is not None and declaration is not None:
                    sym = self._bind_constant(declaration, self._bound_constants)
                else:
                    sym = self._sym_for_decl(ref.decl_node_id)
                return IrLoad(location=self._loc(span), symbol=sym)

            # ----------------------------------------------------------
            # Block → IrBlock
            # ----------------------------------------------------------
            case Block(items=items, span=span):
                return self._lower_block(items, span)

            # ----------------------------------------------------------
            # Operator nodes
            # ----------------------------------------------------------
            case BinaryOp(op=op, left=left_expr, right=right_expr, span=span):
                return self._lower_binary_op(op, left_expr, right_expr, span)

            case OperatorRef():
                return self._lower_operator_ref(node)

            case UnaryNot(operand=operand_expr, span=span):
                return IrNot(
                    location=self._loc(span),
                    value=self.lower_expr(operand_expr),
                )

            case UnaryNeg(operand=operand_expr, span=span):
                op_type = self._node_type(operand_expr.node_id)
                nkind = NumericKind.INT if isinstance(op_type, IntType) else NumericKind.DECIMAL
                return IrNeg(
                    location=self._loc(span),
                    kind=nkind,
                    value=self.lower_expr(operand_expr),
                )

            # ----------------------------------------------------------
            # Field access → IrField or a bound-method partial closure
            # ----------------------------------------------------------
            case FieldAccess(obj=obj_expr, field=field_name, span=span):
                selected_method = self._checked.method_selection_for(node.node_id)
                if selected_method is not None:
                    return self._lower_bound_method(node, selected_method)
                obj_type = cast(
                    "RecordType | EnumType | ExceptionType", self._node_type(obj_expr.node_id)
                )
                return IrField(
                    location=self._loc(span),
                    value=self.lower_expr(obj_expr),
                    nominal=NominalId(obj_type.decl_id),
                    field=field_name,
                )

            # ----------------------------------------------------------
            # Record update → IrUpdateRecord
            # ----------------------------------------------------------
            case RecordUpdate(target=target_expr, updates=updates, span=span):
                field_types = self._constructor_field_types(node.node_id)
                ir_updates = tuple(
                    (u.name, self.lower_coerced(u.value, field_types[u.name])) for u in updates
                )
                return IrUpdateRecord(
                    location=self._loc(span),
                    value=self.lower_expr(target_expr),
                    updates=ir_updates,
                )

            # ----------------------------------------------------------
            # Index access → IrIndex
            # ----------------------------------------------------------
            case IndexAccess(obj=obj_expr, index=index_expr, span=span):
                container_type = self._node_type(obj_expr.node_id)
                kind = self._kind_for_container(container_type)
                return IrIndex(
                    location=self._loc(span),
                    kind=kind,
                    value=self.lower_expr(obj_expr),
                    index=self.lower_coerced(index_expr, self._index_expected_type(container_type)),
                )

            # ----------------------------------------------------------
            # Template string → IrRenderTemplate
            # ----------------------------------------------------------
            case Template(segments=segments, span=span):
                ir_segs: list[IrTemplateText | IrTemplateValue] = []
                for seg in segments:
                    if isinstance(seg, TextSegment):
                        ir_segs.append(IrTemplateText(text=seg.text))
                    elif isinstance(seg, InterpSegment):
                        ir_segs.append(
                            IrTemplateValue(
                                value=self.lower_expr(seg.expr),
                                evidence=self._show_operand(seg.node_id, seg.span),
                            )
                        )
                    else:
                        assert_never(seg)  # pragma: no cover
                return IrRenderTemplate(location=self._loc(span), segments=tuple(ir_segs))

            # ----------------------------------------------------------
            # Call — constructor calls lowered here; all other calls deferred
            # ----------------------------------------------------------
            case Call(node_id=nid, span=span, evidence=entries) as call_node:
                self._note_explicit_entries(entries)
                return self._lower_call(call_node, nid, span)

            case TypeApply(expr=applied_expr):
                return self.lower_expr(applied_expr)

            case EvidenceApply(expr=applied_expr, entries=entries):
                self._note_explicit_entries(entries)
                return self.lower_expr(applied_expr)

            case Cast(expr=operand, test_only=test_only, span=span, node_id=nid):
                spec = self._checked.cast_specs[nid]
                source_type = self._node_type(operand.node_id)
                inner = self.lower_expr(operand)
                failure_mode = (
                    ConversionFailureMode.RETURN_OPTION
                    if test_only
                    else ConversionFailureMode.RAISE_CAST_ERROR
                )
                if spec.parses:
                    return IrParse(
                        location=self._loc(span),
                        value=inner,
                        evidence=self._evidence_operands(nid, span)[0],
                        origin=None,
                        failure_mode=failure_mode,
                        source_label=runtime_label(source_type),
                    )
                if spec.kind is CastKind.GENERIC:
                    operands = self._evidence_operands(nid, span)
                    show = operands[0] if spec.generic_show else None
                    source_term, target_term, *parse = operands[int(spec.generic_show) :]
                    return IrGenericCast(
                        location=self._loc(span),
                        value=inner,
                        source=source_term,
                        target=target_term,
                        show=show,
                        failure_mode=failure_mode,
                        parse=parse[0] if parse else None,
                    )
                if spec.kind is CastKind.NOMINAL_DOWNCAST:
                    return IrNominalCast(
                        location=self._loc(span),
                        nominals=self._downcast_accepted_nominals(source_type, spec.target_type),
                        value=inner,
                        test_only=test_only,
                        source_label=runtime_label(source_type),
                        target_label=runtime_label(spec.target_type),
                        evidence=self._show_operand(nid, span),
                    )
                return self._lower_conversion(
                    inner,
                    source_type,
                    spec.target_type,
                    spec.kind,
                    span,
                    node_id=nid,
                    failure_mode=failure_mode,
                )

            case IsTest(expr=operand, negated=negated, span=span, node_id=nid):
                member = cast(ConstructorRef, self._checked.constructor_ref_for(nid))
                return IrNominalIs(
                    location=self._loc(span),
                    nominal=NominalId(member.owner_decl_node_id),
                    value=self.lower_expr(operand),
                    negated=negated,
                )

            # ----------------------------------------------------------
            # Control flow — if, raise, try
            # ----------------------------------------------------------
            case If(branches=branches, span=span, node_id=nid):
                return self._lower_if(branches, span, self._node_type(nid))

            case Raise(exc=exc_expr, span=span):
                return IrRaise(
                    location=self._loc(span),
                    exc=self.lower_expr(exc_expr) if exc_expr is not None else None,
                )

            case Return(value=value_expr, span=span):
                expected = self._return_expected_stack[-1]
                return IrReturn(
                    location=self._loc(span),
                    value=IrConstUnit(location=self._loc(span))
                    if value_expr is None
                    else self.lower_coerced(value_expr, expected),
                )

            case Try(body=body_expr, handlers=handlers, finalizer=finalizer, span=span):
                return self._lower_try(body_expr, handlers, finalizer, span)

            # ----------------------------------------------------------
            # Case expression
            # ----------------------------------------------------------
            case Case(subject=subject_expr, branches=branches, span=span, node_id=nid):
                return self._lower_case(nid, subject_expr, branches, span, self._node_type(nid))

            # ----------------------------------------------------------
            # loop expression → IrLoop (desugared by _lower_loop)
            # ----------------------------------------------------------
            case Loop(
                for_var=for_var,
                for_iter=for_iter_expr,
                for_range_to=for_range_to_expr,
                for_range_down=for_range_down,
                for_range_step=for_range_step_expr,
                while_cond=while_cond_expr,
                bound=bound_expr,
                body=body_expr,
                until_cond=until_cond_expr,
                span=span,
                node_id=loop_nid,
            ):
                return self._lower_loop(
                    for_var=for_var,
                    for_iter_expr=for_iter_expr,
                    for_range_to_expr=for_range_to_expr,
                    for_range_down=for_range_down,
                    for_range_step_expr=for_range_step_expr,
                    while_cond_expr=while_cond_expr,
                    bound_expr=bound_expr,
                    body_expr=body_expr,
                    until_cond_expr=until_cond_expr,
                    span=span,
                    loop_nid=loop_nid,
                )

            # ----------------------------------------------------------
            # break / continue — wire to the existing IR signals
            # ----------------------------------------------------------
            case Break(span=span):
                return IrBreak(location=self._loc(span))

            case Continue(span=span):
                return IrContinue(location=self._loc(span))

            # ----------------------------------------------------------
            # Lambda expression
            # ----------------------------------------------------------
            case Lambda(params=params, body=body_expr, span=span, node_id=nid):
                return self._lower_lambda(params, body_expr, span, nid)

            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    # ------------------------------------------------------------------
    # Loop desugar
    # ------------------------------------------------------------------

    def _lower_loop(
        self,
        *,
        for_var: "str | None",
        for_iter_expr: "Expr | None",
        for_range_to_expr: "Expr | None",
        for_range_down: bool,
        for_range_step_expr: "Expr | None",
        while_cond_expr: "Expr | None",
        bound_expr: "Expr | None",
        body_expr: "Expr",
        until_cond_expr: "Expr | None",
        span: "SourceSpan",
        loop_nid: int,
    ) -> IrExpr:
        """Desugar a ``Loop`` AST node to ``IrLoop(body)``.

        **Collection for — pre-loop** (emitted as needed):
        - ``IrBind(__it, IrIterInit(lower(for_iter_expr)))``  — mutable; for ``for``
        - ``IrBind(__n, lower_coerced(bound_expr, IntType()))``      — immutable; for bound
        - ``IrBind(__count, IrConstInt(0))``                         — mutable; for bound

        **Integer-range for — pre-loop** (when ``for_range_to_expr`` is not ``None``):
        - ``IrBind(__cur, lower_coerced(for_iter_expr, IntType()))`` — mutable cursor (start ``a``)
        - ``IrBind(__end, lower_coerced(for_range_to_expr, IntType()))`` — immutable (bound ``b``)
        - ``IrBind(__step, lower_coerced(for_range_step_expr, IntType()))`` or ``IrConstInt(1)``
        - ``IrIf(step <= 0 => IrRaise(RangeError))`` — step guard
        - (followed by the optional ``[n]`` bound items as for collection)

        **``IrLoop(body = IrBlock([…]))``** with:
        For collection ``for``:
        1. For exhaustion check  (``if not IrIterHasNext(__it) => break``)
        2. For variable bind     (``let for_var = IrIterNext(__it)``)
        For integer-range ``for``:
        1. Range termination check  (``if __cur > __end`` or ``__cur < __end`` => break)
        2a. Loop variable bind      (``let for_var = IrLoad(__cur)``)
        2b. Cursor advance          (``__cur := __cur + __step`` or ``… - …``)
        Shared items 3–7:
        3. While guard           (only if ``while_cond_expr`` is not ``None``)
        4. Bound check           (only if bounded)
        5. Count increment       (only if bounded)
        6. Body                  (always)
        7. Until guard           (only if ``until_cond_expr`` is not ``None``)

        Returns ``IrSequence(pre_items..., IrLoop)`` when pre-loop items exist;
        the plain ``IrLoop`` when not.
        """
        loc = self._loc(span)
        pre_items: list[IrExpr] = []
        it_sym: SymbolId | None = None
        # (cursor, end, step) symbols of an integer-range ``for``.
        range_syms: tuple[SymbolId, SymbolId, SymbolId] | None = None
        # (limit, count) symbols of an iteration bound.
        bound_syms: tuple[SymbolId, SymbolId] | None = None

        if for_range_to_expr is not None:
            # ---- Integer-range for pre-loop ----
            # __cur: mutable int cursor, initialised to start a (the parser
            # stores a range's lower bound in for_iter)
            cur_sym = self._alloc_synthetic_sym(mutable=True)
            pre_items.append(
                IrBind(
                    location=loc,
                    symbol=cur_sym,
                    value=self.lower_coerced(cast(Expr, for_iter_expr), IntType()),
                )
            )
            # __end: immutable int, the to/downto bound b
            end_sym = self._alloc_synthetic_sym(mutable=False)
            pre_items.append(
                IrBind(
                    location=loc,
                    symbol=end_sym,
                    value=self.lower_coerced(for_range_to_expr, IntType()),
                )
            )
            # __step: immutable int; from by-expr or default 1
            step_sym = self._alloc_synthetic_sym(mutable=False)
            step_value: IrExpr
            if for_range_step_expr is not None:
                step_value = self.lower_coerced(for_range_step_expr, IntType())
            else:
                step_value = IrConstInt(location=loc, value=1)
            pre_items.append(IrBind(location=loc, symbol=step_sym, value=step_value))
            range_syms = (cur_sym, end_sym, step_sym)
            # Step guard: if __step <= 0 => raise RangeError(...)
            range_error_nominal = self._link.builtin_nominals.resolve("RangeError")
            pre_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=IrCompare(
                                location=loc,
                                op=CmpOp.LE,
                                lhs=IrLoad(location=loc, symbol=step_sym),
                                rhs=IrConstInt(location=loc, value=0),
                            ),
                            body=IrRaise(
                                location=loc,
                                exc=IrMakeException(
                                    location=loc,
                                    nominal=range_error_nominal,
                                    fields=(
                                        (
                                            "message",
                                            IrRenderTemplate(
                                                location=loc,
                                                segments=(
                                                    IrTemplateText(
                                                        "Loop step must be positive, got "
                                                    ),
                                                    IrTemplateValue(
                                                        IrLoad(location=loc, symbol=step_sym)
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                    has_else=False,
                )
            )
        else:
            # ---- Collection for pre-loop ----
            if for_iter_expr is not None:
                it_sym = self._alloc_synthetic_sym(mutable=True)
                pre_items.append(
                    IrBind(
                        location=loc,
                        symbol=it_sym,
                        value=IrIterInit(
                            location=loc,
                            collection=self.lower_expr(for_iter_expr),
                        ),
                    )
                )

        for_var_sym: SymbolId | None = None
        if for_var is not None:
            for_var_sym = self._alloc_sym(loop_nid, name=for_var, mutable=False, public=False)

        # Pre-loop: bound initialisation (shared by both paths)
        if bound_expr is not None:
            n_sym = self._alloc_synthetic_sym(mutable=False)
            pre_items.append(
                IrBind(
                    location=loc,
                    symbol=n_sym,
                    value=self.lower_coerced(bound_expr, IntType()),
                )
            )
            count_sym = self._alloc_synthetic_sym(mutable=True)
            pre_items.append(
                IrBind(
                    location=loc,
                    symbol=count_sym,
                    value=IrConstInt(location=loc, value=0),
                )
            )
            bound_syms = n_sym, count_sym

        body_items: list[IrExpr] = []

        if range_syms is not None:
            # ---- Integer-range body items 1 and 2 ----
            cur_sym, end_sym, step_sym = range_syms
            # Item 1: range termination — if __cur > __end (to) or __cur < __end (downto) => break
            term_op = CmpOp.LT if for_range_down else CmpOp.GT
            body_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=IrCompare(
                                location=loc,
                                op=term_op,
                                lhs=IrLoad(location=loc, symbol=cur_sym),
                                rhs=IrLoad(location=loc, symbol=end_sym),
                            ),
                            body=IrBreak(location=loc),
                        ),
                    ),
                    has_else=False,
                )
            )
            # Item 2a: bind loop variable to current cursor value (read before advance).
            # A range for always has a loop variable (guaranteed by the parser).
            body_items.append(
                IrBind(
                    location=loc,
                    symbol=cast(SymbolId, for_var_sym),
                    value=IrLoad(location=loc, symbol=cur_sym),
                )
            )
            # Item 2b: advance cursor — __cur := __cur + __step (to) or __cur - __step (downto)
            advance_op = ArithOp.SUB if for_range_down else ArithOp.ADD
            body_items.append(
                IrAssign(
                    location=loc,
                    symbol=cur_sym,
                    value=IrArith(
                        location=loc,
                        op=advance_op,
                        kind=ArithKind.INT,
                        lhs=IrLoad(location=loc, symbol=cur_sym),
                        rhs=IrLoad(location=loc, symbol=step_sym),
                    ),
                )
            )
        elif it_sym is not None:
            # ---- Collection for body items 1 and 2 ----
            # Item 1: for exhaustion check — if not IrIterHasNext(__it) then break
            body_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=IrNot(
                                location=loc,
                                value=IrIterHasNext(
                                    location=loc,
                                    iterator=IrLoad(location=loc, symbol=it_sym),
                                ),
                            ),
                            body=IrBreak(location=loc),
                        ),
                    ),
                    has_else=False,
                )
            )

            # Item 2: for variable bind — let for_var = IrIterNext(__it)
            # A collection for always has a loop variable (guaranteed by the parser).
            body_items.append(
                IrBind(
                    location=loc,
                    symbol=cast(SymbolId, for_var_sym),
                    value=IrIterNext(
                        location=loc,
                        iterator=IrLoad(location=loc, symbol=it_sym),
                    ),
                )
            )

        # Item 3: while guard — if not while_cond then break
        if while_cond_expr is not None:
            body_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=IrNot(
                                location=loc,
                                value=self.lower_coerced(while_cond_expr, BoolType()),
                            ),
                            body=IrBreak(location=loc),
                        ),
                    ),
                    has_else=False,
                )
            )

        # Item 4: bound check — if __count >= __n => inner_if
        if bound_syms is not None:
            n_sym, count_sym = bound_syms
            until_source = (
                self._source_slice(until_cond_expr.span) if until_cond_expr is not None else "false"
            )
            # Inner if: if __count == 0 => IrBreak else => IrRaise(MaxIterationsExceeded)
            max_iterations_exceeded_nominal = self._link.builtin_nominals.resolve(
                "MaxIterationsExceeded"
            )
            inner_if = IrIf(
                location=loc,
                branches=(
                    IrIfBranch(
                        cond=IrCompare(
                            location=loc,
                            op=CmpOp.EQ,
                            lhs=IrLoad(location=loc, symbol=count_sym),
                            rhs=IrConstInt(location=loc, value=0),
                        ),
                        body=IrBreak(location=loc),
                    ),
                    IrIfBranch(
                        cond=None,
                        body=IrRaise(
                            location=loc,
                            exc=IrMakeException(
                                location=loc,
                                nominal=max_iterations_exceeded_nominal,
                                fields=(
                                    (
                                        "message",
                                        IrRenderTemplate(
                                            location=loc,
                                            segments=(
                                                IrTemplateText(
                                                    "Loop exhausted its iteration limit of "
                                                ),
                                                IrTemplateValue(IrLoad(location=loc, symbol=n_sym)),
                                            ),
                                        ),
                                    ),
                                    ("limit", IrLoad(location=loc, symbol=n_sym)),
                                    (
                                        "condition",
                                        IrConstText(location=loc, value=until_source),
                                    ),
                                    (
                                        "last-condition-value",
                                        IrConstBool(location=loc, value=False),
                                    ),
                                    ("metadata", IrConstJsonNull(location=loc)),
                                ),
                            ),
                        ),
                    ),
                ),
                has_else=True,
            )
            # Outer if: if __count >= __n => inner_if   (has_else=False → yields unit)
            body_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=IrCompare(
                                location=loc,
                                op=CmpOp.GE,
                                lhs=IrLoad(location=loc, symbol=count_sym),
                                rhs=IrLoad(location=loc, symbol=n_sym),
                            ),
                            body=inner_if,
                        ),
                    ),
                    has_else=False,
                )
            )

            # Item 5: count increment — __count := __count + 1
            body_items.append(
                IrAssign(
                    location=loc,
                    symbol=count_sym,
                    value=IrArith(
                        location=loc,
                        op=ArithOp.ADD,
                        kind=ArithKind.INT,
                        lhs=IrLoad(location=loc, symbol=count_sym),
                        rhs=IrConstInt(location=loc, value=1),
                    ),
                )
            )

        # Item 6: body (value discarded)
        body_items.append(self.lower_expr(body_expr))

        # Item 7: until guard (only when until_cond is present)
        if until_cond_expr is not None:
            body_items.append(
                IrIf(
                    location=loc,
                    branches=(
                        IrIfBranch(
                            cond=self.lower_coerced(until_cond_expr, BoolType()),
                            body=IrBreak(location=loc),
                        ),
                    ),
                    has_else=False,
                )
            )

        loop = IrLoop(
            location=loc,
            body=IrBlock(location=loc, items=tuple(body_items)),
        )

        if pre_items:
            return IrSequence(location=loc, items=(*pre_items, loop))
        return loop

    # ------------------------------------------------------------------
    # Container literal helpers
    # ------------------------------------------------------------------

    def _lower_array_lit(self, node: ArrayLit) -> IrExpr:
        """Lower an ``ArrayLit``, applying element-level coercions.

        A literal typed directly as ``json`` (checker: a literal in an
        expected-json position, so every element already checks against
        ``json`` — see ``typecheck.checker._check_array_lit``) lowers each
        element against ``json`` and builds an ``IrMakeJsonArray`` directly:
        a ``JsonValue`` is constructed from the start, and no AgL ``array``
        value is ever materialized or coerced.
        """
        own_type = self._node_type(node.node_id)
        if isinstance(own_type, JsonType):
            json_items = tuple(self.lower_coerced(e, JsonType()) for e in node.elements)
            return IrMakeJsonArray(location=self._loc(node.span), items=json_items)
        elem_type = cast(ArrayType, own_type).elem
        items = tuple(self.lower_coerced(e, elem_type) for e in node.elements)
        return IrMakeArray(location=self._loc(node.span), items=items)

    def _lower_dict_lit(self, node: DictLit) -> IrExpr:
        """Lower a ``DictLit``, applying key- and value-level coercions.

        See ``_lower_array_lit`` for the ``json``-typed literal case: it
        lowers to ``IrMakeJsonObject`` directly rather than building a
        ``DictValue`` and coercing it. A ``json``-typed literal's keys are
        checked ``text`` (``_check_dict_lit``), so each key lowers directly with
        no coercion to apply.
        """
        own_type = self._node_type(node.node_id)
        if isinstance(own_type, JsonType):
            json_entries = tuple(
                (self.lower_expr(e.key), self.lower_coerced(e.value, JsonType()))
                for e in node.entries
            )
            return IrMakeJsonObject(location=self._loc(node.span), entries=json_entries)
        dict_type = cast(DictType, own_type)
        ir_entries = tuple(
            (self.lower_coerced(e.key, dict_type.key), self.lower_coerced(e.value, dict_type.value))
            for e in node.entries
        )
        return IrMakeDict(location=self._loc(node.span), entries=ir_entries)

    # ------------------------------------------------------------------
    # Operator helpers
    # ------------------------------------------------------------------

    def _lower_binary_op(self, op: BinOp, left: Expr, right: Expr, span: SourceSpan) -> IrExpr:
        """Lower a BinaryOp to the appropriate IR node."""
        loc = self._loc(span)

        left_type = self._node_type(left.node_id)
        if isinstance(left_type, BottomType):
            return self.lower_expr(left)
        lhs = _Operand(self.lower_expr(left), left_type, self._loc(left.span))
        rhs = _Operand(
            self.lower_expr(right), self._node_type(right.node_id), self._loc(right.span)
        )
        if isinstance(rhs.type, BottomType) and op is not BinOp.AND and op is not BinOp.OR:
            return IrSequence(location=loc, items=(lhs.ir, rhs.ir))
        return self._lower_binary_operands(op, lhs, rhs, loc)[0]

    def _lower_operator_ref(self, node: OperatorRef) -> IrMakeClosure:
        """Eta-expand ``(op)`` into a closure over its checked operand types."""
        function_type = cast(FunctionType, self._node_type(node.node_id))
        loc = self._loc(node.span)

        def build_body(param_symbols: tuple[SymbolId, ...]) -> IrExpr:
            lhs, rhs = (
                _Operand(IrLoad(location=loc, symbol=symbol), typ, loc)
                for symbol, typ in zip(param_symbols, function_type.params, strict=True)
            )
            body, body_type = self._lower_binary_operands(node.op, lhs, rhs, loc)
            return self._coerce_ir(body, body_type, function_type.result, loc)

        return self._make_partial_closure(function_type, node.span, (), build_body)

    def _lower_binary_operands(
        self, op: BinOp, lhs: _Operand, rhs: _Operand, loc: Location
    ) -> tuple[IrExpr, Type]:
        """Lower a checked binary operation over lowered operands; return it with its type."""
        if op is BinOp.AND:
            return IrAnd(location=loc, lhs=lhs.ir, rhs=rhs.ir), BoolType()
        if op is BinOp.OR:
            return IrOr(location=loc, lhs=lhs.ir, rhs=rhs.ir), BoolType()
        if op is BinOp.IN:
            return self._lower_in_op(lhs, rhs, loc), BoolType()
        if op is BinOp.ADD or op is BinOp.SUB or op is BinOp.MUL:
            return self._lower_arith(op, lhs, rhs, loc)
        if op is BinOp.DIV:
            return self._lower_div(lhs, rhs, loc), DecimalType()
        if op is BinOp.EQ or op is BinOp.NEQ:
            return self._lower_equality(op, lhs, rhs, loc), BoolType()
        if op is BinOp.LT or op is BinOp.LE or op is BinOp.GT or op is BinOp.GE:
            # Both are text, or numbers ordered exactly as they are: nothing is coerced.
            return IrCompare(location=loc, op=_CMP_OP_MAP[op], lhs=lhs.ir, rhs=rhs.ir), BoolType()
        assert_never(op)  # pragma: no cover

    def _coerce_operand(self, operand: _Operand, expected: Type, *, operation: str) -> IrExpr:
        """Wrap a lowered operand in the coercion its checked type needs for *expected*.

        *operation* is the binary operator itself, so a mixed-numeric operand's
        int-to-decimal overflow reads as the operator.
        """
        return self._coerce_ir(
            operand.ir, operand.type, expected, operand.location, operation=operation
        )

    def _compared_operand(self, operand: _Operand, expected: Type) -> IrExpr:
        """Coerce a compared operand to *expected*, leaving an int compared with decimals as is.

        Equality and membership compare an int with a decimal
        exactly, so the int is never widened through the range-checked
        int-to-decimal coercion; no other coercion a comparison needs can fail.
        """
        if _int_against_decimal(operand.type, expected):
            return operand.ir
        return self._coerce_ir(operand.ir, operand.type, expected, operand.location)

    def _lower_arith(
        self, op: BinOp, lhs: _Operand, rhs: _Operand, loc: Location
    ) -> tuple[IrArith, Type]:
        """Lower an arithmetic binary op (ADD/SUB/MUL); return it with its common type."""
        if isinstance(lhs.type, DecimalType) or isinstance(rhs.type, DecimalType):
            common: Type = DecimalType()
            kind = ArithKind.DECIMAL
        else:
            common = IntType()
            kind = ArithKind.INT
        operation = _ARITH_OP_MAP[op].value
        arith = IrArith(
            location=loc,
            op=_ARITH_OP_MAP[op],
            kind=kind,
            lhs=self._coerce_operand(lhs, common, operation=operation),
            rhs=self._coerce_operand(rhs, common, operation=operation),
        )
        return arith, common

    def _lower_div(self, lhs: _Operand, rhs: _Operand, loc: Location) -> IrArith:
        """Lower a DIV op: always coerce both operands to decimal."""
        common: Type = DecimalType()
        return IrArith(
            location=loc,
            op=ArithOp.DIV,
            kind=ArithKind.DECIMAL,
            lhs=self._coerce_operand(lhs, common, operation=ArithOp.DIV.value),
            rhs=self._coerce_operand(rhs, common, operation=ArithOp.DIV.value),
        )

    def _lower_equality(self, op: BinOp, lhs: _Operand, rhs: _Operand, loc: Location) -> IrCompare:
        """Lower EQ/NEQ; mixed int/decimal operands compare exactly."""
        if isinstance(lhs.type, DecimalType) or isinstance(rhs.type, DecimalType):
            common: Type = DecimalType()
        else:
            common = lhs.type
        return IrCompare(
            location=loc,
            op=CmpOp.EQ if op is BinOp.EQ else CmpOp.NEQ,
            lhs=self._compared_operand(lhs, common),
            rhs=self._compared_operand(rhs, common),
        )

    def _lower_in_op(self, item: _Operand, container: _Operand, loc: Location) -> IrContains:
        """Lower the IN operator based on container type."""
        container_type = container.type
        if isinstance(container_type, ArrayType):
            kind = ContainsKind.ARRAY
            item_ir = self._compared_operand(item, container_type.elem)
        elif isinstance(container_type, DictType):
            kind = (
                ContainsKind.DICT_INT_NEEDLE
                if _int_against_decimal(item.type, container_type.key)
                else ContainsKind.DICT
            )
            item_ir = self._compared_operand(item, container_type.key)
        else:  # TextType
            kind = ContainsKind.TEXT
            item_ir = item.ir
        return IrContains(location=loc, kind=kind, item=item_ir, container=container.ir)

    # ------------------------------------------------------------------
    # Constructor lowering helpers
    # ------------------------------------------------------------------

    def _constructor_result_type(self, ref_node_id: int) -> RecordType | ExceptionType | TraitType:
        """Return a constructor's declared result, before any contextual widening."""
        result = self._node_type(ref_node_id)
        if isinstance(result, FunctionType):
            result = result.result
        return self._constructed_nominal(result, ref_node_id)

    def _constructed_nominal(
        self, result: Type, ref_node_id: int
    ) -> RecordType | ExceptionType | TraitType:
        """Return the record, exception or trait constructor *ref_node_id* builds for *result*.

        An enum *result* resolves to the member the constructor reference selected.
        """
        if isinstance(result, EnumType):
            constructor_ref = cast(ConstructorRef, self._checked.constructor_ref_for(ref_node_id))
            return cast(
                RecordType,
                self._checked.type_env.type_table.enum_member_by_decl(
                    result, constructor_ref.owner_decl_node_id
                ),
            )
        return cast("RecordType | ExceptionType | TraitType", result)

    def _lower_nullary_constructor(self, ref_node_id: int, span: "SourceSpan") -> IrExpr:
        """Lower a nullary constructor reference (value position) to an IrMake* node."""
        return self._lower_constructor_from_slots(
            self._constructor_result_type(ref_node_id), {}, span, ref_node_id
        )

    def _lower_constructor_function_value(self, ref_node_id: int, span: "SourceSpan") -> IrExpr:
        """Lower a constructor with fields used as a value.

        A constructor of a trait with supertrait evidence is a closure over that evidence,
        like a generic function value; any other is an ``IrMakeConstructor``.
        """
        result_type = self._constructor_result_type(ref_node_id)
        if ref_node_id not in self._checked.evidence:
            return IrMakeConstructor(
                location=self._loc(span), nominal=NominalId(result_type.decl_id)
            )
        member_names = tuple(self._constructor_field_types(ref_node_id))
        return self._eta_expand(
            ref_node_id,
            span,
            lambda loads: self._lower_constructor_from_slots(
                result_type, dict(zip(member_names, loads, strict=True)), span, ref_node_id
            ),
            own=None,
            captures=(),
        )

    def _explicit_builtin_target_type(self, call_node: Call | CompleteCall) -> Type | None:
        """Look up ``print``/``render``'s optional explicit ``::[T]`` type argument.

        Unlike ``copy``/``shallow_copy`` (whose checked result *is* ``T``, so the
        lowerer reads it straight off ``node_types[call_node.node_id]``), a
        ``print``/``render`` call's own checked type is always ``unit``/``text`` —
        the checker's ``_check_arg_with_optional_explicit_target`` resolves ``T``
        only to validate the argument's assignability and then discards it. So
        ``T`` is looked up here in ``explicit_builtin_targets``, the checker's
        side table recording every built-in call's resolved explicit target
        (see ``CheckedModule.explicit_builtin_targets``); it is absent exactly
        when ``call_node`` has no explicit type argument.
        """
        return self._checked.explicit_builtin_targets.get(call_node.node_id)

    def _lower_builtin_value(
        self,
        ref: BindingRef,
        node_id: int,
        span: SourceSpan,
        *,
        own: _OwnEvidence | None = None,
        captures: tuple[IrCapture, ...] = (),
    ) -> IrExpr:
        """Eta-expand one context-specialized builtin function reference.

        With *own* evidence the closure takes it ahead of its arguments; the built-in
        ignores it.
        """
        static_kind = builtin_type_static_kind(ref.module_id, ref.scope_path, ref.name)
        is_session = ref.module_id.is_standard_library and ref.scope_path == ("Session",)

        def call(loads: tuple[IrExpr, ...]) -> IrExpr:
            # The eta closure's parameters are the built-in's required ones, in
            # order, so its first operand is the receiver of a method and the
            # leading argument of anything else.
            op = static_kind if static_kind is not None else _BUILTIN_OPS[ref.name]
            if ref.is_method:
                operands = self._method_operands(op, loads[1:])
                operands = operands.with_receiver(op, loads[0], is_session=is_session)
            else:
                operands = _BuiltinOperands[IrExpr](value=loads[0] if loads else None)
            return self._lower_builtin_operands(op, operands, node_id=node_id, span=span)

        return self._eta_expand(node_id, span, call, own=own, captures=captures)

    def _lower_instance_reference(self, ref: BindingRef, node_id: int, span: SourceSpan) -> IrExpr:
        """Lower a reference to a named instance as the evidence term it stands for.

        The evidence recorded at the reference resolves the instance's context.
        """
        args = self._checked.evidence.get(node_id, ())
        term: EvidenceTerm
        match args:
            case (*context, ParseReadingEv() as target) | (
                *context,
                ParseGroupEv(root=ParseReadingEv()) as target,
            ):
                term = complete_instance(ref.decl_node_id, context, target)
            case _:
                term = InstanceEv(ref.decl_node_id, args)
        return self._evidence_operand(term, self._loc(span))

    def _instance_key(self, term: InstanceEv) -> int:
        """Intern structural keys bottom-up without hashing or comparing unfolded trees."""
        pending: list[tuple[InstanceEv | DerivedEv, bool]] = [(term, False)]
        while pending:
            current, expanded = pending.pop()
            identity = id(current)
            if identity in self._instance_keys:
                continue
            if not expanded:
                pending.append((current, True))
                pending.extend(
                    (nested, False)
                    for arg in reversed(current.args)
                    if (nested := _nested_instance(arg)) is not None
                )
                continue
            shape = (
                current.decl
                if isinstance(current, InstanceEv)
                else (current.trait, self._type_pool.exact_key(current.type)),
                tuple(self._argument_shape(arg) for arg in current.args),
            )
            key = self._instance_shapes.setdefault(shape, len(self._instance_shapes))
            self._instance_keys[identity] = (current, key)  # Keep temporary terms alive too.
        return self._instance_keys[id(term)][1]

    def _argument_shape(self, term: EvidenceTerm) -> int | EvidenceTerm:
        """The part of an instance's structural shape that its context argument *term* gives."""
        nested = _nested_instance(term)
        return term if nested is None else self._instance_keys[id(nested)][1]

    def _load_instance_evidence(self, term: InstanceEv, location: Location) -> IrExpr | None:
        """Load an existing instance binding without lowering its context again."""
        if not self._instance_is_function(term.decl):
            return IrLoad(location=location, symbol=self._sym_for_decl(term.decl))
        if self._lowering_closed_definition or not is_closed(term, self._open_refs):
            return None
        key = self._instance_key(term)
        if (shared := self._shared_instances.get(key)) is None:
            return None
        return self._load_shared_instance(key, shared, location)

    def _build_instance_evidence(
        self, term: InstanceEv, args: tuple[IrExpr, ...], location: Location
    ) -> IrExpr:
        """Call the instance function, sharing closed, unobservable constructions."""
        build = IrDirectCall(
            location=location, function_id=self._link.fn_node_to_id[term.decl], arguments=args
        )
        if not self._is_shareable(term):
            return build
        assert not self._frozen_statics
        key = self._instance_key(term)
        shared = _SharedInstance(
            term=term,
            source_index=self._source_index,
            symbol=self._alloc_synthetic_sym(mutable=False, owner=self._module_id),
            build=build,
        )
        self._shared_instances[key] = shared
        return self._load_shared_instance(key, shared, location)

    def _load_shared_instance(
        self, key: int, shared: _SharedInstance, location: Location
    ) -> IrLoad:
        if self._current_function is not None:
            self._static_loads.setdefault(self._current_function, set()).add(key)
        return IrLoad(location=location, symbol=shared.symbol)

    def _construction_closure(self, term: InstanceEv) -> frozenset[int]:
        """The declarations that building *term* reads, transitively (``construction_closure``)."""
        key = self._instance_key(term)
        closure = self._closures.get(key)
        if closure is None:
            # The entries the term refers to, directly or not, build with it.
            terms: list[EvidenceTerm] = [term]
            seen: set[ParseRefEv] = set()
            for built in terms:
                for part in walk_evidence((built,)):
                    if isinstance(part, ParseRefEv) and part not in seen:
                        seen.add(part)
                        terms.append(self._parse_terms[part])
            closure = self._binding_references.construction_closure(instance_decls(terms))
            self._closures[key] = closure
        return closure

    def _is_shareable(self, term: InstanceEv) -> bool:
        """Whether *term* may be built once, in a static initialized with this module.

        It must be closed and unobservable, and its construction closure must name no
        instance of another module of this module's import cycle, which may not be
        initialized yet.
        """
        if (
            self._lowering_closed_definition
            or not is_closed(term, self._open_refs)
            or self._is_observable(term)
        ):
            return False
        return not any(
            (instance := self._type_table.instance_declared_at(decl)) is not None
            and instance.module_id in self._import_peers
            for decl in self._construction_closure(term)
        )

    def _lower_occurrence_value(
        self,
        ref: BindingRef,
        node_id: int,
        span: SourceSpan,
        *,
        own: _OwnEvidence | None = None,
        captures: tuple[IrCapture, ...] = (),
    ) -> IrExpr:
        """Eta-expand a function reference around its occurrence's evidence."""
        return self._eta_expand(
            node_id,
            span,
            lambda loads: self._lower_direct_call_with_args(
                declaration=ref.decl_node_id,
                span=span,
                arguments=loads,
                evidence_node=node_id,
            ),
            own=own,
            captures=captures,
        )

    def _eta_expand(
        self,
        node_id: int,
        span: SourceSpan,
        call: Callable[[tuple[IrExpr, ...]], IrExpr],
        *,
        own: _OwnEvidence | None,
        captures: tuple[IrCapture, ...],
    ) -> IrExpr:
        """Eta-expand the function reference at *node_id* around its occurrence's evidence.

        A function value carries no implicit arguments: the closure it becomes passes the
        evidence it captured at creation on every call. *call* builds the reference's call
        from the loads of the closure's arguments. With *own* evidence, the closure takes it
        ahead of its arguments instead, for the evidence that reads it; *captures* are what
        that evidence needs besides.
        """
        function_type = cast(FunctionType, self._node_type(node_id))
        loc = self._loc(span)
        own_count = 0 if own is None else len(own.entries)

        def build_body(param_symbols: tuple[SymbolId, ...]) -> IrExpr:
            with self._own_evidence_scope(own, param_symbols[:own_count]):
                return call(
                    tuple(
                        IrLoad(location=loc, symbol=symbol) for symbol in param_symbols[own_count:]
                    )
                )

        return self._closure_over_evidence(
            node_id,
            span,
            lambda binds, created: self._block_of(
                loc,
                (
                    *binds,
                    self._make_partial_closure(
                        function_type,
                        span,
                        (*created, *captures),
                        build_body,
                        evidence_count=own_count,
                    ),
                ),
            ),
            self._deferred_member_evidence.get(node_id, frozenset()),
        )

    @staticmethod
    def _block_of(location: Location, items: tuple[IrExpr, ...]) -> IrExpr:
        """Return the single item itself, else a block of *items*."""
        return items[0] if len(items) == 1 else IrBlock(location=location, items=items)

    def _lower_resolved_resource(self, path: str | None, span: SourceSpan) -> IrResource:
        """Resolve, record, and lower a resource relative to this module."""
        try:
            resolved = resolve_resource(self._resource_root, path)
        except ResourceError as exc:
            raise ResourceError(str(exc), span=span) from exc
        self.resources.append((self._resource_root, path, resolved))
        return IrResource(location=self._loc(span), path=str(resolved))

    @staticmethod
    def _method_operands(op: _BuiltinOp, rest: tuple[IrExpr, ...]) -> _BuiltinOperands[IrExpr]:
        """Place a built-in method's operands other than its receiver.

        A session operation takes at most one argument; an ``ask`` takes its
        prompt; the value-shaped built-ins take nothing beyond the receiver
        their caller places with :meth:`_BuiltinOperands.with_receiver`.
        """
        if isinstance(op, IrSessionOpKind):
            return _BuiltinOperands[IrExpr](argument=rest[0] if rest else None)
        return _BuiltinOperands[IrExpr](value=rest[0] if rest else None)

    def _builtin_result_type(self, node_id: int) -> Type:
        """The checked result of the built-in called, now or by a partial call, at *node_id*."""
        call_type = self._node_type(node_id)
        if node_id in self._checked.partial_calls:
            return cast(FunctionType, call_type).result
        return call_type

    def _builtin_subject_type(self, op: _BuiltinOp, call_node: Call | CompleteCall) -> Type | None:
        """The checked coercion target for a built-in's leading argument, if any.

        ``copy``/``shallow-copy`` carry it in the result type; ``print``/``render``
        read it from the checker's side table. For other built-ins ``::[T]`` names
        the output contract rather than the argument.
        """
        if op is BuiltinKind.COPY or op is BuiltinKind.SHALLOW_COPY:
            return self._builtin_result_type(call_node.node_id)
        if op is BuiltinKind.PRINT or op is BuiltinKind.RENDER:
            return self._explicit_builtin_target_type(call_node)
        return None

    @staticmethod
    def _call_operands[A: CallArg](
        op: _BuiltinOp, call_node: CallFields[A], *, receiver: A | None, is_session: bool
    ) -> _BuiltinOperands[A]:
        """Place one built-in call's argument expressions into its operation's operands.

        Each family resolves its own positional and named spellings: a session
        operation takes a single argument, ``Session::open`` three slots, a
        resource a literal path, and every other built-in a leading argument
        plus options addressed by name.
        """
        named = {argument.name: argument.value for argument in call_node.named_args}
        operands: _BuiltinOperands[A]
        if isinstance(op, IrSessionOpKind):
            spelling = _SESSION_OP_ARGUMENTS.get(op)
            argument = (
                call_node.args[0]
                if call_node.args
                else None
                if spelling is None
                else named.get(spelling)
            )
            operands = _BuiltinOperands(argument=argument)
        elif op is BuiltinStaticKind.SESSION_OPEN:
            operands = _BuiltinOperands(
                value=call_node.args[0] if call_node.args else named["agent"],
                transport=call_node.args[1] if len(call_node.args) > 1 else named.get("transport"),
                name=call_node.args[2] if len(call_node.args) > 2 else named.get("name"),
                sandbox=call_node.args[3] if len(call_node.args) > 3 else named.get("sandbox"),
                env=call_node.args[4] if len(call_node.args) > 4 else named.get("env"),
            )
        elif op is BuiltinKind.RESOURCE or op is BuiltinKind.RESOURCE_DIR:
            operands = _BuiltinOperands(
                path=resource_path(call_node, is_directory=op is BuiltinKind.RESOURCE_DIR)
            )
        else:
            # The declared zones take the subject positionally and every option by
            # name, so a positional argument after the subject is a bare-name shorthand.
            named.update((cast(VarRef, argument).name, argument) for argument in call_node.args[1:])
            operands = _BuiltinOperands(
                value=call_node.args[0] if call_node.args else None,
                agent=named.get("agent"),
                pretty=named.get("pretty"),
                quote_strings=named.get("quote-strings"),
                env=named.get("env"),
                cwd=named.get("cwd"),
                timeout=named.get("timeout"),
                sandbox=named.get("sandbox"),
                parse_error_retries=named.get("parse-error-retries"),
                format=named.get("format"),
                strict_json=named.get("strict-json"),
            )
        if receiver is None:
            return operands
        return operands.with_receiver(op, receiver, is_session=is_session)

    def _lower_builtin_call(
        self,
        op: _BuiltinOp,
        call_node: CompleteCall,
        span: "SourceSpan",
        *,
        receiver: Expr | None = None,
        is_session: bool = False,
        dotted: bool = False,
    ) -> IrExpr:
        """Lower a built-in call by collecting its arguments as host operands.

        The host operation reads its operands in an order of its own. A *dotted* call's
        *receiver* evaluates ahead of the evidence; a qualified call's is an argument.
        """
        written = self._written_arguments(call_node)
        placed = self._call_operands(op, call_node, receiver=receiver, is_session=is_session)

        subject = (
            call_node.args[0] if call_node.args and placed.value is call_node.args[0] else None
        )
        target = self._builtin_subject_type(op, call_node)

        return self._lower_call_in_written_order(
            span,
            evidence_node=call_node.node_id,
            receiver=receiver if dotted else None,
            arguments=written if receiver is None or dotted else (receiver, *written),
            omitted=(None,) if self._reads_ambient_default(op, placed) else (),
            lower_operand=lambda expr: self._lower_operand(
                expr, target if expr is subject else None
            ),
            build=lambda lowered: self._lower_builtin_operands(
                op,
                placed.map(lambda expr: lowered[expr.node_id]),
                node_id=call_node.node_id,
                span=span,
            ),
        )

    @staticmethod
    def _written_arguments(call_node: CompleteCall) -> tuple[Expr, ...]:
        """The argument expressions of *call_node* in written order."""
        return (*call_node.args, *(named.value for named in call_node.named_args))

    def _lower_operand(self, expr: Expr, expected: Type | None = None) -> _CallOperand:
        """Lower an operand with its coercion, which can itself be observable."""
        ir = self.lower_expr(expr) if expected is None else self.lower_coerced(expr, expected)
        can_fail = isinstance(ir, IrCoerce) and isinstance(ir.operation, IntToDecimal)
        return _CallOperand(ir, can_fail or self._is_observable(expr))

    def _in_written_order(
        self,
        operands: Sequence[_CallOperand],
        build: Callable[[tuple[IrExpr, ...]], IrExpr],
        location: Location,
        *,
        omitted: Sequence[int | None] = (),
    ) -> IrExpr:
        """Build a node that evaluates *operands*, listed in written order, in that order.

        The node evaluates each operand at its ``position``, and each omitted argument's
        default, evaluated by the callee after every written operand, at the *omitted*
        positions. The shortest written-order prefix of the observable operands after which the
        rest are read in written order is evaluated into temporaries ahead of the node, so a
        node that is already ordered, or has no observable operands, gets none. *build*
        receives every operand's IR, those as loads of their temporaries. Omitted defaults come
        last in written order; *omitted* holds the positions at which the node evaluates them
        (``None``: unspecified).
        """
        observable = [i for i, operand in enumerate(operands) if operand.observable]
        positions = [operands[i].position for i in observable] + list(omitted)
        start = max(len(positions) - 1, 0)
        while start > 0 and self._is_read_before(positions[start - 1], positions[start]):
            start -= 1
        bound = set(observable[:start])
        binds: list[IrExpr] = []
        irs: list[IrExpr] = []
        for index, operand in enumerate(operands):
            if index in bound:
                symbol = self._alloc_synthetic_sym(mutable=False)
                binds.append(IrBind(location=location, symbol=symbol, value=operand.ir))
                irs.append(IrLoad(location=location, symbol=symbol))
            else:
                irs.append(operand.ir)
        node = build(tuple(irs))
        return IrBlock(location=location, items=(*binds, node)) if binds else node

    @staticmethod
    def _is_read_before(first: int | None, second: int | None) -> bool:
        """Whether a node reads the operand at position *first* before the one at *second*."""
        return first is not None and second is not None and first < second

    def _lower_call_in_written_order(
        self,
        span: SourceSpan,
        *,
        evidence_node: int,
        receiver: Expr | None,
        arguments: Sequence[Expr],
        lower_operand: Callable[[Expr], _CallOperand],
        build: Callable[[Mapping[int, IrExpr]], IrExpr],
        evidence_position: int | None = None,
        positions: Mapping[int, int] | None = None,
        omitted: Sequence[int | None] = (),
    ) -> IrExpr:
        """Lower a call or make that evaluates its operands as written, left to right.

        Written order is the *receiver* of a dot call, the evidence recorded at
        *evidence_node*, then the *arguments*, whatever order the node reads them in. The
        evidence and each operand (via *lower_operand*) are lowered before ordering.
        *build* receives the lowered receiver and arguments by node id, with the evidence
        available separately. *evidence_position* and *positions* are where the node reads
        the evidence and each operand, and *omitted* the positions of its omitted arguments;
        ``None`` or absent, an unspecified order.
        """
        location = self._loc(span)
        # Evidence is lowered here, not through ``_evidence_operands``: no caller nests a
        # call that has already lowered evidence for the same node.
        exprs = tuple(expr for expr in (receiver, *arguments) if expr is not None)
        positions = positions or {}
        lowered = [
            replace(lower_operand(expr), position=positions.get(expr.node_id)) for expr in exprs
        ]
        evidence = [
            _CallOperand(
                self._evidence_operand(term, location),
                self._is_observable(term),
                None if evidence_position is None else evidence_position + index,
            )
            for index, term in enumerate(self._checked.evidence.get(evidence_node, ()))
        ]
        leading = 0 if receiver is None else 1
        end = leading + len(evidence)

        def assemble(irs: tuple[IrExpr, ...]) -> IrExpr:
            with self._lowered_evidence(evidence_node, irs[leading:end]):
                return build(
                    {
                        expr.node_id: ir
                        for expr, ir in zip(exprs, (*irs[:leading], *irs[end:]), strict=True)
                    }
                )

        return self._in_written_order(
            (*lowered[:leading], *evidence, *lowered[leading:]),
            assemble,
            location,
            omitted=omitted,
        )

    def _lower_builtin_operands(
        self,
        op: _BuiltinOp,
        operands: _BuiltinOperands[IrExpr],
        *,
        node_id: int,
        span: "SourceSpan",
    ) -> IrExpr:
        """Build one built-in host operation from already-lowered operands.

        The single place a built-in becomes IR: a direct call, an eta-expanded
        built-in value, and a bound built-in method all collect their own
        arguments and meet here.
        """
        loc = self._loc(span)
        match op:
            case BuiltinKind.PRINT:
                return IrPrint(
                    location=loc,
                    value=operands.subject,
                    evidence=self._show_operand(node_id, span),
                )

            case BuiltinKind.RENDER:
                return IrRenderValue(
                    location=loc,
                    value=operands.subject,
                    pretty=operands.pretty,
                    quote_strings=operands.quote_strings,
                    evidence=self._show_operand(node_id, span),
                )

            case BuiltinKind.COPY | BuiltinKind.SHALLOW_COPY:
                copy_kind = CopyKind.SHALLOW if op is BuiltinKind.SHALLOW_COPY else CopyKind.DEEP
                return IrCopyValue(location=loc, kind=copy_kind, value=operands.subject)

            case BuiltinKind.RESOURCE | BuiltinKind.RESOURCE_DIR:
                return self._lower_resolved_resource(operands.path, span)

            case BuiltinKind.ASK:
                # A free ask names neither agent nor session and runs on the
                # ambient default session.
                session = operands.session
                if session is None and operands.agent is None:
                    session = IrSessionDefault(location=loc, env=self._default_environ_operand(loc))
                return self._lower_ask_operands(
                    node_id=node_id,
                    span=span,
                    prompt=operands.subject,
                    is_request=False,
                    agent=operands.agent,
                    session=session,
                    sandbox=operands.sandbox,
                    env=operands.env,
                    parse_error_retries=operands.parse_error_retries,
                    format=operands.format,
                    strict_json=operands.strict_json,
                )

            case BuiltinKind.ASK_REQUEST:
                return self._lower_ask_operands(
                    node_id=node_id,
                    span=span,
                    prompt=operands.subject,
                    is_request=True,
                    agent=operands.agent,
                    session=None,
                    sandbox=operands.sandbox,
                    env=None,
                    parse_error_retries=operands.parse_error_retries,
                    format=operands.format,
                    strict_json=operands.strict_json,
                )

            case BuiltinKind.SHELL:
                env, cwd, timeout, sandbox = self._default_exec_operands(loc)
                return IrShell(
                    location=loc,
                    command=operands.subject,
                    env=env if operands.env is None else operands.env,
                    cwd=cwd if operands.cwd is None else operands.cwd,
                    timeout=timeout if operands.timeout is None else operands.timeout,
                    sandbox=sandbox if operands.sandbox is None else operands.sandbox,
                )

            case BuiltinKind.EXEC:
                # The host-backed defaults are ordinary IR operands, so each
                # call reads the current module binding.
                env, cwd, timeout, sandbox = self._default_exec_operands(loc)
                return self._lower_exec_operands(
                    node_id=node_id,
                    span=span,
                    command=operands.subject,
                    env=env if operands.env is None else operands.env,
                    cwd=cwd if operands.cwd is None else operands.cwd,
                    timeout=timeout if operands.timeout is None else operands.timeout,
                    sandbox=sandbox if operands.sandbox is None else operands.sandbox,
                    parse_error_retries=(
                        IrConstInt(location=loc, value=0)
                        if operands.parse_error_retries is None
                        else operands.parse_error_retries
                    ),
                    format=operands.format,
                    strict_json=operands.strict_json,
                )

            case BuiltinStaticKind.SESSION_OPEN:
                return IrSessionOpen(
                    location=loc,
                    agent=operands.subject,
                    transport=operands.transport,
                    name=(
                        IrConstText(location=loc, value="")
                        if operands.name is None
                        else operands.name
                    ),
                    sandbox=operands.sandbox,
                    env=operands.env or self._default_environ_operand(loc),
                )

            case BuiltinStaticKind.SESSION_DEFAULT:
                return IrSessionDefault(location=loc, env=self._default_environ_operand(loc))

            case IrSessionOpKind():
                return IrSessionOp(
                    location=loc,
                    session=operands.subject,
                    op=op,
                    arg=operands.argument,
                )

            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _downcast_accepted_nominals(
        self, source_type: Type, target_type: Type
    ) -> tuple[NominalId, ...]:
        """Accepted nominals for a ``NOMINAL_DOWNCAST``: an enum member set, or one exception."""
        if isinstance(target_type, (ExceptionType, RecordType)):
            return (NominalId(target_type.decl_id),)
        return tuple(
            NominalId(member.decl_id)
            for member in self._type_table.shared_enum_members(
                cast(EnumType, source_type), cast(EnumType, target_type)
            )
        )

    def _lower_conversion(
        self,
        value_ir: IrExpr,
        source_type: Type,
        target_type: Type,
        kind: CastKind,
        span: "SourceSpan",
        *,
        node_id: int,
        failure_mode: ConversionFailureMode,
    ) -> IrExpr:
        """Plan *kind*'s conversion and wrap *value_ir* in an ``IrConvert`` or ``IrDecode``.

        An ``as`` that keeps its value is *value_ir* itself; ``as?`` still wraps it in ``Some``.

        A decoding conversion reads its target descriptor from the evidence the checker
        recorded at *node_id* (a closed target's descriptor, or one composed from the
        enclosing function's evidence).

        Shared by ``as`` and ``as?``, which differ only in what a fallible
        failure does at runtime (*failure_mode*). A nominal
        downcast never reaches here, nor does a checker-rejected cast.
        """
        plan = plan_conversion(
            source_type, target_type, cast(ConversionCastKind, kind), self._shape_builder
        )
        match plan:
            case TotalConversion():
                if (
                    plan.conversion is ConversionStrategy.NOOP
                    and failure_mode is not ConversionFailureMode.RETURN_OPTION
                ):
                    return value_ir
                return IrConvert(
                    location=self._loc(span),
                    value=value_ir,
                    conversion=plan.conversion,
                    source_label=plan.source_label,
                    target_label=plan.target_label,
                    failure_mode=failure_mode,
                    evidence=self._show_operand(node_id, span),
                )
            case DecodingConversion():
                descriptor, *show = self._evidence_operands(node_id, span)
                return IrDecode(
                    location=self._loc(span),
                    value=value_ir,
                    descriptor=descriptor,
                    evidence=show[0] if show else None,
                    source=plan.source,
                    source_label=plan.source_label,
                    failure_mode=failure_mode,
                )
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _is_session_builtin_method(self, method: MethodDef) -> bool:
        """Report whether *method* is a builtin method of the standard library's ``Session``."""
        receiver = method.signature.params[0]
        if not method.is_builtin or not isinstance(receiver, RecordType):
            return False
        return method.module_id.is_standard_library and method.scope_path == ("Session",)

    def _builtin_call_of(self, call_node: Call) -> _BuiltinCall | None:
        """The built-in *call_node* calls by name or as a method, or ``None`` for any other call.

        A receiver method spelled as a plain call has its receiver as its first argument.
        """
        nid = call_node.node_id
        callee = call_node.callee
        static_kind = self._checked.resolved.builtin_static_calls.get(nid)
        if static_kind is not None:
            return _BuiltinCall(static_kind, call_node)
        builtin_kind = self._checked.resolved.builtin_calls.get(nid)
        if isinstance(callee, FieldAccess):
            method = self._checked.method_selection_for(callee.node_id)
            if method is None:
                return None
            is_session = self._is_session_builtin_method(method)
            if not is_session and (builtin_kind is None or not method.is_builtin):
                return None
            return _BuiltinCall(
                _BUILTIN_OPS[method.name],
                call_node,
                receiver=callee.obj,
                is_session=is_session,
                dotted=True,
            )
        if builtin_kind is not None:
            return _BuiltinCall(builtin_kind, call_node)
        if not isinstance(callee, VarRef) or not call_node.args:
            return None
        callee_ref = self._checked.binding_for(callee.node_id)
        if callee_ref is None or not (callee_ref.is_builtin and callee_ref.is_method):
            return None
        receiver_type = self._function_signature(callee_ref.decl_node_id).params[0].type
        session = self._checked.type_env.type_table.standard_builtin_declaration("Session")
        is_session = (
            session is not None
            and isinstance(receiver_type, RecordType)
            and receiver_type.decl_id == session.decl_node_id
        )
        if not is_session and BUILTIN_CALL_NAMES.get(callee_ref.name) not in {
            BuiltinKind.ASK,
            BuiltinKind.ASK_REQUEST,
        }:
            return None
        return _BuiltinCall(
            _BUILTIN_OPS[callee_ref.name],
            replace(call_node, args=call_node.args[1:]),
            receiver=call_node.args[0],
            is_session=is_session,
        )

    def _lower_call(self, call_node: "Call", nid: int, span: "SourceSpan") -> IrExpr:
        """Lower a Call node.

        Constructor calls (VarRef callee resolving to a constructor) are lowered
        to IrMakeRecord/IrMakeException. Direct user function and method calls are
        lowered to IrDirectCall; lambda, closure-valued, and other value
        calls to IrIndirectCall; partial calls to the partial-call lowering; and host
        builtins to their dedicated nodes (IrPrint, IrAsk, IrExec, ...).
        """
        callee = call_node.callee
        builtin = self._builtin_call_of(call_node)

        if not is_complete_call(call_node):
            return self._lower_partial_call(call_node, self._checked.partial_calls[nid], span)

        if builtin is not None:
            return self._lower_builtin_call(
                builtin.op,
                cast(CompleteCall, builtin.call),
                span,
                receiver=cast(Expr | None, builtin.receiver),
                is_session=builtin.is_session,
                dotted=builtin.dotted,
            )

        # A call whose callee selected a method: call the method directly with a
        # receiver-first argument list instead of allocating the bound closure
        # the callee expression would otherwise lower to. A partial call has
        # already returned above and keeps that closure.
        if isinstance(callee, FieldAccess):
            method = self._checked.method_selection_for(callee.node_id)
            if method is not None:
                return self._lower_direct_method_call(call_node, method, span)

        if isinstance(callee, VarRef):
            cref = self._checked.constructor_ref_for(callee.node_id)
            if cref is not None:
                return self._lower_named_constructor_call(call_node, span)
            callee_ref = self._checked.binding_for(callee.node_id)
            if callee_ref is not None and callee_ref.kind is BinderKind.function_binding:
                if callee_ref.is_builtin:
                    # Every other call of a built-in has its own lowering above.
                    return self._lower_indirect_call(call_node, span)
                return self._lower_direct_call(callee_ref, call_node, span)

        # Indirect/value call: callee is an arbitrary expression (lambda, let-bound
        # closure, function-value param, etc.).  Named args are rejected by the checker at
        # value-call sites, so only positional args exist here.
        return self._lower_indirect_call(call_node, span)

    def _lower_direct_call_with_args(
        self,
        *,
        declaration: int,
        span: SourceSpan,
        arguments: tuple[IrExpr | UseDefault, ...],
        evidence_node: int,
        trait_value: IrExpr | None = None,
    ) -> IrExpr:
        """Build a call of the function *declaration*, led by the evidence at *evidence_node*.

        A trait member's dispatcher takes its *trait_value* as the evidence ahead of those, if
        the recorded evidence does not lead with it. A call of a member that supplies every
        argument calls the member's slot of that trait value directly; one that omits an
        argument calls the dispatcher, which resolves the defaults.
        """
        location = self._loc(span)
        leading: tuple[IrExpr, ...] = () if trait_value is None else (trait_value,)
        evidence = (*leading, *self._evidence_operands(evidence_node, span))
        slot = self._member_slots().get(declaration)
        if slot is not None and self._is_builtin_trait(slot[0], BuiltinTrait.PARSE):
            source, origin = arguments
            assert not isinstance(source, UseDefault)
            return self._parse_ir(
                location, source, evidence[0], None if isinstance(origin, UseDefault) else origin
            )
        if slot is None or any(isinstance(argument, UseDefault) for argument in arguments):
            return IrDirectCall(
                location=location,
                function_id=self._link.fn_node_to_id[declaration],
                arguments=(*evidence, *arguments),
            )
        supplied = tuple(argument for argument in arguments if not isinstance(argument, UseDefault))
        nominal, name = slot
        return self._lower_slot_call(
            location, evidence[0], nominal, name, (*evidence[1:], *supplied)
        )

    def _lower_slot_call(
        self,
        location: Location,
        trait_value: IrExpr,
        nominal: NominalId,
        member: str,
        arguments: tuple[IrExpr, ...],
    ) -> IrExpr:
        """Build the call of *member*'s implementation slot of *trait_value*.

        *arguments* are the member's own evidence, then its arguments. Derived ``Show`` and
        ``Complete`` evidence has no slot, so their members are nodes reading the evidence.
        ``parse`` reads the whole evidence, derived behaviour included, at the ``Program``
        origin where *arguments* name none.
        """
        if self._is_builtin_trait(nominal, BuiltinTrait.PARSE):
            source, *origins = arguments
            return self._parse_ir(location, source, trait_value, next(iter(origins), None))
        if self._is_builtin_trait(nominal, BuiltinTrait.SHOW):
            [value] = arguments
            single_line = IrConstBool(location=location, value=False)
            return IrRenderValue(
                location=location,
                value=value,
                pretty=single_line,
                quote_strings=single_line,
                evidence=trait_value,
            )
        if self._is_builtin_trait(nominal, BuiltinTrait.COMPLETE):
            [prefix] = arguments
            return IrCompletions(location=location, evidence=trait_value, prefix=prefix)
        return IrIndirectCall(
            location=location,
            callee=IrField(location=location, value=trait_value, nominal=nominal, field=member),
            arguments=arguments,
        )

    def _is_builtin_trait(self, nominal: NominalId, kind: BuiltinTrait) -> bool:
        return self._type_table.traits_by_id()[nominal.value].builtin is kind

    def _parse_ir(
        self, location: Location, source: IrExpr, evidence: IrExpr, origin: IrExpr | None
    ) -> IrExpr:
        """Build the reading of *source* with the ``Parse`` value *evidence*.

        Purely derived evidence with no *origin*, no plan and a type sure to be readable is the
        decoding conversion itself, or *source* unchanged where the type is ``text``.
        """
        if origin is None and (target := self._derived_target(evidence)) is not None:
            if self._descriptors.denotes_text(target):
                return source
            return IrDecode(
                location=location,
                value=source,
                descriptor=target,
                source=DecodeSource.TEXT,
                source_label=runtime_label(TextType()),
                failure_mode=ConversionFailureMode.RAISE_VALUE_PARSE_ERROR,
            )
        return IrParse(
            location=location,
            value=source,
            evidence=evidence,
            origin=origin,
            failure_mode=ConversionFailureMode.RAISE_VALUE_PARSE_ERROR,
            source_label=runtime_label(TextType()),
        )

    def _derived_target(self, evidence: IrExpr) -> IrExpr | None:
        """The descriptor *evidence* reads by, if it is a purely derived, unplanned value of a
        type whose composition cannot fail.
        """
        match evidence:
            case IrParseValue(value=IrDerivedEvidence(), target=target) if not (
                isinstance(target, IrParseReading)
                or (isinstance(target, IrComposeDescriptor) and target.labelled)
            ):
                return target
            case _:
                return None

    def _member_slots(self) -> Mapping[int, tuple[NominalId, str]]:
        """Each trait member's declaration id mapped to its trait and name."""
        if self._member_slot_table is None:
            self._member_slot_table = {
                member.decl_node_id: (NominalId(trait.decl_node_id), member.name)
                for trait in self._checked.type_env.type_table.traits()
                for member in trait.members
            }
        return self._member_slot_table

    def _lower_method_call_node(
        self,
        method: MethodDef,
        receiver: IrExpr,
        arguments: tuple[IrExpr | UseDefault, ...],
        *,
        evidence_node: int,
        span: SourceSpan,
    ) -> IrExpr:
        """Build the call of a user *method* or trait member on *receiver*.

        A method takes its receiver as the first argument. A trait member takes the trait
        value, projected from *receiver* to the member's trait, as leading evidence instead.
        """
        return self._lower_direct_call_with_args(
            declaration=method.decl_node_id,
            span=span,
            arguments=arguments if method.is_trait_member else (receiver, *arguments),
            evidence_node=evidence_node,
            trait_value=(
                self._project_supertrait(receiver, method.supertrait_path, self._loc(span))
                if method.is_trait_member
                else None
            ),
        )

    def _lower_direct_call(
        self,
        callee_ref: BindingRef,
        call_node: CompleteCall,
        span: "SourceSpan",
    ) -> IrExpr:
        """Lower a direct call to a named user function."""
        binding = self._checked.argument_bindings.function_calls[call_node.node_id]
        return self._lower_bound_call(
            call_node,
            binding,
            span,
            evidence_node=call_node.node_id,
            build=lambda lowered: self._lower_direct_call_with_args(
                declaration=callee_ref.decl_node_id,
                span=span,
                arguments=self._bound_arguments(binding, lowered),
                evidence_node=call_node.node_id,
            ),
        )

    @staticmethod
    def _receiver_shift(method: MethodDef) -> int:
        """The offset of *method*'s declared parameters past its receiver parameter, if any."""
        return 0 if method.is_trait_member else 1

    @staticmethod
    def _bound_arguments(
        binding: Sequence[Expr | None],
        lowered: Mapping[int, IrExpr],
        *,
        shift: int = 0,
    ) -> tuple[IrExpr | UseDefault, ...]:
        """Place already-coerced arguments in the checker's binding order.

        Each omitted argument is a ``UseDefault`` indexing the callee declaration's
        parameters, offset by *shift*.
        """
        return tuple(
            UseDefault(param_index=index + shift) if expr is None else lowered[expr.node_id]
            for index, expr in enumerate(binding)
        )

    def _lower_bound_call(
        self,
        call_node: CompleteCall,
        slots: Sequence[Expr | None],
        span: SourceSpan,
        *,
        evidence_node: int,
        build: Callable[[Mapping[int, IrExpr]], IrExpr],
        receiver: Expr | None = None,
        receiver_leads: bool = False,
        lower_operand: Callable[[Expr], _CallOperand] | None = None,
    ) -> IrExpr:
        """Lower a call whose arguments the checker bound to the parameter *slots*.

        The node reads the evidence and then the slots in order, after the *receiver* of a
        trait member call (*receiver_leads*) or after the evidence for any other method. A
        ``None`` slot is an omitted argument, whose default the callee evaluates last.
        Written arguments absent from *slots* are left to *build*. By default, each supplied
        argument is coerced to its checked parameter type; constructors supply *lower_operand*.
        """
        if lower_operand is None:
            param_types = self._checked.argument_bindings.function_param_types[call_node.node_id]
            targets = {
                expr.node_id: typ for expr, typ in zip(slots, param_types) if expr is not None
            }

            def lower_argument(expr: Expr) -> _CallOperand:
                return self._lower_operand(expr, targets.get(expr.node_id))

            lower_operand = lower_argument

        evidence_count = len(self._checked.evidence.get(evidence_node, ()))
        first = evidence_count + (0 if receiver is None else 1)
        positions = {
            slot.node_id: first + index for index, slot in enumerate(slots) if slot is not None
        }
        if receiver is not None:
            positions[receiver.node_id] = 0 if receiver_leads else evidence_count
        return self._lower_call_in_written_order(
            span,
            evidence_node=evidence_node,
            receiver=receiver,
            arguments=tuple(
                expr for expr in self._written_arguments(call_node) if expr.node_id in positions
            ),
            build=build,
            evidence_position=1 if receiver_leads else 0,
            positions=positions,
            omitted=tuple(first + index for index, slot in enumerate(slots) if slot is None),
            lower_operand=lower_operand,
        )

    def _lower_direct_method_call(
        self, call_node: CompleteCall, method: MethodDef, span: SourceSpan
    ) -> IrExpr:
        """Lower a checker-selected member call without allocating a bound closure.

        ``UseDefault.param_index`` indexes the callee *declaration*'s parameters. A method's
        receiver occupies index 0 while the recorded binding covers only the other
        parameters, so its indices shift by one; a trait member's receiver is the
        dispatcher's leading evidence, not a parameter, so they do not shift.
        """
        receiver = cast(FieldAccess, call_node.callee).obj
        binding = self._checked.argument_bindings.function_calls[call_node.node_id]

        def build(lowered: Mapping[int, IrExpr]) -> IrExpr:
            return self._lower_method_call_node(
                method,
                lowered[receiver.node_id],
                self._bound_arguments(binding, lowered, shift=self._receiver_shift(method)),
                evidence_node=call_node.callee.node_id,
                span=span,
            )

        return self._lower_bound_call(
            call_node,
            binding,
            span,
            evidence_node=call_node.callee.node_id,
            receiver=receiver,
            receiver_leads=method.is_trait_member,
            build=build,
        )

    def _lower_indirect_call_with_args(
        self,
        *,
        callee: IrExpr,
        span: SourceSpan,
        arguments: tuple[IrExpr, ...],
    ) -> IrIndirectCall:
        return IrIndirectCall(
            location=self._loc(span),
            callee=callee,
            arguments=arguments,
        )

    def _lower_indirect_call(
        self,
        call_node: CompleteCall,
        span: "SourceSpan",
    ) -> IrIndirectCall:
        """Lower an indirect (value) call to IrIndirectCall.

        The callee is an arbitrary expression.  Arguments are positional-only (the
        checker rejects named args at value-call sites).

        Arguments are lowered with ``lower_coerced`` using the callee's FunctionType
        param types.  This preserves the IR invariant that every runtime value matches
        its statically-declared type — without which the static coercion-elision on the
        function body (``lower_coerced(body, return_type)``) is unsound. Call-site
        coercions let the evaluator invoke the closure without additional runtime
        argument or result coercion.
        """
        callee_ir = self.lower_expr(call_node.callee)
        callee_fn_type = cast(FunctionType, self._node_type(call_node.callee.node_id))
        arg_irs: list[IrExpr] = [
            self.lower_coerced(arg, callee_fn_type.params[i])
            for i, arg in enumerate(call_node.args)
        ]
        return self._lower_indirect_call_with_args(
            callee=callee_ir,
            span=span,
            arguments=tuple(arg_irs),
        )

    def _lower_named_constructor_call(
        self,
        call_node: CompleteCall,
        span: "SourceSpan",
    ) -> IrExpr:
        """Lower a constructor call to an IrMake* node.

        Reuses the field→expr binding the checker already computed (never re-binds),
        then builds the Ir node via ``_lower_constructor_from_slots``. The node reads the
        fields in declaration order; an omitted field's default is a constant.
        """
        node_id = call_node.node_id
        typ = cast("RecordType | ExceptionType | TraitType", self._node_type(node_id))
        arg_exprs = self._checked.argument_bindings.constructor_calls[node_id]
        fields = self._constructor_fields(node_id)
        member_of = {
            arg_exprs[name].node_id: scheme
            for name, (_field_type, scheme) in fields.items()
            if name in arg_exprs and scheme is not None and self._takes_own_evidence(scheme)
        }

        targets = {expr.node_id: fields[name][0] for name, expr in arg_exprs.items()}

        def lower_operand(expr: Expr) -> _CallOperand:
            if expr.node_id not in member_of:
                return self._lower_operand(expr, targets[expr.node_id])
            scheme = member_of[expr.node_id]
            return _CallOperand(
                self._lower_polymorphic_member(expr, scheme),
                self._member_value_is_observable(expr),
            )

        return self._lower_bound_call(
            call_node,
            [arg_exprs[name] for name in fields if name in arg_exprs],
            span,
            evidence_node=node_id,
            build=lambda lowered: self._lower_constructor_from_slots(
                typ,
                {name: lowered[expr.node_id] for name, expr in arg_exprs.items()},
                span,
                node_id,
            ),
            lower_operand=lower_operand,
        )

    def _takes_own_evidence(self, scheme: MemberScheme) -> bool:
        """Whether a trait member of *scheme* takes evidence of its own."""
        return bool(scheme.type_params or evidence_entries(scheme.constraints, self._type_table))

    def _member_value_is_observable(self, arg: Expr) -> bool:
        """Whether creating the value of a member's *arg* is observable (see ``_is_observable``).

        A lambda is created without effects, and a function reference builds its evidence once,
        with the value, except the evidence reading the member's own evidence, which is built at
        each call instead.
        """
        core = self._strip_applications(arg)
        if isinstance(core, Lambda):
            return False
        deferred = self._deferred_member_evidence.get(core.node_id, frozenset())
        return any(
            slot not in deferred and self._is_observable(term)
            for slot, term in enumerate(self._checked.evidence.get(core.node_id, ()))
        )

    def _member_own_evidence(self, arg: Expr, scheme: MemberScheme) -> _OwnEvidence:
        """The own evidence of the polymorphic trait member that *arg* implements."""
        return cast(
            _OwnEvidence,
            self._own_evidence(
                scheme.constraints,
                self._checked.member_evidence_bases[arg.node_id],
                scheme.type_params,
            ),
        )

    def _lower_default_member(
        self, member: TraitMember, cell: SymbolId, span: SourceSpan
    ) -> IrExpr:
        """Lower an omitted *member* to a transparent closure calling its default body.

        The closure reads the trait value from *cell*, which the construction assigns right
        after building the value, and forwards the member's own evidence and the arguments.
        Only the default body counts as a call activation.
        """
        sig = self._checked.type_env.member_signature(member)
        loc = self._loc(span)

        def build_body(param_symbols: tuple[SymbolId, ...]) -> IrExpr:
            return IrDirectCall(
                location=loc,
                function_id=self._link.default_body_ids[member.decl_node_id],
                arguments=(
                    IrLoad(location=loc, symbol=cell),
                    *(IrLoad(location=loc, symbol=symbol) for symbol in param_symbols),
                ),
            )

        return self._make_partial_closure(
            sig.value_type,
            span,
            (IrCapture(symbol=cell, by_cell=True),),
            build_body,
            evidence_count=len(evidence_entries(sig.constraints, self._type_table))
            - 1
            + len(self._implied_constraints(member.decl_node_id)),
            is_dispatcher=True,
        )

    def _lower_polymorphic_member(self, arg: Expr, scheme: MemberScheme) -> IrExpr:
        """Lower the argument of a trait member that takes evidence of its own.

        A member that takes evidence is a function with its own evidence ahead of the declared
        parameters, numbered from the entry the checker recorded for the argument. A lambda
        argument is that function; a function reference is eta-expanded around it. The
        evidence of the reference that does not read the member's own evidence is evaluated
        once, with the value, as for any function value.
        """
        own = self._member_own_evidence(arg, scheme)
        core = self._strip_applications(arg)
        if isinstance(core, Lambda):
            return self._lower_lambda(core.params, core.body, core.span, core.node_id, own=own)
        ref = cast(BindingRef, self._checked.binding_for(core.node_id))
        lower_reference = (
            self._lower_builtin_value if ref.is_builtin else self._lower_occurrence_value
        )
        return lower_reference(
            ref,
            core.node_id,
            core.span,
            own=own,
            captures=self._compute_captures_for(arg, (), arg.node_id),
        )

    def _strip_applications(self, expr: Expr) -> Expr:
        """Return *expr* without its type and evidence applications, as lowering them would."""
        core, entries = peel_applications(expr)
        self._explicit_entries.update(entries)
        return core

    def _constructor_fields(self, node_id: int) -> dict[str, tuple[Type, MemberScheme | None]]:
        """Each field of the constructor occurrence *node_id* by name, as the checker recorded it.

        A field is its type at the occurrence, and the scheme of a polymorphic trait member.
        """
        signature = self._checked.constructor_signatures[node_id]
        return {
            name: (field_type, scheme)
            for name, field_type, scheme in zip(
                signature.field_names,
                signature.field_templates,
                signature.field_schemes,
                strict=True,
            )
        }

    def _constructor_field_types(self, node_id: int) -> dict[str, Type]:
        """The field types of the constructor occurrence *node_id* by name."""
        return {
            name: field_type
            for name, (field_type, _scheme) in self._constructor_fields(node_id).items()
        }

    def _lower_constructor_from_slots(
        self,
        typ: RecordType | ExceptionType | TraitType,
        arg_slots: "dict[str, IrExpr]",
        span: "SourceSpan",
        evidence_node: int | None = None,
    ) -> IrExpr:
        """Build the IrMake* node for a constructor from already-lowered slots.

        A trait's value takes the supertrait and hidden evidence recorded at *evidence_node*
        ahead of its members.

        An omitted field (absent from *arg_slots* because the checker allowed
        the call to skip a defaulted field) lowers to ``UseDefault(index)`` —
        the same sentinel an omitted call argument uses — so the evaluator
        fills it from the constructed nominal's own ``NominalDescriptor
        .field_defaults`` the way ``IrDirectCall`` fills an omitted argument
        from its callee's ``FunctionDescriptor.params``.
        """
        loc = self._loc(span)

        if isinstance(typ, RecordType):
            nominal = NominalId(typ.decl_id)
            # Build fields in declaration order via the shared TypeTable (its
            # TypeDef stores fields as a declaration-ordered tuple).
            ir_fields = tuple(
                (fname, arg_slots.get(fname, UseDefault(index)))
                for index, fname in enumerate(self._type_table.record_fields(typ))
            )
            return IrMakeRecord(location=loc, nominal=nominal, fields=ir_fields)

        if isinstance(typ, TraitType):
            trait = self._type_table.traits_by_id()[typ.decl_id]
            evidence = () if evidence_node is None else self._evidence_operands(evidence_node, span)
            omitted = [member for member in trait.members if member.name not in arg_slots]
            cell = self._alloc_synthetic_sym(mutable=True) if omitted else None
            slots = {
                member.name: (
                    arg_slots[member.name]
                    if cell is None or member.name in arg_slots
                    else self._lower_default_member(member, cell, span)
                )
                for member in trait.members
            }
            # A ``Parse`` value has no supertraits: its evidence is what it reads, if known.
            reading: tuple[IrExpr, ...] = ()
            if trait.builtin is BuiltinTrait.PARSE:
                reading, evidence = evidence, ()
            record: IrExpr = IrMakeRecord(
                location=loc,
                nominal=NominalId(typ.decl_id),
                fields=tuple(
                    zip(
                        trait_slot_names(
                            trait, self._type_table, self._implied_constraints(typ.decl_id)
                        ),
                        (*evidence, *slots.values()),
                        strict=True,
                    )
                ),
            )
            if reading:
                [target] = reading
                record = IrParseValue(location=loc, value=record, target=target)
            if cell is None:
                return record
            return IrSequence(
                location=loc,
                items=(
                    IrBind(location=loc, symbol=cell, value=IrConstUnit(location=loc)),
                    IrAssign(location=loc, symbol=cell, value=record),
                    IrLoad(location=loc, symbol=cell),
                ),
            )

        exc_fields = tuple(
            (fname, arg_slots.get(fname, UseDefault(index)))
            for index, fname in enumerate(self._type_table.exception_fields(typ))
        )
        return IrMakeException(location=loc, nominal=NominalId(typ.decl_id), fields=exc_fields)

    # ------------------------------------------------------------------
    # Partial call lowering
    # ------------------------------------------------------------------

    def _partial_written_non_holes(self, call_node: Call) -> tuple[Expr, ...]:
        return tuple(
            arg
            for arg in (*call_node.args, *(named_arg.value for named_arg in call_node.named_args))
            if not isinstance(arg, Placeholder)
        )

    def _partial_slot_loads(
        self,
        *,
        arguments: tuple[Expr | int | None, ...],
        target_types: Sequence[Type],
        capture_symbols: dict[int, SymbolId],
        param_symbols: tuple[SymbolId, ...],
        span: SourceSpan,
        shift: int = 0,
    ) -> tuple[IrExpr | UseDefault, ...]:
        """Load each slot of a partial call: a captured argument, a hole's parameter or a default.

        An omitted slot is a ``UseDefault`` indexing the callee declaration's parameters,
        offset by *shift*.
        """
        loc = self._loc(span)
        slots: list[IrExpr | UseDefault] = []
        for index, (argument, target_type) in enumerate(zip(arguments, target_types)):
            match argument:
                case None:
                    slots.append(UseDefault(param_index=index + shift))
                case int() as hole_index:
                    slots.append(IrLoad(location=loc, symbol=param_symbols[hole_index]))
                case _:
                    load = IrLoad(location=loc, symbol=capture_symbols[argument.node_id])
                    slots.append(
                        self._coerce_ir(load, self._node_type(argument.node_id), target_type, loc)
                    )
        return tuple(slots)

    def _partial_declared_body(
        self,
        call_node: Call,
        span: SourceSpan,
        spec: PartialCallSpec,
        capture_symbols: dict[int, SymbolId],
        param_symbols: tuple[SymbolId, ...],
        method: MethodDef | None,
        receiver_symbol: SymbolId | None,
    ) -> IrExpr:
        """Build the call a partial application of a declared function or *method* makes.

        A method's receiver is captured in *receiver_symbol*.
        """
        target_types = self._checked.argument_bindings.function_param_types[call_node.node_id]
        arguments = self._partial_slot_loads(
            arguments=spec.arguments,
            target_types=target_types,
            capture_symbols=capture_symbols,
            param_symbols=param_symbols,
            span=span,
            shift=0 if method is None else self._receiver_shift(method),
        )
        if method is not None:
            return self._lower_method_call_node(
                method,
                IrLoad(location=self._loc(span), symbol=cast(SymbolId, receiver_symbol)),
                arguments,
                evidence_node=call_node.callee.node_id,
                span=span,
            )
        callee_ref = cast(BindingRef, self._checked.binding_for(call_node.callee.node_id))
        return self._lower_direct_call_with_args(
            declaration=callee_ref.decl_node_id,
            span=span,
            arguments=arguments,
            evidence_node=call_node.node_id,
        )

    def _partial_builtin_body(
        self,
        call_node: Call,
        span: SourceSpan,
        spec: PartialCallSpec,
        builtin: _BuiltinCall,
        receiver_symbol: SymbolId | None,
        capture_symbols: dict[int, SymbolId],
        param_symbols: tuple[SymbolId, ...],
    ) -> IrExpr:
        """Build the host operation a partial application of a built-in performs.

        A dotted call's receiver is captured in *receiver_symbol*.
        """
        loc = self._loc(span)
        written = (*call_node.args, *(named.value for named in call_node.named_args))
        symbols = {
            argument.node_id: param_symbols[slot]
            if isinstance(slot, int)
            else capture_symbols[argument.node_id]
            for argument, slot in zip(written, spec.arguments, strict=True)
        }
        if receiver_symbol is not None:
            symbols[cast(Expr, builtin.receiver).node_id] = receiver_symbol
        operands = self._call_operands(
            builtin.op, builtin.call, receiver=builtin.receiver, is_session=builtin.is_session
        )
        target = self._builtin_subject_type(builtin.op, call_node)

        def load(argument: CallArg) -> IrExpr:
            loaded = IrLoad(location=loc, symbol=symbols[argument.node_id])
            if target is None or argument is not operands.value:
                return loaded
            return self._coerce_ir(loaded, self._node_type(argument.node_id), target, loc)

        return self._lower_builtin_operands(
            builtin.op, operands.map(load), node_id=call_node.node_id, span=span
        )

    def _partial_value_body(
        self,
        call_node: Call,
        span: SourceSpan,
        spec: PartialCallSpec,
        callee_symbol: SymbolId,
        capture_symbols: dict[int, SymbolId],
        param_symbols: tuple[SymbolId, ...],
    ) -> IrExpr:
        callee_type = cast(FunctionType, self._node_type(call_node.callee.node_id))
        value_slots = self._partial_slot_loads(
            arguments=spec.arguments,
            target_types=callee_type.params,
            capture_symbols=capture_symbols,
            param_symbols=param_symbols,
            span=span,
        )
        arguments = tuple(cast(IrExpr, slot) for slot in value_slots)
        return self._lower_indirect_call_with_args(
            callee=IrLoad(location=self._loc(span), symbol=callee_symbol),
            span=span,
            arguments=arguments,
        )

    def _partial_constructor_body(
        self,
        call_node: Call,
        span: SourceSpan,
        spec: PartialCallSpec,
        capture_symbols: dict[int, SymbolId],
        param_symbols: tuple[SymbolId, ...],
    ) -> IrExpr:
        partial_type = cast(FunctionType, self._node_type(call_node.node_id))
        result_type = self._constructed_nominal(partial_type.result, call_node.callee.node_id)
        field_types = self._constructor_field_types(call_node.node_id)
        slots = self._partial_slot_loads(
            arguments=spec.arguments,
            target_types=tuple(field_types.values()),
            capture_symbols=capture_symbols,
            param_symbols=param_symbols,
            span=span,
        )
        arg_slots = {
            field_name: slot
            for field_name, slot in zip(field_types, slots, strict=True)
            if isinstance(slot, IrExpr)
        }
        return self._lower_constructor_from_slots(result_type, arg_slots, span, call_node.node_id)

    def _make_partial_closure(
        self,
        partial_type: FunctionType,
        span: SourceSpan,
        captures: tuple[IrCapture, ...],
        build_body: Callable[[tuple[SymbolId, ...]], IrExpr],
        *,
        evidence_count: int = 0,
        is_dispatcher: bool = False,
    ) -> IrMakeClosure:
        """Create a synthetic closure, optionally transparent as a dispatcher.

        Its first *evidence_count* parameters are evidence, ahead of *partial_type*'s; *build_body*
        receives every parameter's symbol, evidence first, and builds the body in the closure's
        own function, which owns any symbol it binds.
        """
        fn_id = self._alloc_fn()
        fn_sym = self._alloc_synthetic_sym(mutable=False, owner=fn_id)
        params = tuple(
            IrFunctionParam(
                symbol=self._alloc_synthetic_sym(mutable=False, owner=fn_id),
                default=None,
            )
            for _param in range(evidence_count + len(partial_type.params))
        )
        with self._function_body(fn_id):
            body = build_body(tuple(param.symbol for param in params))
        self._link.functions[fn_id] = FunctionDescriptor(
            function_id=fn_id,
            function_symbol=fn_sym,
            module_id=self._module_id,
            params=params,
            impl=IrFunctionBody(body=body, evidence_count=evidence_count),
            param_labels=tuple(runtime_label(param_type) for param_type in partial_type.params),
            result_label=runtime_label(partial_type.result),
            is_dispatcher=is_dispatcher,
        )
        return IrMakeClosure(location=self._loc(span), function_id=fn_id, captures=captures)

    def _lower_bound_method(self, node: FieldAccess, method: MethodDef) -> IrExpr:
        """Lower a selected method member as a receiver-capturing partial closure."""
        bound_type = cast(FunctionType, self._node_type(node.node_id))
        loc = self._loc(node.span)
        receiver_symbol = self._alloc_synthetic_sym(mutable=False)
        receiver_capture = IrCapture(symbol=receiver_symbol, by_cell=False)

        def build_body(param_symbols: tuple[SymbolId, ...]) -> IrExpr:
            receiver = IrLoad(location=loc, symbol=receiver_symbol)
            operands = tuple(IrLoad(location=loc, symbol=symbol) for symbol in param_symbols)
            if method.is_builtin:
                op = _BUILTIN_OPS[method.name]
                return self._lower_builtin_operands(
                    op,
                    self._method_operands(op, operands).with_receiver(
                        op, receiver, is_session=self._is_session_builtin_method(method)
                    ),
                    node_id=node.node_id,
                    span=node.span,
                )
            return self._lower_method_call_node(
                method, receiver, operands, evidence_node=node.node_id, span=node.span
            )

        receiver_bind = IrBind(
            location=loc, symbol=receiver_symbol, value=self.lower_expr(node.obj)
        )
        return self._closure_over_evidence(
            node.node_id,
            node.span,
            lambda binds, captures: IrBlock(
                location=loc,
                items=(
                    receiver_bind,
                    *binds,
                    self._make_partial_closure(
                        bound_type, node.span, (receiver_capture, *captures), build_body
                    ),
                ),
            ),
        )

    def _lower_partial_call(
        self,
        call_node: Call,
        spec: PartialCallSpec,
        span: SourceSpan,
    ) -> IrExpr:
        """Lower a partial application to a closure over its evaluated callee and arguments.

        The callee is a function value, or the receiver of a selected method; evaluation
        order is that callee, its evidence, then the written arguments.
        """
        partial_type = cast(FunctionType, self._node_type(call_node.node_id))
        loc = self._loc(span)
        method = (
            self._checked.method_selection_for(call_node.callee.node_id)
            if spec.callee_kind == "declared" and isinstance(call_node.callee, FieldAccess)
            else None
        )
        callee_items: list[IrExpr] = []
        argument_items: list[IrExpr] = []
        captures: list[IrCapture] = []
        capture_symbols: dict[int, SymbolId] = {}
        callee_symbol: SymbolId | None = None

        callee_expr: Expr | None = None
        builtin = self._builtin_call_of(call_node) if spec.callee_kind == "builtin" else None
        if spec.callee_kind == "value":
            callee_expr = call_node.callee
        elif builtin is not None:
            callee_expr = cast(Expr, builtin.receiver) if builtin.dotted else None
        elif method is not None:
            callee_expr = cast(FieldAccess, call_node.callee).obj
        if callee_expr is not None:
            callee_symbol = self._alloc_synthetic_sym(mutable=False)
            callee_items.append(
                IrBind(location=loc, symbol=callee_symbol, value=self.lower_expr(callee_expr))
            )
            captures.append(IrCapture(symbol=callee_symbol, by_cell=False))

        for arg in self._partial_written_non_holes(call_node):
            sym = self._alloc_synthetic_sym(mutable=False)
            capture_symbols[arg.node_id] = sym
            argument_items.append(IrBind(location=loc, symbol=sym, value=self.lower_expr(arg)))
            captures.append(IrCapture(symbol=sym, by_cell=False))

        def build_body(param_symbols: tuple[SymbolId, ...]) -> IrExpr:
            if builtin is not None:
                return self._partial_builtin_body(
                    call_node, span, spec, builtin, callee_symbol, capture_symbols, param_symbols
                )
            if spec.callee_kind == "declared":
                return self._partial_declared_body(
                    call_node, span, spec, capture_symbols, param_symbols, method, callee_symbol
                )
            if spec.callee_kind == "value":
                return self._partial_value_body(
                    call_node,
                    span,
                    spec,
                    cast(SymbolId, callee_symbol),
                    capture_symbols,
                    param_symbols,
                )
            return self._partial_constructor_body(
                call_node, span, spec, capture_symbols, param_symbols
            )

        return self._closure_over_evidence(
            call_node.node_id if method is None else call_node.callee.node_id,
            span,
            lambda binds, evidence_captures: IrBlock(
                location=loc,
                items=(
                    *callee_items,
                    *binds,
                    *argument_items,
                    self._make_partial_closure(
                        partial_type, span, (*captures, *evidence_captures), build_body
                    ),
                ),
            ),
        )

    # ------------------------------------------------------------------
    # Block helper
    # ------------------------------------------------------------------

    def _item_is_bottom(self, item: Item) -> bool:
        """Return whether a checked block item unconditionally exits."""
        if isinstance(item, (LetDecl, VarDecl, AssignStmt)):
            return isinstance(self._node_type(item.value.node_id), BottomType)
        return isinstance(self._node_type(item.node_id), BottomType)

    def _lower_block(
        self,
        items: tuple[Item, ...],
        span: SourceSpan,
        *,
        synthetic_main: bool = False,
    ) -> IrBlock:
        """Lower a ``Block``'s items to an ``IrBlock``.

        Items are normally lowered as **nested**, so their ``let``/``var``
        binders are private. The synthesized inline ``main`` is the one
        exception (*synthetic_main*): its direct body items are lowered
        top-level so the evaluator can report its final locals, and its final
        expression value is discarded after preserving its effects. Scope
        rejects static declarations in ordinary blocks, so every reachable item
        must lower to a runtime expression.
        """
        real: list[IrExpr] = []
        for item in items:
            real.append(cast(IrExpr, self.lower_item(item, top_level=synthetic_main)))
            if self._item_is_bottom(item):
                break
        if not real:
            real.append(IrConstUnit(location=self._loc(span)))
        else:
            last = items[-1]
            if (
                synthetic_main or isinstance(last, (LetDecl, VarDecl))
            ) and not self._item_is_bottom(last):
                real.append(IrConstUnit(location=self._loc(last.span)))
        return IrBlock(location=self._loc(span), items=tuple(real))

    # ------------------------------------------------------------------
    # Control-flow helpers
    # ------------------------------------------------------------------

    def _lower_if(
        self,
        branches: "tuple[IfBranch, ...]",
        span: "SourceSpan",
        result_type: Type,
    ) -> IrIf:
        """Lower an ``If`` AST node to ``IrIf``."""
        has_else = any(isinstance(br.cond, ElseSentinel) for br in branches)
        ir_branches: list[IrIfBranch] = []
        for branch in branches:
            if isinstance(branch.cond, ElseSentinel):
                ir_branches.append(
                    IrIfBranch(cond=None, body=self.lower_coerced(branch.body, result_type))
                )
            else:
                ir_branches.append(
                    IrIfBranch(
                        cond=self.lower_expr(branch.cond),
                        body=self.lower_coerced(branch.body, result_type),
                    )
                )
        return IrIf(
            location=self._loc(span),
            branches=tuple(ir_branches),
            has_else=has_else,
        )

    def _lower_try(
        self,
        body_expr: "Expr",
        handlers: "tuple[CatchClause, ...]",
        finalizer: "Expr | None",
        span: "SourceSpan",
    ) -> IrTry:
        return IrTry(
            location=self._loc(span),
            body=self.lower_expr(body_expr),
            handlers=tuple(self._lower_catch_clause(c) for c in handlers),
            finalizer=None if finalizer is None else self.lower_expr(finalizer),
        )

    def _lower_catch_clause(self, clause: "CatchClause") -> IrCatchHandler:
        # Determine nominal.  It carries the resolved exception's own
        # declaration identity (``decl_id`` — the reserved identity for a
        # built-in, or the declaring AST node for an entry or library
        # exception); the interpreter matches it and its descendants by
        # conformance at runtime. ``None`` is the catch-all: `_`/absent, or a
        # clause resolving to the built-in ``Exception`` root, reserved or
        # loaded (an identity check, never a spelling test).
        exc_type = clause.exc_type
        if exc_type is None or exc_type == "_":
            nominal: NominalId | None = None
        else:
            resolved = cast(
                ExceptionType,
                self._checked.type_env.resolve_selected_type_name(
                    clause.node_id, exc_type, span=clause.span
                ),
            )
            nominal = (
                None
                if self._type_table.is_builtin_exception_root(resolved.decl_id)
                else NominalId(resolved.decl_id)
            )

        # Allocate a SymbolId for the binding variable when present.
        # public=False: catch-clause binders are not top-level exported names.
        sym: SymbolId | None = None
        if clause.binding is not None:
            sym = self._alloc_sym(
                clause.node_id,
                name=clause.binding,
                mutable=False,
                public=False,
            )

        return IrCatchHandler(nominal=nominal, symbol=sym, body=self.lower_expr(clause.body))

    # ------------------------------------------------------------------
    # Compiled match-site decision helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _decision_binder_names(compiled: CompiledMatchSite) -> dict[int, str]:
        """Collect each DAG leaf binder once, keyed by its pattern node id."""
        names: dict[int, str] = {}
        visited: set[int] = set()

        def visit(decision: Decision) -> None:
            if id(decision) in visited:
                return
            visited.add(id(decision))
            if isinstance(decision, DecisionLeaf):
                for assignment in decision.binder_assignments:
                    names.setdefault(assignment.binder.node_id, assignment.binder.name)
            elif isinstance(decision, DecisionDecompose):
                visit(decision.child)
            else:
                # An exhaustive checked case never reaches a ``DecisionFail``.
                switch = cast(DecisionSwitch, decision)
                for branch in switch.keyed_children:
                    visit(branch.decision)
                if switch.default is not None:
                    visit(switch.default)

        visit(compiled.root)
        return names

    def _lower_case(
        self,
        case_node_id: int,
        subject_expr: "Expr",
        branches: "tuple[CaseBranch, ...]",
        span: "SourceSpan",
        result_type: Type,
    ) -> IrSequence:
        """Lower a case's actions through the shared decision traversal."""
        compiled = self._compiled_sites[case_node_id]
        binder_symbols = {
            node_id: self._alloc_sym(node_id, name=name, mutable=False, public=False)
            for node_id, name in self._decision_binder_names(compiled).items()
        }
        action_bodies: dict[int, IrExpr] = {}
        for action in compiled.source.actions:
            branch = branches[action.source_index]
            action_bodies[action.action_id] = self.lower_coerced(branch.body, result_type)

        location = self._loc(span)
        sequence, _ = self._lower_compiled_decision(
            compiled,
            self.lower_expr(subject_expr),
            location,
            binder_symbols,
            lambda decision: action_bodies[decision.action_id],
        )
        return sequence

    def _lower_compiled_decision(
        self,
        compiled: CompiledMatchSite,
        root_value: IrExpr,
        location: Location,
        binder_symbols: "Mapping[int, SymbolId]",
        leaf_tail: "Callable[[DecisionLeaf], IrExpr]",
    ) -> tuple[IrSequence, SymbolId]:
        """Lower a case decision through its occurrence DAG.

        Returns the lowered sequence together with the synthetic symbol holding
        the site's root value.
        """
        root_symbol = self._alloc_synthetic_sym(mutable=False)
        occurrence_symbols: dict[OccurrenceId, SymbolId] = {
            compiled.normalized.root.id: root_symbol
        }
        # Group each field occurrence under its (parent occurrence, constructor)
        # once. Both switches and irrefutable decompositions use this ledger to
        # materialize exactly their child's demanded fields.
        field_children_by_group: dict[tuple[OccurrenceId, Constructor], list[Occurrence]] = {}
        for occurrence in compiled.occurrences:
            provenance = occurrence.provenance
            if isinstance(provenance, FieldOccurrenceProvenance):
                field_children_by_group.setdefault(
                    (provenance.parent, provenance.constructor), []
                ).append(occurrence)
        decision_memo: dict[int, IrExpr] = {}

        def symbol_for_occurrence(identifier: OccurrenceId) -> SymbolId:
            symbol = occurrence_symbols.get(identifier)
            if symbol is None:
                symbol = self._alloc_synthetic_sym(mutable=False)
                occurrence_symbols[identifier] = symbol
            return symbol

        def case_key(constructor: Constructor) -> IrCaseKey:
            if isinstance(constructor, NominalConstructor):
                return IrNominalCaseKey(NominalId(constructor.record_type.decl_id))
            if isinstance(constructor, BoolConstructor):
                return IrLiteralCaseKey(IrLiteralKind.BOOL, constructor.value)
            return IrLiteralCaseKey(_LITERAL_CASE_KINDS[constructor.kind], constructor.value)

        def field_provenance(occurrence: Occurrence) -> FieldOccurrenceProvenance:
            """Return a field-group occurrence's provenance; only fields are grouped."""
            return cast(FieldOccurrenceProvenance, occurrence.provenance)

        def field_index(occurrence: Occurrence) -> int:
            """Return one ledger field's declaration index."""
            return field_provenance(occurrence).field_index

        def demanded_children(
            parent: OccurrenceId,
            constructor: NominalConstructor,
            demanded: tuple[OccurrenceId, ...],
        ) -> tuple[Occurrence, ...]:
            """Return demanded child occurrences in stable declaration order."""
            children = field_children_by_group.get((parent, constructor), ())
            return tuple(
                child for child in sorted(children, key=field_index) if child.id in demanded
            )

        def projection_bindings(
            parent: OccurrenceId,
            constructor: NominalConstructor,
            demanded: tuple[OccurrenceId, ...],
        ) -> tuple[IrBind, ...]:
            """Project demanded nominal fields into their occurrence symbols."""
            nominal = NominalId(constructor.record_type.decl_id)
            return tuple(
                IrBind(
                    location,
                    symbol_for_occurrence(occurrence.id),
                    IrField(
                        location,
                        IrLoad(location, symbol_for_occurrence(parent)),
                        nominal,
                        field_provenance(occurrence).field_name,
                    ),
                )
                for occurrence in demanded_children(parent, constructor, demanded)
            )

        def lower_decision(decision: Decision) -> IrExpr:
            cached = decision_memo.get(id(decision))
            if cached is not None:
                return cached
            if isinstance(decision, DecisionLeaf):
                bindings = tuple(
                    IrBind(
                        location,
                        binder_symbols[assignment.binder.node_id],
                        IrLoad(location, symbol_for_occurrence(assignment.occurrence)),
                    )
                    for assignment in decision.binder_assignments
                )
                tail = leaf_tail(decision)
                lowered_leaf = IrSequence(location, (*bindings, tail)) if bindings else tail
                decision_memo[id(decision)] = lowered_leaf
                return lowered_leaf

            if isinstance(decision, DecisionDecompose):
                bindings = projection_bindings(
                    decision.occurrence.id,
                    decision.constructor,
                    decision.demanded_occurrences,
                )
                decomposition_child = lower_decision(decision.child)
                lowered_decomposition: IrExpr = (
                    IrSequence(location, (*bindings, decomposition_child))
                    if bindings
                    else decomposition_child
                )
                decision_memo[id(decision)] = lowered_decomposition
                return lowered_decomposition

            # An exhaustive checked case never reaches a ``DecisionFail``.
            switch = cast(DecisionSwitch, decision)
            arms: list[IrCaseArm] = []
            for decision_branch in switch.keyed_children:
                constructor = decision_branch.constructor
                branch_child = decision_branch.decision
                if isinstance(constructor, NominalConstructor):
                    field_bindings = tuple(
                        (
                            field_provenance(occurrence).field_name,
                            symbol_for_occurrence(occurrence.id),
                        )
                        for occurrence in demanded_children(
                            switch.occurrence.id,
                            constructor,
                            branch_child.free_occurrences,
                        )
                    )
                else:
                    field_bindings = ()
                arms.append(
                    IrCaseArm(
                        case_key(constructor),
                        field_bindings,
                        lower_decision(branch_child),
                    )
                )
            default = lower_decision(switch.default) if switch.default is not None else None
            lowered_switch = IrCase(
                location,
                IrLoad(location, symbol_for_occurrence(switch.occurrence.id)),
                tuple(arms),
                default,
            )
            decision_memo[id(decision)] = lowered_switch
            return lowered_switch

        decision = lower_decision(compiled.root)
        return IrSequence(
            location,
            (
                IrBind(location, root_symbol, root_value),
                decision,
            ),
        ), root_symbol

    # ------------------------------------------------------------------
    # Ask/ask-request lowering
    # ------------------------------------------------------------------

    @staticmethod
    def _reads_ambient_default(op: _BuiltinOp, operands: _BuiltinOperands[Expr]) -> bool:
        """Whether *op* reads an ambient default for an operand left unwritten.

        Such a default is an omitted parameter's, evaluated after every written argument. The
        defaults, by the slot they stand in for:

        - ``env``: ``std/env::environ`` (:meth:`_default_environ_operand`), also read by the
          ``IrSessionDefault`` of an ask naming neither agent nor session;
        - ``parse_error_retries``: ``std/config::parse-error-retries``
          (:meth:`_default_parse_error_retries_operand`);
        - ``agent``: ``std/config::agent``, read by ``ask-request`` and, through that
          ``IrSessionDefault``, by an agent-less ask;
        - ``timeout``: ``std/config::timeout`` (:meth:`_default_exec_operands`);
        - ``sandbox``: the evaluator's fallback (``_sandbox_operand`` in ``eval/effects.py``).

        An ``ask`` on a session reads only the retries: the session fixes its environment and
        sandbox when it opens.
        """
        match op:
            case BuiltinKind.EXEC | BuiltinKind.SHELL:
                return operands.env is None or operands.timeout is None
            case BuiltinKind.ASK if operands.session is not None:
                return operands.parse_error_retries is None
            case BuiltinKind.ASK:
                return None in (
                    operands.agent,
                    operands.env,
                    operands.sandbox,
                    operands.parse_error_retries,
                )
            case BuiltinKind.ASK_REQUEST:
                return None in (operands.agent, operands.sandbox, operands.parse_error_retries)
            case BuiltinStaticKind.SESSION_OPEN:
                return operands.env is None or operands.sandbox is None
            case _:
                return False

    def _default_parse_error_retries_operand(self, loc: Location) -> IrExpr:
        """Read ``std/config::parse-error-retries`` per call."""
        return IrBuiltinLoad(
            location=loc, key=builtin_var_key(STD_CONFIG_ID, (), "parse-error-retries")
        )

    def _default_environ_operand(self, loc: Location) -> IrExpr:
        """Read the ambient environment, or empty when ``std/env`` isn't loaded."""
        return (
            IrBuiltinLoad(location=loc, key=builtin_var_key(STD_ENV_ID, (), "environ"))
            if self._has_std_env
            else IrMakeDict(location=loc, entries=())
        )

    def _lower_ask_operands(
        self,
        *,
        node_id: int,
        span: SourceSpan,
        prompt: IrExpr,
        is_request: bool,
        agent: IrExpr | None,
        session: IrExpr | None,
        sandbox: IrExpr | None,
        env: IrExpr | None,
        parse_error_retries: IrExpr | None,
        format: IrExpr | None,
        strict_json: IrExpr | None,
    ) -> IrExpr:
        """Build an ask operation from already-lowered direct or closure operands."""
        loc = self._loc(span)
        descriptor, format_operand, strict_json = self._output_operands(
            node_id, format, strict_json, span
        )

        def selected_env() -> IrExpr:
            return env or self._default_environ_operand(loc)

        retries = parse_error_retries or self._default_parse_error_retries_operand(loc)

        if is_request:
            selected_agent = agent or IrBuiltinLoad(
                location=loc,
                key=builtin_var_key(STD_CONFIG_ID, (), "agent"),
            )
            return IrAskRequest(
                location=loc,
                agent=selected_agent,
                prompt=prompt,
                descriptor=descriptor,
                format=format_operand,
                strict_json=strict_json,
                parse_error_retries=retries,
                sandbox=sandbox,
            )
        if session is not None:
            # Session asks carry no per-call sandbox operand: the session's
            # mode is fixed at open, not chosen per ask.
            return IrSessionAsk(
                location=loc,
                session=session,
                prompt=prompt,
                descriptor=descriptor,
                format=format_operand,
                strict_json=strict_json,
                parse_error_retries=retries,
            )
        return IrAsk(
            location=loc,
            agent=cast(IrExpr, agent),
            prompt=prompt,
            descriptor=descriptor,
            format=format_operand,
            strict_json=strict_json,
            parse_error_retries=retries,
            sandbox=sandbox,
            env=selected_env(),
        )

    # ------------------------------------------------------------------
    # Exec lowering
    # ------------------------------------------------------------------

    def _default_exec_operands(self, loc: Location) -> tuple[IrExpr, IrExpr, IrExpr, IrExpr]:
        """Build the ambient ``exec``/``shell`` environment, cwd, timeout, and sandbox defaults."""
        env = self._default_environ_operand(loc)
        option_none = self._link.builtin_nominals.resolve_standard_member("Option", "None")
        cwd = IrMakeRecord(location=loc, nominal=option_none, fields=())
        timeout = IrBuiltinLoad(
            location=loc,
            key=builtin_var_key(STD_CONFIG_ID, (), "timeout"),
        )
        sandbox = IrMakeRecord(location=loc, nominal=option_none, fields=())
        return env, cwd, timeout, sandbox

    def _lower_exec_operands(
        self,
        *,
        node_id: int,
        span: SourceSpan,
        command: IrExpr,
        env: IrExpr,
        cwd: IrExpr,
        timeout: IrExpr,
        sandbox: IrExpr,
        parse_error_retries: IrExpr,
        format: IrExpr | None,
        strict_json: IrExpr | None,
    ) -> IrExec:
        """Build an exec operation from already-lowered direct or closure operands."""
        descriptor, format_operand, strict_json = self._output_operands(
            node_id, format, strict_json, span
        )
        return IrExec(
            location=self._loc(span),
            command=command,
            env=env,
            cwd=cwd,
            timeout=timeout,
            descriptor=descriptor,
            format=format_operand,
            strict_json=strict_json,
            parse_error_retries=parse_error_retries,
            sandbox=sandbox,
        )

    # ------------------------------------------------------------------
    # Constructor field defaults
    # ------------------------------------------------------------------

    def _lower_field_defaults(self, decl_node_id: int, fields: "tuple[Param, ...]") -> None:
        """Lower and publish one record/exception/variant's field defaults.

        Mirrors ``_lower_declared_params``'s per-parameter default lowering:
        each default is coerced to its own field's declared type (read off
        the shared ``TypeTable``, so a generic declaration's template field
        type carries its own type variables unresolved, exactly as the
        checker rigidified them for its assignability check). Each default is
        lowered by :meth:`lower_constant`, so constructions omitting a field
        never share a mutable value held by a constant its default names.
        Skipped when no field of *fields* declares a default.
        """
        if not any(fd.default is not None for fd in fields):
            return
        typedef = self._type_table.get_by_id(decl_node_id)
        assert typedef is not None, f"compiler bug: no TypeDef for declaration {decl_node_id!r}"
        field_types = dict(typedef.fields)
        defaults = tuple(
            self.lower_constant(fd.default, field_types[fd.name])
            if fd.default is not None
            else None
            for fd in fields
        )
        nominal = NominalId(decl_node_id)
        self._link.field_defaults[nominal] = defaults
        self.field_defaults[nominal] = defaults

    # ------------------------------------------------------------------
    # Item lowering
    # ------------------------------------------------------------------

    def lower_item(self, item: Item, *, top_level: bool) -> IrExpr | None:
        """Lower a block item.

        Returns an ``IrExpr`` for nodes with runtime action, or ``None`` for
        purely compile-time declarations (type definitions, function defs, etc.)
        that have no IR representation.

        Module-initializer construction filters out the ``None`` values;
        ordinary blocks reject static declarations before lowering.

        Parameters
        ----------
        top_level:
            When ``True``, ``let``/``var`` binders are allocated with
            ``public=True`` so they appear in ``_collect_results``.  When
            ``False``, binders are allocated with ``public=False``
            — they live in the flat per-invocation frame but are not exported.
            The module-initializer driver and the synthesized ``main`` pass
            ``True``; all other block bodies pass ``False``.
        """
        match item:
            # ----------------------------------------------------------
            # Binders
            # ----------------------------------------------------------
            case (
                LetDecl(name="_", value=rhs, span=span, node_id=nid)
                | VarDecl(name="_", value=rhs, span=span, node_id=nid)
            ):
                # Nothing is bound, so avoid allocating a symbol while still
                # evaluating the initializer, and its coercion to an annotated
                # type, for their effects.
                location = self._loc(span)
                annotated = self._checked.type_env.get_binding_type(nid)
                value = (
                    self.lower_expr(rhs)
                    if annotated is None
                    else self.lower_coerced(rhs, annotated)
                )
                return IrSequence(location=location, items=(value, IrConstUnit(location)))

            case LetDecl(
                name=name,
                value=rhs,
                span=span,
                node_id=nid,
                scope_path=scope_path,
            ):
                return self._lower_named_binding(
                    decl_node_id=nid,
                    name=scoped_public_name(scope_path, name),
                    rhs=rhs,
                    span=span,
                    binding_type=self._binding_type(nid),
                    mutable=False,
                    public=top_level,
                )

            case VarDecl(name=name, value=rhs, span=span, node_id=nid, scope_path=scope_path):
                return self._lower_named_binding(
                    decl_node_id=nid,
                    name=scoped_public_name(scope_path, name),
                    rhs=rhs,
                    span=span,
                    binding_type=self._binding_type(nid),
                    mutable=True,
                    public=top_level,
                )

            case AssignStmt(target=target, value=rhs, span=span, node_id=nid):
                return self._lower_assign(target, rhs, span, nid)

            # ----------------------------------------------------------
            # Declarations with no runtime action
            # ----------------------------------------------------------
            case FuncDef() as funcdef:
                if funcdef.is_builtin:
                    return None
                if funcdef.is_extern:
                    return self._lower_extern_funcdef(funcdef)
                return self._lower_funcdef(funcdef)

            case RecordDef(fields=fields, node_id=nid):
                self._lower_field_defaults(nid, fields)
                return None

            case ExceptionDef(fields=fields, node_id=nid):
                self._lower_field_defaults(nid, fields)
                return None

            case EnumDef(members=members):
                for member in members:
                    if isinstance(member, VariantDef):
                        self._lower_field_defaults(member.node_id, member.fields)
                return None

            case InstanceDef() | InstanceValueDef():
                return self._lower_instance(item)

            case (
                TypeAlias()
                | ImportDecl()
                | ExportDecl()
                | UseDecl()
                | InfixDecl()
                | BuiltinVarDecl()
                | ScopeRegion()
                | TraitDef()
            ):
                # Trait dispatchers are emitted separately by lower_initializers.
                return None

            # ----------------------------------------------------------
            # Expression items — lower as expr
            # ----------------------------------------------------------
            case _:
                return self.lower_expr(item)

    def _lower_assign(
        self,
        target: AssignTarget,
        rhs: Expr,
        span: SourceSpan,
        assign_node_id: int,
    ) -> "IrAssign | IrFieldSet | IrIndexSet | IrBuiltinStore":
        """Lower an assignment statement to a binding, index, field, or builtin-var store."""
        if isinstance(target, FieldTarget):
            receiver_type = cast(RecordType, self._node_type(target.obj.node_id))
            return IrFieldSet(
                location=self._loc(span),
                value=self.lower_expr(target.obj),
                nominal=NominalId(receiver_type.decl_id),
                field=target.field,
                new=self.lower_coerced(rhs, self._node_type(target.node_id)),
            )

        if isinstance(target, IndexTarget):
            # An IndexTarget has no binding of its own -- under reference
            # semantics an indexed assignment needs no root symbol or Cell,
            # only a container reference. Lower the target's object
            # expression generically (an IrLoad for a bare root, an IrIndex
            # for a nested one), so `m["a"]["b"] := v` falls out for free
            # because IrIndex returns the inner container by reference.
            container_type = self._node_type(target.obj.node_id)
            kind = self._mutable_kind_for_container(container_type)
            slot_type = self._node_type(target.node_id)
            ir_val = self.lower_coerced(rhs, slot_type)
            return IrIndexSet(
                location=self._loc(span),
                container=self.lower_expr(target.obj),
                kind=kind,
                index=self.lower_coerced(target.index, self._index_expected_type(container_type)),
                value=ir_val,
            )

        ref = cast(BindingRef, self._checked.binding_for(assign_node_id))

        if ref.kind is BinderKind.builtin_var_binding:
            # A ``builtin var`` assignment stores by defining module, scope path,
            # and name; it has no symbol. Root ``std/config`` stores additionally
            # apply their engine effects.
            slot_type = self._binding_type(ref.decl_node_id)
            return IrBuiltinStore(
                location=self._loc(span),
                key=builtin_var_key(ref.module_id, ref.scope_path, ref.name),
                value=self.lower_coerced(rhs, slot_type),
            )

        sym = self._sym_for_decl(ref.decl_node_id)
        slot_type = self._binding_type(ref.decl_node_id)
        ir_val = self.lower_coerced(rhs, slot_type)
        return IrAssign(
            location=self._loc(span),
            symbol=sym,
            value=ir_val,
        )

    def _index_expected_type(self, container_type: Type) -> Type:
        """Return the type an index expression must coerce to for *container_type*.

        A dict index coerces to the dict's key type (e.g. an ``int`` index
        into ``dict[decimal, V]``); an array or text index is always ``int``.
        """
        return container_type.key if isinstance(container_type, DictType) else IntType()

    def _kind_for_container(self, t: Type) -> IndexKind:
        if isinstance(t, ArrayType):
            return IndexKind.ARRAY
        if isinstance(t, DictType):
            return IndexKind.DICT
        return IndexKind.TEXT

    def _mutable_kind_for_container(self, t: Type) -> MutableIndexKind:
        """Return MutableIndexKind for an ``IrIndexSet`` target's container type.

        Text is immutable, so a checked program's index-assignment target is
        always an array or a dict.
        """
        return IndexKind.ARRAY if isinstance(t, ArrayType) else IndexKind.DICT

    # ------------------------------------------------------------------
    # Top-level entry point
    # ------------------------------------------------------------------

    def prealloc_static_symbols(self, body: Block) -> None:
        """Pre-allocate runtime symbols for every static module declaration.

        Function bodies lower before ordinary module initializers. Allocating
        static ``let``/``var`` symbols in the same phase lets their references
        lower as module-frame loads, while initialization follows the function
        closures in dependency order (``_initializer_order``). Parameters allocate their descriptors
        while the remaining static declarations are lowered.
        """
        for item in static_items(body.items):
            if isinstance(item, FuncDef) and not item.is_builtin:
                self._prealloc_funcdef(item)
            elif isinstance(item, TraitDef):
                for member in item.members:
                    self._prealloc_funcdef(member, trait_member=True)
            elif isinstance(item, InstanceDeclaration):
                self._prealloc_instance(item)
            elif isinstance(item, VarDecl) and item.name != "_":
                self._alloc_sym(
                    item.node_id,
                    name=scoped_public_name(item.scope_path, item.name),
                    mutable=True,
                )
            elif isinstance(item, LetDecl) and item.name != "_":
                self._alloc_sym(
                    item.node_id,
                    name=scoped_public_name(item.scope_path, item.name),
                    mutable=False,
                )

    def lower_initializers(
        self,
        body: Block,
    ) -> tuple[IrExpr, ...]:
        """Lower one module body and publish its initializer origins.

        This is the single walk that decides which items become initializers
        and in what order, shared by every module of a program; it publishes
        the source item behind every emitted initializer for REPL promotion.
        A scope region is transparent here exactly as it is to
        ``static_items``: each of its members gets its own source index, the
        same as a root item, so a region is not one promotable declaration
        group — a binder inside a region completes and promotes independently
        of its siblings. Static ``let``/``var`` initializers and parameter
        declarations are handled in every module.
        """
        function_initializers: list[IrExpr] = []
        function_origins: list[InitializerOrigin] = []
        other_initializers: list[IrExpr] = []
        other_origins: list[InitializerOrigin] = []
        other_items: list[Item] = []
        for source_index, member in enumerate(static_items(body.items)):
            self._source_index = source_index
            if isinstance(member, TraitDef):
                # Each dispatcher must be a root binding so the evaluator preinstalls it.
                dispatchers = self._lower_trait_dispatchers(member)
                origin = InitializerOrigin(source_index=source_index, is_function=True)
                function_initializers.extend(dispatchers)
                function_origins.extend([origin] * len(dispatchers))
                continue
            is_function = (isinstance(member, FuncDef) and not member.is_builtin) or (
                isinstance(member, InstanceDeclaration)
                and self._instance_is_function(member.node_id)
            )
            ir = self.lower_item(member, top_level=True)
            if ir is None:
                continue
            origin = InitializerOrigin(source_index=source_index, is_function=is_function)
            if is_function:
                function_initializers.append(ir)
                function_origins.append(origin)
            else:
                other_initializers.append(ir)
                other_origins.append(origin)
                other_items.append(member)

        order = self._initializer_order(other_items)
        initializers, origins = self._with_shared_instances(
            [other_items[index] for index in order],
            [other_initializers[index] for index in order],
            [other_origins[index] for index in order],
        )
        self._link.initializer_origins[self._module_id] = tuple((*function_origins, *origins))
        return (*function_initializers, *initializers)

    def _with_shared_instances(
        self,
        items: list[Item],
        initializers: list[IrExpr],
        origins: list[InitializerOrigin],
    ) -> tuple[list[IrExpr], list[InitializerOrigin]]:
        """Add the statics of the shared instance terms to the ordered non-function initializers.

        Building a term reads its construction closure (:meth:`_construction_closure`: the
        instances it names, transitively the instances their supertrait evidence and called
        instance functions use, and the ``let`` s read), so the static goes after the last of
        those declared in this module, or first if there is none. It also goes after every
        static it loads: those of its sub-terms, and those the instance functions in the closure
        load when they build (``_static_loads``). Such loads are of strictly lower traits, so
        they never cycle.
        A static takes the origin of its dependency anchor, or of the item that first needed it
        if unanchored. No static may be created after this runs.
        """
        self._frozen_statics = True
        if not self._shared_instances:
            return initializers, origins
        slots = {item.node_id: slot for slot, item in enumerate(items)}
        order = {key: index for index, key in enumerate(self._shared_instances)}
        deps: dict[int, set[int]] = {}
        anchors: dict[int, int] = {}
        for key, shared in self._shared_instances.items():
            closure = self._construction_closure(shared.term)
            loads = {self._instance_key(sub) for sub in instance_terms(shared.term.args)}
            loads.intersection_update(self._shared_instances)
            for decl in closure:
                if (fn_id := self._link.fn_node_to_id.get(decl)) is not None:
                    loads.update(self._static_loads.get(fn_id, ()))
            deps[key] = loads - {key}
            anchors[key] = max((slots[read] for read in closure if read in slots), default=-1)
        statics: dict[int, list[_SharedInstance]] = {}
        placed: dict[int, int] = {}
        for key in toposort(self._shared_instances, deps, key=order.__getitem__):
            placed[key] = max([anchors[key], *(placed[dep] for dep in deps[key])])
            statics.setdefault(placed[key], []).append(self._shared_instances[key])
        merged: list[IrExpr] = []
        merged_origins: list[InitializerOrigin] = []
        for anchor in range(-1, len(items)):
            if anchor >= 0:
                merged.append(initializers[anchor])
                merged_origins.append(origins[anchor])
            for shared in statics.get(anchor, ()):
                merged.append(
                    IrBind(location=shared.build.location, symbol=shared.symbol, value=shared.build)
                )
                source_index = origins[anchor].source_index if anchor >= 0 else shared.source_index
                merged_origins.append(
                    InitializerOrigin(source_index=source_index, is_function=False)
                )
        return merged, merged_origins

    def _initializer_order(self, items: Sequence[Item]) -> list[int]:
        """Order non-function initializers so a binding precedes every reader of it.

        A module constant may name another constant of its own module in either
        source direction, so a binding or instance-value initializer runs once the
        bindings and instances it reads at initialization have, whether it spells them or
        they are the implicitly resolved instances its occurrences evaluate; a block
        instance likewise follows the instances that supply its supertrait evidence. The
        bodies of the lambdas it holds and of a block instance's members are read only
        when called, so they add no edge. Constant initializers have no effects to reorder;
        anything else (an engine-setting write, a statement) keeps its position relative
        to its own kind through an edge onto the previous such item. Ties break
        on source position, so an independent item never moves.

        The graph is acyclic: a module whose root bindings and instance values may name
        each other has already had a cycle among them rejected as non-constant, and
        elsewhere a name must be declared before it is read.
        """
        positions = {
            item.node_id: index
            for index, item in enumerate(items)
            if isinstance(item, (LetDecl, VarDecl, InstanceDeclaration))
        }
        deps: dict[int, set[int]] = {}
        previous_statement: int | None = None
        for index, item in enumerate(items):
            depends: set[int] = set()
            if isinstance(item, (LetDecl, VarDecl)):
                reads = self._binding_references.initialization_reads(item.value)
            elif isinstance(item, InstanceDeclaration):
                reads = self._binding_references.instance_reads(item.node_id)
            else:
                reads = frozenset()
                if previous_statement is not None:
                    depends.add(previous_statement)
                previous_statement = index
            depends.update(
                positions[decl_node_id] for decl_node_id in reads if decl_node_id in positions
            )
            deps[index] = depends
        return toposort(range(len(items)), deps, key=lambda index: index)

    @cached_property
    def _deferred_member_evidence(self) -> dict[int, frozenset[int]]:
        return deferred_member_evidence(self._checked)

    @cached_property
    def _binding_references(self) -> ModuleBindingReferences:
        """This module's static bindings, resolved lazily for initializer ordering."""
        return initialization_bindings(self._checked, self._deferred_member_evidence)
