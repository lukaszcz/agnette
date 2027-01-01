"""Top-level program descriptor for the AgL typeless execution IR.

``ExecutableProgram`` is the root data structure emitted by the lowering/
linking phase and consumed by the IR evaluator.  It carries no checker
``Type``, ``TypeEnvironment``, ``FunctionSignature``, ``CastSpec``, type
expression, or ``node_types``/``binding_types`` table.

All descriptors are immutable frozen dataclasses.  The dict fields on
``ExecutableProgram`` are populated by the linker before any evaluator sees the
program; they are treated as immutable after construction even though the Python
``dict`` type is technically mutable.  Do not mutate these tables at runtime.

The descriptor keeps the runtime program tables used by lowering, linking,
and evaluation.
"""

from __future__ import annotations

import enum
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS, BuiltinNominals
from agnette.agl.ir.builtin_vars import BuiltinVarKey
from agnette.agl.ir.contracts import ExceptionFieldEncode, ParamDecoder, TypeDescriptor
from agnette.agl.ir.ids import DescriptorId, FunctionId, NominalId, SourceId, SymbolId
from agnette.agl.ir.nodes import (
    IrBind,
    IrExpr,
    IrFunctionParam,
    IrMakeClosure,
    IrParseDefinition,
)
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey, StaticBindingKey
from agnette.agl.ir.type_terms import DescriptorTemplate, NominalFacts, NominalShape, TypeTerm
from agnette.agl.modules.ids import ModuleId, spell_scope_path
from agnette.agl.zones import ParamZone

__all__ = [
    "ExecutableModule",
    "DescriptorTables",
    "ExecutableProgram",
    "ExternFunctionBody",
    "EvidenceCallable",
    "FunctionDescriptor",
    "FunctionImpl",
    "IrFunctionBody",
    "IrProgramParam",
    "NominalDescriptor",
    "NominalKind",
    "SourceFile",
    "SymbolDescriptor",
    "ValueDescriptors",
    "VariantDescriptor",
    "installed_function",
    "nominal_conforms",
]


# ---------------------------------------------------------------------------
# Nominal kind
# ---------------------------------------------------------------------------


class NominalKind(enum.Enum):
    """Discriminates between nominal type families."""

    RECORD = "record"
    ENUM = "enum"
    EXCEPTION = "exception"


# ---------------------------------------------------------------------------
# Descriptors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SymbolDescriptor:
    """Descriptor for a named binding (let/var/function parameter).

    ``symbol_id`` — the linker-allocated identity handle.
    ``mutable``   — ``True`` for ``var`` bindings, ``False`` for ``let``/parameters.
    ``public_name`` — the user-facing name (for error messages / debug);
                      ``None`` for synthesised lowering-internal symbols.
    ``owner``     — the module or function that declares this symbol.
    ``synthetic`` — whether lowering allocated this symbol without a source binding.
    """

    symbol_id: SymbolId
    mutable: bool
    public_name: str | None
    owner: ModuleId | FunctionId
    synthetic: bool = False


