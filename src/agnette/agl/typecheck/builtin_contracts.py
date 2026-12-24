"""Location-independent structural contracts for host-known builtin types.

The seeded reserved ``TypeDef`` objects are real nominal declarations used by
type resolution and runtime values.  They are not validation schemas: a source
``builtin`` declaration may live in any module or scope. Enum members are
normally inline so source constructors share host identities; ``Optional``
instead reuses its selected builtin ``Option``'s ``Some``/``None`` members.

This module projects nominal declarations into explicit contracts.  A contract
keeps declaration kind, parameters, fields, member names, captured member type
arguments and member fields, exception metadata, and normalized field/base type
references.  It deliberately does not keep the declaration location,
declaration identity, or enum-member record identity.  Validation can therefore
remain structural without changing the identity or path of the declaration
being validated.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import cast

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.reserved_nominals import (
    require_reserved_enum_member_id,
    require_reserved_nominal_id,
    reserved_nominal_id,
)
from agnette.agl.modules.ids import RESERVED_ID, ModuleId
from agnette.agl.scope.symbols import ModuleResolution, field_facts
from agnette.agl.semantics.external_names import NO_EXTERNAL_NAME
from agnette.agl.semantics.type_table import (
    BUILTIN_EXCEPTION_TYPE_DEFS,
    BUILTIN_PRELUDE_TYPE_DEFS,
    OPTION_TYPE_DEF,
    OPTIONAL_TYPE_DEF,
    PARSE_ORIGIN_TYPE_DEF,
    ConstraintSpec,
    DeclarationNames,
    DeclId,
    TypeDef,
    TypeDefKind,
    TypeTable,
    create_seeded_type_table,
)
from agnette.agl.semantics.types import (
    ArrayType,
    EnumType,
    ExceptionType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    reroot_type,
    transform_type,
)
from agnette.agl.syntax.nodes import (
    EnumDef,
    Param,
    RecordDef,
    TraitDef,
    VariantDef,
    scope_names,
    static_type_items,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, ParamSpec
from agnette.agl.zones import ParamZone


@dataclass(frozen=True, slots=True)
class BuiltinMemberContract:
    """One enum member's location-independent name and record payload."""

    name: str
    type_args: tuple[Type, ...]
    fields: tuple[tuple[str, Type], ...]
    mutable_fields: frozenset[str]
    field_kinds: tuple[ParamZone, ...]
    field_has_default: tuple[bool, ...]


@dataclass(frozen=True, slots=True)
class BuiltinTypeContract:
    """The structural host contract a source ``builtin`` type must satisfy."""

    kind: TypeDefKind
    name: str
    type_params: tuple[str, ...]
    fields: tuple[tuple[str, Type], ...]
    mutable_fields: frozenset[str]
    members: tuple[BuiltinMemberContract, ...]
    abstract: bool
    base: ExceptionType | None
    field_kinds: tuple[ParamZone, ...]
    field_has_default: tuple[bool, ...]
    opaque: bool


_ZONE_ATTRIBUTES: Mapping[ParamZone, str] = {
    ParamZone.POSITIONAL_ONLY: "@arg-pos ",
    ParamZone.STANDARD: "",
    ParamZone.NAMED_ONLY: "@arg-named ",
}

#: The members a builtin enum references rather than declares inline, as it spells them.
_REFERENCED_MEMBERS: Mapping[str, Mapping[str, str]] = {
    "Optional": {"Some": "Option::Some[T]", "None": "Option::None"},
    "AgentSandbox": {"Sandbox": "std/sandbox::Sandbox"},
}


def _field_list(
    fields: tuple[tuple[str, Type], ...],
    mutable: frozenset[str],
    zones: tuple[ParamZone, ...],
) -> str:
    """Spell *fields* as a parenthesized field list; empty for none."""
    if not fields:
        return ""
    spelled = (
        f"{_ZONE_ATTRIBUTES[zone]}{'var ' if name in mutable else ''}{name}: {field_type!r}"
        for (name, field_type), zone in zip(fields, zones, strict=True)
    )
    return f"({', '.join(spelled)})"