@dataclass(frozen=True, slots=True)
class VariantDescriptor:
    """Descriptor for one enum variant.

    ``name``      — the variant name.
    ``fields``    — declared field names in declaration order (names only; no
                    checker ``Type`` objects — the IR is typeless).
    ``field_json_names`` — each field's effective JSON name (``@json-name`` ??
                    ``@name`` ?? declared), parallel to ``fields`` — the SAME
                    tag :class:`FieldEncode`/:class:`FieldDecode` carry for
                    it; ``len`` matches ``fields``. Also carried by the
                    member's own ``NominalDescriptor`` in ``program.nominals``.
    ``member``    — nominal identity of the member record declaration.
    ``json_name`` — the member's effective JSON ``$case`` tag (``@json-name``
                    ?? ``@name`` ?? ``name``), the SAME tag a typed
                    ``EnumEncode``/``EnumDecode`` selects for it.
    """

    name: str
    fields: tuple[str, ...]
    member: NominalId
    json_name: str
    field_json_names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NominalDescriptor:
    """Descriptor for a named nominal type (record, enum, or exception).

    ``nominal``      — the ``NominalId`` key for this descriptor: an opaque
                       handle carrying no spelling or module of its own (see
                       ``ir.ids.NominalId``).
    ``module_id``    — the module that declares this nominal.
    ``scope_path``   — the declaration's scope path within its module.
    ``declared_name``— the bare name the declaration was written under (no
                       scope prefix).
    ``display_name`` — the scoped source spelling, DERIVED from ``scope_path``
                       and ``declared_name`` rather than stored, so a
                       descriptor can never contradict its own path; used for
                       diagnostics and rendering.
    ``kind``         — RECORD, ENUM, or EXCEPTION.
    ``fields``       — declared field names in declaration order (names only;
                       used for RECORD and EXCEPTION; ``()`` for ENUM which
                       stores fields per-variant in ``variants``).
    ``field_json_names`` — each field's effective JSON name (``@json-name``
                       ?? ``@name`` ?? declared), parallel to ``fields`` —
                       the SAME tag :class:`FieldEncode`/:class:`FieldDecode`
                       carry for it. Used for RECORD and EXCEPTION; ``()``
                       for ENUM.
    ``mutable_fields`` — names of the ``var`` fields a RECORD declares (a
                       subset of ``fields``); always empty for ENUM and
                       EXCEPTION, neither of which admits a mutable field.
    ``variants``     — for ENUM: ordered tuple of ``VariantDescriptor`` objects
                       (one per variant, in declaration order).  ``()`` for
                       RECORD and EXCEPTION.
    ``positional_fields`` — fields a constructor call binds positionally (see
                       ``semantics.arguments.positional_field_names``), in
                       field order. Used for RECORD and EXCEPTION; ``()`` for
                       ENUM and for a fieldless RECORD/EXCEPTION.
    ``field_defaults`` — each field's lowered default expression, strictly
                       paired with ``fields`` (``None`` for a required
                       field); the constructor counterpart of
                       ``IrFunctionParam.default``. A construction site may
                       leave it ``()``, which ``__post_init__`` normalizes to
                       an all-``None`` tuple sized to ``fields`` — the common
                       case for a declaration with no defaulted fields, and
                       the whole case for ENUM (``fields`` itself is always
                       ``()`` there). ``IrMakeRecord``/``IrMakeException``
                       fill an omitted field with ``UseDefault(index)``,
                       which the evaluator resolves against this tuple.
    ``bears_name_path`` — whether this identity is the one its
                       ``(module_id, scope_path, declared_name)`` path
                       currently resolves to, per the type table's name
                       index. A superseded declaration, and a declaration
                       from an unpromoted REPL entry, both remain in
                       ``ExecutableProgram.nominals`` (it is derived from
                       every declaration the type table retains, not just
                       the live ones) with this ``False`` — metadata about
                       the identity's current standing, not part of its
                       shape, so it is excluded from equality/hashing
                       (``compare=False``) the same way ``TypeDef.is_builtin``
                       is: two snapshots of the same identity taken before
                       and after a later redeclaration must still compare
                       equal.
    ``base``         — for EXCEPTION, the parent's ``NominalId`` (the
                       ``extends`` target), or ``None`` for a hierarchy root;
                       always ``None`` for RECORD and ENUM. The runtime mirror
                       of ``TypeTable.ancestor_defs``, walked by
                       :func:`nominal_conforms`.

    ``is_trait``     — a RECORD descriptor of a trait: ``fields`` are the hidden
                       supertrait evidence slots then the members. The evaluator
                       builds a ``TraitValue`` rather than a ``RecordValue`` from it
                       (``IrMakeRecord``, a constructor value), and the boundary
                       gives it an opaque handle class instead of a record class.

    Safe defaults for ``fields`` and ``variants`` are ``()`` so construction sites
    can omit them when the descriptor does not need nominal details.
    """

    nominal: NominalId
    module_id: ModuleId
    scope_path: tuple[str, ...]
    declared_name: str
    kind: NominalKind
    fields: tuple[str, ...] = ()
    field_json_names: tuple[str, ...] = ()
    variants: tuple[VariantDescriptor, ...] = ()
    mutable_fields: frozenset[str] = frozenset()
    positional_fields: tuple[str, ...] = ()
    field_defaults: "tuple[IrExpr | None, ...]" = ()
    bears_name_path: bool = field(default=True, compare=False)
    base: NominalId | None = None
    is_trait: bool = False

    def __post_init__(self) -> None:
        """Normalize an omitted ``field_defaults`` into an all-``None`` tuple sized to ``fields``.

        Mirrors ``TypeDef.field_has_default``'s normalization: a construction
        site that declares no defaulted field, or knows nothing about
        defaults at all (every builtin/reserved/generic-template site but
        the two record/exception builders), may simply leave
        ``field_defaults`` at its default ``()``.
        """
        if not self.field_defaults and self.fields:
            object.__setattr__(self, "field_defaults", (None,) * len(self.fields))

    @property
    def display_name(self) -> str:
        """The scoped source spelling this declaration was written under."""
        return spell_scope_path((*self.scope_path, self.declared_name))