def expected_shape(contract: BuiltinTypeContract) -> str:
    """Describe the declaration *contract* requires: one line of source and its defaults."""
    head = contract.name + (f"[{', '.join(contract.type_params)}]" if contract.type_params else "")
    defaulted = [
        f"'{name}'"
        for (name, _type), default in zip(contract.fields, contract.field_has_default, strict=True)
        if default
    ]
    own = _field_list(contract.fields, contract.mutable_fields, contract.field_kinds)
    if contract.kind == "enum":
        referenced = _REFERENCED_MEMBERS.get(contract.name, {})
        members = []
        for member in contract.members:
            if member.name in referenced:
                members.append(referenced[member.name])
                continue
            members.append(
                member.name + _field_list(member.fields, member.mutable_fields, member.field_kinds)
            )
            defaulted.extend(
                f"'{name}' of '{member.name}'"
                for (name, _type), default in zip(
                    member.fields, member.field_has_default, strict=True
                )
                if default
            )
        source = f"builtin enum {head} = {' | '.join(members)}"
    elif contract.kind == "exception":
        base = "" if contract.base is None else f" extends {contract.base!r}"
        source = f"builtin exception {head}{base}{own}"
    else:
        source = f"{'@opaque ' if contract.opaque else ''}builtin record {head}{own}"
    return _with_defaults(source, defaulted)


def _with_defaults(source: str, defaulted: list[str]) -> str:
    """Quote *source* and name its *defaulted* entries, which it spells without a value."""
    return f"'{source}'" + (f" with a default for {', '.join(defaulted)}" if defaulted else "")


def expected_signature(name: str, signature: FunctionSignature) -> str:
    """Describe the ``builtin def`` declaration of *name* that *signature* requires."""
    return _def_source(
        f"builtin def {name}", signature, signature.type_params, signature.constraints
    )


def _def_source(
    head: str,
    signature: FunctionSignature,
    type_params: tuple[str, ...],
    constraints: tuple[ConstraintSpec, ...],
) -> str:
    """Quote the *head* declaration of *signature* that writes *type_params* and *constraints*."""
    generics = f"[{', '.join(type_params)}]" if type_params else ""
    block = f"{{{', '.join(repr(e.trait) for e in constraints)}}}" if constraints else ""
    params = ", ".join(
        param.name
        if param.name == "self"
        else f"{_ZONE_ATTRIBUTES[param.kind]}{param.name}: {param.type!r}"
        for param in signature.params
    )
    return _with_defaults(
        f"{head}{generics}{block}({params}) -> {signature.result!r}",
        [f"'{param.name}'" for param in signature.params if param.has_default],
    )


def rerooted_signature(sig: FunctionSignature, prefix: tuple[str, ...]) -> FunctionSignature:
    """Return *sig* with *prefix* stripped from every embedded nominal's scope path.

    A scoped ``builtin def``'s own parameter/result types that name a
    same-scoped builtin type resolve under this declaration's own scope
    path, while the canonical signature
    is always written at scope path ``()``. Re-rooting *sig* onto that same
    frame before :func:`signature_matches` compares it lets a scoped
    ``builtin def`` validate against, and dispatch with, the canonical
    nominal — mirroring ``_TypeBuilder._reroot_typedef``.
    """
    if not prefix:
        return sig
    return replace(
        sig,
        params=tuple(replace(p, type=reroot_type(p.type, prefix)) for p in sig.params),
        result=reroot_type(sig.result, prefix),
    )


def _builtin_nominal_matches(actual: Type, expected: Type, type_table: TypeTable) -> bool:
    """Compare one builtin signature type by nominal name and scope path.

    ``module_id`` is deliberately excluded: the canonical *expected* type
    signatures are written without an
    explicit ``module_id`` (defaulting to ``ENTRY_ID``) while a resolved
    *actual* builtin nominal carries its declaring module — the shipped
    standard library's own module for a name the program declares nothing
    for, or the program's own module for a ``builtin def`` it declares
    itself. ``scope_path`` is compared, though: the
    caller re-roots *actual* onto the declaring ``builtin def``'s own scope
    path first (see :func:`rerooted_signature`), so a scoped nominal that
    resolves to a sibling of the same region compares equal to the canonical
    (path ``()``) shape, while a mismatched one is correctly rejected.
    """
    if isinstance(expected, RecordType):
        return (
            isinstance(actual, RecordType)
            and actual.name == expected.name
            and actual.scope_path == expected.scope_path
            and _builtin_type_args_match(actual.type_args, expected.type_args, type_table)
        )
    if isinstance(expected, EnumType):
        return (
            isinstance(actual, EnumType)
            and actual.name == expected.name
            and actual.scope_path == expected.scope_path
            and _builtin_type_args_match(actual.type_args, expected.type_args, type_table)
        )
    if isinstance(expected, ExceptionType):
        # Exceptions are never generic (no type_args to recurse into), but the
        # same module_id asymmetry applies as for RecordType/EnumType above —
        # e.g. a type argument resolving to the standard library's own
        # ``ValueParseError`` vs. the canonical literal's un-rooted one. Name
        # and scope path alone are not enough, though: an ordinary (non-
        # ``builtin``) exception declared under the same name and scope must
        # not satisfy a canonical builtin-exception shape, so *actual* must
        # also be a real ``builtin`` declaration.
        return (
            isinstance(actual, ExceptionType)
            and actual.name == expected.name
            and actual.scope_path == expected.scope_path
            and _is_builtin_exception_declaration(actual, type_table)
        )
    return actual == expected


def _is_builtin_exception_declaration(actual: ExceptionType, type_table: TypeTable) -> bool:
    """Return whether *actual* names a real, source-``builtin`` exception declaration."""
    typedef = type_table.get_by_id(actual.decl_id)
    return typedef is not None and typedef.is_builtin


def _builtin_type_args_match(
    actual: tuple[Type, ...], expected: tuple[Type, ...], type_table: TypeTable
) -> bool:
    """Recursively compare generic type arguments via :func:`_builtin_nominal_matches`.

    Without this, ``Result[int, CastError]`` would validate against the
    canonical ``Result[T, ValueParseError]`` shape: both are ``Result`` at
    scope path ``()``, and a bare name/scope-path check never looks inside
    the brackets.
    """
    return len(actual) == len(expected) and all(
        _builtin_nominal_matches(a, e, type_table) for a, e in zip(actual, expected)
    )


def signature_matches(
    actual: FunctionSignature, expected: FunctionSignature, type_table: TypeTable
) -> bool:
    """Whether *actual* has the shape of the canonical signature *expected*."""
    if actual.type_params != expected.type_params:
        return False
    if len(actual.params) != len(expected.params):
        return False
    for ap, ep in zip(actual.params, expected.params):
        if ap.name != ep.name or ap.kind != ep.kind or ap.has_default != ep.has_default:
            return False
        if not _builtin_nominal_matches(ap.type, ep.type, type_table):
            return False
    return _builtin_nominal_matches(
        actual.result, expected.result, type_table
    ) and _constraints_match(actual.constraints, expected.constraints, type_table)


def _constraints_match(
    actual: tuple[ConstraintSpec, ...],
    expected: tuple[ConstraintSpec, ...],
    type_table: TypeTable,
) -> bool:
    """Compare constraint blocks entry by entry: same builtin trait and arguments.

    The canonical entries name their trait by its builtin name only; entry names are free.
    """
    return len(actual) == len(expected) and all(
        (kind := type_table.builtin_trait_kind(a.trait)) is not None
        and kind.value == e.trait.name
        and _builtin_type_args_match(a.trait.type_args, e.trait.type_args, type_table)
        for a, e in zip(actual, expected)
    )


#: The members each builtin trait with members declares, by name, as their signatures: over
#: the trait's parameters, led by the constraint on the trait itself. None has a default body.
BUILTIN_TRAIT_MEMBERS: dict[BuiltinTrait, Mapping[str, FunctionSignature]] = {
    BuiltinTrait.SHOW: {
        "show": FunctionSignature(
            params=(ParamSpec("self", TypeVarType("A"), ParamZone.POSITIONAL_ONLY, False),),
            result=TextType(),
            type_params=("A",),
            constraints=(ConstraintSpec(TraitType(BuiltinTrait.SHOW.value, (TypeVarType("A"),))),),
        )
    },
    BuiltinTrait.COMPLETE: {
        "completions": FunctionSignature(
            params=(ParamSpec("prefix", TextType(), ParamZone.STANDARD, False),),
            result=ArrayType(TextType()),
            type_params=("A",),
            constraints=(
                ConstraintSpec(TraitType(BuiltinTrait.COMPLETE.value, (TypeVarType("A"),))),
            ),
        )
    },
}