def nominal_conforms(
    nominals: Mapping[NominalId, NominalDescriptor],
    nominal: NominalId,
    accepted: Collection[NominalId],
) -> bool:
    """Return whether *nominal* is in *accepted*, or reaches one through ``base`` links.

    Record and enum descriptors have no base, so this is exact membership for them.
    """
    current: NominalId | None = nominal
    while current is not None:
        if current in accepted:
            return True
        current = nominals[current].base
    return False


# ---------------------------------------------------------------------------
# Source file
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceFile:
    """A normalised source file record.

    ``display_name``    — human-readable file name for error messages.
    ``normalized_text`` — the normalised UTF-8 source text (LF line endings).
    ``is_standard_library`` — whether the file is a ``std`` module; runtime error
    locations skip such frames (:meth:`IrInterpreter._eval`).
    """

    display_name: str
    normalized_text: str
    is_standard_library: bool = False


@dataclass(frozen=True, slots=True)
class IrFunctionBody:
    """Ordinary function implementation: an AgL expression evaluated per call.

    ``evidence_count`` is the number of leading ``FunctionDescriptor.params`` that take
    constraint evidence (type descriptors); a direct call supplies them as its leading
    operands, and ``UseDefault.param_index`` counts only the parameters after them. No
    function value takes evidence: the value of an occurrence is a synthetic closure that
    captured it. The function's own module-level closure serves direct calls only: no
    ``IrLoad`` reads its symbol.
    """

    body: IrExpr
    evidence_count: int = 0


@dataclass(frozen=True, slots=True)
class EvidenceCallable:
    """An evidence operand a companion receives as a callable instead of as a value.

    ``closure`` makes the callable; its one capture is the operand's parameter.
    """

    operand: int
    closure: IrMakeClosure