def check_trait_type_params(
    kind: BuiltinTrait, trait: TraitDef, type_params: tuple[str, ...]
) -> None:
    """Reject a ``builtin trait`` with members whose parameters are not *type_params*."""
    if trait.type_params != type_params:
        raise _trait_mismatch(kind, trait, type_params, trait.span)


def check_trait_members(
    kind: BuiltinTrait,
    trait: TraitDef,
    signatures: Sequence[FunctionSignature],
    type_table: TypeTable,
) -> None:
    """Reject *trait*'s members, of *signatures*, unless they are the contract of *kind*."""
    expected = BUILTIN_TRAIT_MEMBERS[kind]
    type_params = type_table.traits_by_id()[type_table.builtin_trait(kind).decl_id].type_params
    for node, signature in zip(trait.members, signatures, strict=True):
        canonical = expected.get(node.name)
        if (
            canonical is None
            or node.body is not None
            or not signature_matches(
                rerooted_signature(signature, scope_names(trait.scope_path)), canonical, type_table
            )
        ):
            raise _trait_mismatch(kind, trait, type_params, node.span)
    if expected.keys() != {node.name for node in trait.members}:
        raise _trait_mismatch(kind, trait, type_params, trait.span)


def _trait_mismatch(
    kind: BuiltinTrait, trait: TraitDef, type_params: tuple[str, ...], span: SourceSpan
) -> AglTypeError:
    """The rejection of a declaration of *kind* that does not match its member contract.

    *type_params* are those of the host trait.
    """
    members = "; ".join(
        _def_source(
            f"def {name}",
            signature,
            signature.type_params[kind.arity :],
            signature.constraints[1:],
        )
        for name, signature in BUILTIN_TRAIT_MEMBERS[kind].items()
    )
    return AglTypeError(
        f"Builtin trait '{trait.name}' must be declared as "
        f"'builtin trait {kind.value}[{', '.join(type_params)}]' with the members {members}.",
        span=span,
    )


def contract_for_typedef(
    typedef: TypeDef,
    table: TypeTable,
    *,
    base_type: ExceptionType | None,
) -> BuiltinTypeContract:
    """Project *typedef* into its location-independent builtin contract.

    The declaration and its member records keep their real nominal identities
    in ``TypeTable``.  Only type references inside contract-bearing fields and
    the exception base are normalized onto the host contract namespace — the
    reserved sentinel module — so a builtin declared in one standard-library
    module may name a builtin declared in another and still compare equal to
    the expected contract.  This also lets a scoped builtin name a sibling
    scoped builtin while preserving a reference to a non-builtin declaration as
    a genuine mismatch.  Enum member identity is enforced separately by
    requiring inline source members before projection.
    """
    remap = (typedef.module_id, RESERVED_ID)

    def normalize(typ: Type) -> Type:
        rerooted = reroot_type(typ, typedef.scope_path, remap_module=remap)

        def normalize_builtin(node: Type) -> Type:
            if not isinstance(node, (RecordType, EnumType, ExceptionType)):
                return node
            referenced = table.get_by_id(node.decl_id)
            reserved_id = reserved_nominal_id(node.name)
            if referenced is None or not referenced.is_builtin or reserved_id is None:
                return node
            return replace(
                node,
                module_id=RESERVED_ID,
                scope_path=(),
                decl_id=reserved_id,
            )

        return transform_type(rerooted, normalize_builtin)

    fields = tuple((name, normalize(field_type)) for name, field_type in typedef.fields)
    members = tuple(
        BuiltinMemberContract(
            member.name,
            tuple(normalize(type_arg) for type_arg in member.type_args),
            tuple(
                (name, normalize(field_type))
                for name, field_type in table.record_fields(member).items()
            ),
            table.record_mutable_fields(member),
            tuple(zone for _name, zone in table.field_kinds(member)),
            tuple(has_default for _name, has_default in table.field_has_default(member)),
        )
        for member in typedef.members
    )
    normalized_base = None if base_type is None else cast(ExceptionType, normalize(base_type))
    # Own fields only, like ``fields``/``field_kinds`` above — an exception's
    # base-chain defaults are not part of its own contract, matching
    # ``TypeDef.field_has_default``'s own-fields-only scope.
    assert typedef.field_has_default is not None
    return BuiltinTypeContract(
        kind=typedef.kind,
        name=typedef.name,
        type_params=typedef.type_params,
        fields=fields,
        mutable_fields=typedef.mutable_fields,
        members=members,
        abstract=typedef.abstract,
        base=normalized_base,
        field_kinds=typedef.field_kinds,
        field_has_default=typedef.field_has_default,
        opaque=typedef.opaque,
    )


def _canonical_contracts(
    definitions: Mapping[str, TypeDef], table: TypeTable
) -> Mapping[str, BuiltinTypeContract]:
    """Project seeded definitions once; their nominal paths remain runtime-only."""
    contracts: dict[str, BuiltinTypeContract] = {}
    for name, typedef in definitions.items():
        base_type = (
            None if typedef.base is None else table.typedef_of(typedef.base).exception_handle()
        )
        contracts[name] = contract_for_typedef(typedef, table, base_type=base_type)
    return contracts


_CANONICAL_TABLE = create_seeded_type_table()
_PRELUDE_CONTRACTS = _canonical_contracts(
    {
        **BUILTIN_PRELUDE_TYPE_DEFS,
        "Option": OPTION_TYPE_DEF,
        "Optional": OPTIONAL_TYPE_DEF,
        "ParseOrigin": PARSE_ORIGIN_TYPE_DEF,
    },
    _CANONICAL_TABLE,
)

BUILTIN_RECORD_CONTRACTS: Mapping[str, BuiltinTypeContract] = {
    name: contract for name, contract in _PRELUDE_CONTRACTS.items() if contract.kind == "record"
}

BUILTIN_ENUM_CONTRACTS: Mapping[str, BuiltinTypeContract] = {
    name: contract for name, contract in _PRELUDE_CONTRACTS.items() if contract.kind == "enum"
}

BUILTIN_EXCEPTION_CONTRACTS: Mapping[str, BuiltinTypeContract] = _canonical_contracts(
    {
        **BUILTIN_EXCEPTION_TYPE_DEFS,
        "SessionError": BUILTIN_PRELUDE_TYPE_DEFS["SessionError"],
    },
    _CANONICAL_TABLE,
)


def loaded_builtin_names(
    resolutions: Mapping[ModuleId, ModuleResolution],
) -> dict[DeclId, DeclarationNames]:
    """Map each reserved record identity to its loaded standard-library ``builtin`` spellings.

    Feeds :func:`~agnette.agl.semantics.type_table.create_seeded_type_table`, so host decoding
    against the reserved defs honors the attributes of the declarations actually loaded.
    """
    names: dict[DeclId, DeclarationNames] = {}

    def record(reserved: DeclId, node_id: int, fields: tuple[Param, ...]) -> None:
        names[reserved] = DeclarationNames(
            external_name=facts.get(node_id, NO_EXTERNAL_NAME),
            field_external_names=field_facts(fields, facts),
        )

    for module_id, resolution in resolutions.items():
        if not module_id.is_standard_library:
            continue
        facts = resolution.attributes.external_names
        for item in static_type_items(resolution.program.body.items):
            if not item.is_builtin:
                continue
            if isinstance(item, RecordDef):
                record(require_reserved_nominal_id(item.name), item.node_id, item.fields)
            elif isinstance(item, EnumDef):
                for member in item.members:
                    if isinstance(member, VariantDef):
                        record(
                            require_reserved_enum_member_id(item.name, member.name),
                            member.node_id,
                            member.fields,
                        )
    return names