@dataclass(frozen=True, slots=True)
class ExternFunctionBody:
    """``extern def`` implementation: crosses into a companion Python module.

    ``name``            — the extern's final declared member name; it names the extern
                          wherever a diagnostic or a raised ``ExternError`` refers to it.
    ``companion_name``  — the Python function the companion module defines;
                          ``runtime.externs.ExternRegistry`` resolves it in the owning
                          module's companion, then the boundary walkers pass encoded
                          arguments positionally.
    ``generation``      — the node id of the linking of the owning module that declares it: a
                          module a REPL links anew has a companion of its own.
    ``evidence_count``  — number of evidence operands, one per non-erased constraint entry
                          and inferred constraint; every direct call leads with that many
                          (descriptor operands or loads of evidence) before the declared
                          parameters' arguments. They bind to the leading parameters, so
                          defaults can read them. Value occurrences with evidence eta-expand
                          around a direct call, so the raw closure is never loaded or called
                          indirectly.
    ``hidden_count``    — how many of those, the last ones, are inferred: only defaults read
                          them. The companion receives the others first: descriptors, and for
                          each of ``callables`` a function of its own: ``value -> str`` for
                          ``Show``, ``str -> value`` for ``Parse``.
    ``result``          — the declared return type, with its type-variable leaves numbered in
                          order of first occurrence; the self-validation return check reads it.
    ``result_display``  — the display term of ``result``, which names a mismatch.
    ``result_leaves``   — per leaf of ``result``, the index of the evidence operand whose
                          descriptor resolves it, or ``None`` when no evidence names the
                          variable (the leaf then accepts any value).
    Arguments cross by their runtime value class; arguments and returns are trusted.
    """

    name: str
    companion_name: str
    generation: int
    evidence_count: int
    result: TypeTerm
    result_display: TypeTerm
    result_leaves: tuple[int | None, ...]
    callables: tuple[EvidenceCallable, ...] = ()
    hidden_count: int = 0


FunctionImpl = IrFunctionBody | ExternFunctionBody


@dataclass(frozen=True, slots=True)
class FunctionDescriptor:
    """Descriptor for any callable — ordinary function or extern def.

    ``is_dispatcher`` marks a transparent frame (a trait member dispatcher or a
    default-body forwarder), which adds no error or trace location or call depth.
    """

    function_id: FunctionId
    function_symbol: SymbolId
    module_id: ModuleId
    params: "tuple[IrFunctionParam, ...]"
    impl: FunctionImpl
    param_labels: tuple[str, ...] = ()
    result_label: str = "?"
    is_synthetic_main: bool = False
    is_dispatcher: bool = False


# ---------------------------------------------------------------------------
# Value descriptor view
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ValueDescriptors:
    """Read-only view over a program's nominal and function descriptor tables.

    A runtime value carries only its identity (``NominalId``/``FunctionId``)
    and its data — never its own display name or signature labels. This is
    the one argument every renderer and host name-lookup site takes to
    resolve those from the program it runs under: ``nominals[value.nominal]
    .display_name`` for a record/exception/constructor, and
    ``functions[closure.function_id].param_labels``/``.result_label`` for a
    closure. Built directly from ``ExecutableProgram.nominals``/``.functions``
    (see ``ValueDescriptors.from_program``).

    ``exception_field_encodes`` mirrors ``ExecutableProgram.exception_field_encodes``:
    ``as json`` selects an exception value's own field-encode plans from it
    by the value's runtime nominal (``runtime.serialize.encode_value``).
    """

    nominals: Mapping[NominalId, NominalDescriptor]
    functions: Mapping[FunctionId, FunctionDescriptor]
    exception_field_encodes: Mapping[NominalId, tuple[ExceptionFieldEncode, ...]]

    @classmethod
    def from_program(cls, program: "ExecutableProgram") -> "ValueDescriptors":
        return cls(
            nominals=program.nominals,
            functions=program.functions,
            exception_field_encodes=program.exception_field_encodes,
        )


# ---------------------------------------------------------------------------
# Module descriptor
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutableModule:
    """A single linked module in the executable program.

    ``module_id``    — the unique logical module identity.
    ``initializers`` — a sequence of IR expressions that constitute the
                       module-level initialiser (executed once in link order,
                       except for bindings needed by earlier initializers).

    """

    module_id: ModuleId
    initializers: tuple[IrExpr, ...]


# ---------------------------------------------------------------------------
# Program parameter signatures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IrProgramParam:
    """Descriptor for one ``program def`` value parameter, as the host sees it.

    ``name``               — the declared parameter name.
    ``kind``               — the parameter's zone (positional-only, standard,
                             named-only), governing how a host projects it.
    ``required``           — ``True`` when the parameter has no default (the
                             host must supply a value).
    ``external_decoder``   — decodes one raw host-supplied value into this
                             parameter's checked type.

    A program parameter is an ordinary value parameter of its ``program
    def`` — bound by an ordinary call.
    """

    name: str
    kind: ParamZone
    required: bool
    external_decoder: ParamDecoder


@dataclass(frozen=True, slots=True)
class HostOperand:
    """One trait the host uses a parameter's type with.

    ``expr`` evaluates to the trait value of that type, or with ``wraps`` of the value type
    of its ``Option``/``Optional``.
    """

    expr: IrExpr
    wraps: bool


@dataclass(frozen=True, slots=True)
class HostEvidence:
    """Host trait evidence, including the optional payload's fallback parser."""

    parse: HostOperand | None = None
    complete: HostOperand | None = None
    payload_parse: HostOperand | None = None

    def entries(self) -> tuple[HostOperand, ...]:
        """The entries it has."""
        return tuple(
            entry for entry in (self.parse, self.complete, self.payload_parse) if entry is not None
        )


@dataclass(frozen=True, slots=True)
class IrTest:
    """Descriptor for one ``@test`` function.

    ``cases`` is the checked, constant array of the values its parameter takes,
    one run each, or ``None`` for a test taking no parameter. ``case_show`` is the
    ``Show`` evidence of the parameter type, ``None`` where showing it runs no instance, and
    ``case_instances`` the declarations of the instances that evidence uses.
    """

    function_id: FunctionId
    cases: IrExpr | None
    case_show: IrExpr | None = None
    case_instances: tuple[int, ...] = ()


# ---------------------------------------------------------------------------
# Program root
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DescriptorTables:
    """The descriptor-related tables lowering accumulates, in the shape the program links them.

    ``descriptors`` and ``templates`` are addressed by term; ``shapes`` is keyed by
    declaration identity.  See ``ExecutableProgram`` for their meaning.
    """

    descriptors: dict[DescriptorId, TypeDescriptor] = field(default_factory=dict)
    templates: dict[DescriptorId, DescriptorTemplate] = field(default_factory=dict)
    shapes: dict[NominalId, NominalShape] = field(default_factory=dict)

    def copy(self) -> "DescriptorTables":
        """Return an independent copy of the three tables."""
        return DescriptorTables(dict(self.descriptors), dict(self.templates), dict(self.shapes))


@dataclass(frozen=True, slots=True)
class ExceptionShows:
    """How exceptions that hold, or have, custom ``Show`` instances render.

    ``trait`` is the ``Show`` trait, ``fields`` the plans of each exception's fields that
    need one, each with the operands of the evidence its :class:`ShowEvidence` nodes read,
    ``instances`` the binding of every instance those plans name, ``own`` the ``Show``
    evidence of each exception having an instance, and ``labels`` the declared type of
    every field. ``uses`` are the declarations of all instances these use.
    """

    trait: NominalId
    fields: Mapping[NominalId, Mapping[str, tuple[ShowPlan, tuple[IrExpr, ...]]]]
    own: Mapping[NominalId, IrExpr]
    labels: Mapping[NominalId, Mapping[str, str]]
    instances: Mapping[int, SymbolId]
    uses: frozenset[int]


# A lowered resource call: its anchor, its relative path (``None`` for the anchor itself) and
# the file it resolved to.
ResolvedResource = tuple[Path | None, str | None, Path]


@dataclass(frozen=True, slots=True)
class ExecutableProgram:
    """Root descriptor of a fully linked, typeless executable program.

    Emitted by the lowering/linking phase and consumed by the evaluator.
    All tables are populated by the linker before any evaluator accesses the
    program; treat them as immutable after construction (even though the
    underlying Python ``dict``s are mutable — the dataclass reference itself
    is frozen).

    ``entry_module`` — the module id of the program entry point.
      ``modules``      — map from ``ModuleId`` to ``ExecutableModule``.
      ``symbols``      — map from ``SymbolId`` to ``SymbolDescriptor``.
      ``nominals``     — map from ``NominalId`` to ``NominalDescriptor``.
      ``sources``      — map from ``SourceId`` to ``SourceFile``.
      ``functions``    — ordinary functions and externs, keyed by ``FunctionId``.
      ``program_symbols`` — source declaration node id -> symbol for each linked
        ``program def``. Its values are unique.
      ``program_functions`` — public ``program def`` symbol -> its body-backed
        function id, used by the host invocation entry point. Its keys are
        exactly the ``program_symbols`` values, making the two tables a
        bidirectional index.
      ``synthetic_main_symbol`` — the synthesized inline-source ``main`` entry,
        when this program was wrapped. Its ``program_functions`` entry resolves
        to the sole function descriptor marked ``is_synthetic_main``; file programs
        leave this ``None``. When a
        host explicitly invokes it, its final frame supplements reported bindings.
      ``program_signatures`` — public ``program def`` symbol -> its host-facing
        parameter signature (``IrProgramParam``, in declaration order). Every
        ``program_functions`` key has an entry here, including an empty tuple
        for a parameterless program.
      ``param_bindings`` — static ``@param`` identities -> their pre-allocated
        binding symbols. The interpreter uses this table to apply host seeds
        while initializing modules without changing the executable IR.
      ``function_param_bindings`` — ``@param`` ``def``-parameter identities -> the
        function and declared-parameter index (a method's ``self`` counts; leading evidence
        does not, as for ``UseDefault.param_index``) whose omitted
        argument a host seed replaces. A ``program def`` parameter is keyed alike.
      ``param_decoders`` — every ``@param`` identity (binding or ``def`` parameter)
        -> its host-value decoder, compiled alongside program parameter signatures.
      ``host_evidence`` — each host parameter (``@param`` or program argument) the host reads
        with a custom ``Parse`` or completes with a custom ``Complete`` -> its
        ``HostEvidence``.
      ``resources`` — every ``resource``/``resource-dir`` call lowered in this link.
      ``param_spans`` — every ``@param`` identity -> declaration span,
        retained to anchor host-value decode diagnostics in their source file.
      ``type_descriptors`` — one ``TypeDescriptor`` per closed type the program uses as an
        ask, exec, decoding-cast or extern target, keyed by ``DescriptorId``; ``IrTypeDescriptor``
        operands name them.
      ``descriptor_templates`` — one ``DescriptorTemplate`` per type with parameter leaves
        used as such a target, addressed by term like descriptors; ``IrComposeDescriptor``
        operands name them.
      ``nominal_shapes`` — the ``NominalShape`` of every nominal reachable from a descriptor
        or template term, which composition derives from.
      ``nominal_facts`` — the ``NominalFacts`` of every nominal in ``nominal_shapes``, which
        generic casts plan by. They depend on the whole program, so linking computes them.
      ``builtin_nominals`` — bare built-in type name -> the ``NominalId`` a
        host mints for it (see ``agnette.agl.ir.builtin_nominals``), built during
        lowering from the program's ``builtin`` declarations. Defaults to
        ``NO_BUILTIN_DECLARATIONS`` (every name resolves to the shipped
        standard library's own identity), which keeps the many direct
        ``ExecutableProgram`` constructions in ``tests/`` working without
        threading this table through every one of them.
      ``builtin_var_declarations`` — all module-qualified ``builtin var``
        declaration identities in the linked modules. This allows structural
        validation to confirm that every non-engine structured host-backed key
        names an actual declaration, including its scope path.
      ``exception_field_encodes`` — static field encode plans for exceptions
        the host can raise, keyed by their program-local nominal identity.
        Reporting consults these plans from the exception value, so encoding
        provenance survives a catch, storage, and later source-level re-raise.
      ``exception_shows`` — ``None`` unless an exception's field renders by a custom
        instance. An exception renders by its runtime type, wherever it is shown.
      ``builtin_setting_defaults`` — builtin-var key -> a checked, constant
        IR expression declared by ``builtin var``. The evaluator uses it only
        when the host did not seed that binding. String keys identify root
        ``std/config`` engine settings.
      ``tests`` — every ``@test`` function's declaration node id -> its ``IrTest``.
      ``parse_definitions`` — what ``Parse`` values read, per type (``IrParseDefinition``).
      ``program_configs`` — a linked ``program def`` symbol -> its ``@config``
        entries, each a target ``HostParamKey`` (a ``@param`` binding, a root
        ``std/config`` engine setting, or a ``def`` parameter) paired with its
        checked, constant value expression. A program without ``@config`` has no entry.
        Preflight evaluates the selected program's own entry; calling a
        ``program def`` as an ordinary function never reads this table.

    """

    entry_module: ModuleId
    modules: dict[ModuleId, ExecutableModule]
    symbols: dict[SymbolId, SymbolDescriptor]
    nominals: dict[NominalId, NominalDescriptor]
    sources: dict[SourceId, SourceFile]
    functions: dict[FunctionId, FunctionDescriptor] = field(default_factory=dict)
    program_symbols: dict[int, SymbolId] = field(default_factory=dict)
    program_functions: dict[SymbolId, FunctionId] = field(default_factory=dict)
    synthetic_main_symbol: SymbolId | None = None
    program_signatures: Mapping[SymbolId, tuple[IrProgramParam, ...]] = field(default_factory=dict)
    param_bindings: dict[StaticBindingKey, SymbolId] = field(default_factory=dict)
    function_param_bindings: dict[FunctionParamKey, tuple[FunctionId, int]] = field(
        default_factory=dict
    )
    param_decoders: dict[HostParamKey, ParamDecoder] = field(default_factory=dict)
    param_spans: Mapping[HostParamKey, object] = field(default_factory=dict)
    host_evidence: dict[HostParamKey, HostEvidence] = field(default_factory=dict)
    resources: tuple[ResolvedResource, ...] = ()
    type_descriptors: dict[DescriptorId, TypeDescriptor] = field(default_factory=dict)
    descriptor_templates: dict[DescriptorId, DescriptorTemplate] = field(default_factory=dict)
    nominal_shapes: dict[NominalId, NominalShape] = field(default_factory=dict)
    nominal_facts: dict[NominalId, NominalFacts] = field(default_factory=dict)
    builtin_nominals: BuiltinNominals = NO_BUILTIN_DECLARATIONS
    builtin_var_declarations: frozenset[BuiltinVarKey] = frozenset()
    exception_field_encodes: dict[NominalId, tuple[ExceptionFieldEncode, ...]] = field(
        default_factory=dict
    )
    exception_shows: ExceptionShows | None = None
    builtin_setting_defaults: dict[BuiltinVarKey | str, IrExpr] = field(default_factory=dict)
    program_configs: Mapping[SymbolId, tuple[tuple[HostParamKey, IrExpr], ...]] = field(
        default_factory=dict
    )
    tests: Mapping[int, IrTest] = field(default_factory=dict)
    parse_definitions: Mapping[SymbolId, IrParseDefinition] = field(default_factory=dict)


def installed_function(program: ExecutableProgram, initializer: IrExpr) -> FunctionId | None:
    """Return the function whose own binding the module-level *initializer* is, if it is one.

    Such a binding captures nothing, so the evaluator installs it before anything runs.
    """
    match initializer:
        case IrBind(symbol=symbol, value=IrMakeClosure(function_id=function, captures=())):
            return function if program.functions[function].function_symbol == symbol else None
        case _:
            return None
