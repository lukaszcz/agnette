"""Runtime descriptors for the AgL typeless execution IR.

This module holds closed tagged-data descriptors that the lowerer compiles
while checker types are still available, and that the evaluator executes
WITHOUT any checker ``Type``.  It defines the cast/conversion descriptors
(``ConversionStrategy``, ``JsonEncoding``, ``DecodeSource`` and the ``DecodeSchema`` union), the
``TypeTree`` describing a type-directed extern's target, and the per-type
``TypeDescriptor`` that bundles everything a target position needs.

Dependency rule: ``agnette.agl.ir`` imports
only stdlib + ``ir.ids`` / ``ir.operations`` + ``modules.ids`` + ``zones``
(the parameter-zone enum, a dependency-free shared leaf).  It imports nothing
from ``typecheck``, ``eval``, or ``runtime``, and stores no callables — every
descriptor is immutable, runtime-neutral data.
"""

from __future__ import annotations

import enum
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal, TypeVar, cast

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import NominalTerm, ScalarKind, TypeTerm
from agnette.agl.zones import ParamZone

__all__ = [
    "ArrayDecode",
    "ArrayEncode",
    "ContractRequest",
    "ConversionFailureMode",
    "ConversionStrategy",
    "DecodePlan",
    "DecodeRecipe",
    "DecodeSource",
    "DecodeSchema",
    "DictDecode",
    "DictEncode",
    "DictKeyForm",
    "EncodeDefinition",
    "EncodePlan",
    "EncodeSchema",
    "EnumEncode",
    "ExceptionEncode",
    "ExceptionFieldEncode",
    "EnumDecode",
    "FieldDecode",
    "FieldEncode",
    "JsonContractRequest",
    "JsonEncoding",
    "ParamDecoder",
    "RecordDecode",
    "RecordEncode",
    "RefDecode",
    "RefEncode",
    "ScalarDecode",
    "ScalarEncode",
    "ScalarKind",
    "TargetContractRequest",
    "UnitContractRequest",
    "TextContractRequest",
    "TypeNode",
    "TypeNodeField",
    "TypeDescriptor",
    "TypeNodeKind",
    "TypeNodeRef",
    "TypeParameterEncode",
    "TypeTree",
    "TypeTreeEntry",
    "VariantDecode",
    "VariantEncode",
    "build_format_instructions",
    "dict_key_form",
    "forwarded_encode_key",
    "is_plain_enum",
    "resolve_schema_ref",
]


# ---------------------------------------------------------------------------
# Decode schema — typeless mirror of the checker-type recursion that
# ``runtime.convert.decode_value`` performs.  Built at lowering from the cast
# target type; walked at evaluation to construct the typed value.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScalarDecode:
    """Decode a JSON scalar (or opaque json) into the matching leaf value."""

    kind: ScalarKind


@dataclass(frozen=True, slots=True)
class ArrayDecode:
    """Decode a JSON array, recursively decoding each element."""

    elem: "DecodeSchema"


@dataclass(frozen=True, slots=True)
class DictDecode:
    """Decode a JSON object or entries array as a dict, recursing on each key and value.

    ``key_form`` (see :func:`dict_key_form`) selects the wire shape: a text-keyed
    object, an object whose key texts stringify ``key``'s scalar or plain-enum
    tag, or an array of ``{"key", "value"}`` entries.
    """

    key_form: "DictKeyForm"
    key: "DecodeSchema"
    value: "DecodeSchema"


@dataclass(frozen=True, slots=True)
class FieldDecode:
    """One record field's declared name, JSON key, decoder, zone, and value-syntax alias.

    ``zone`` is the field's parameter zone (positional-only/standard/named-
    only), for a value-syntax reader binding constructor arguments with the
    shared zone binder. ``alias`` is the field's ``@name`` spelling when it
    differs from ``name`` (an additional legal value-syntax spelling), or
    ``None`` when the field carries no alias. ``default_index`` is set exactly
    when the field's declaration carries a constant default, to the field's
    position in its declaring nominal's own
    ``NominalDescriptor.fields``/``field_defaults`` -- the key a decode-time
    default fill (``runtime.convert.decode_value``'s ``default_resolver``)
    uses to evaluate the real default expression. A missing JSON key or an
    omitted constructor argument is then legal rather than an error.
    ``None`` for a field with no default. ``aliases`` carries further spellings.
    """

    name: str
    json_name: str
    schema: "DecodeSchema"
    zone: ParamZone
    alias: str | None
    default_index: int | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordDecode:
    """Decode a JSON object into a record with the given fields (in order).

    ``name`` is the record's terminal declared name (the handle's own
    ``name``, unqualified — unlike ``display_name``). ``alias`` is the
    record's own ``@name`` spelling when it differs from ``name``, or
    ``None`` when the record carries no alias. ``aliases`` carries further spellings.
    """

    nominal: NominalId
    display_name: str
    fields: tuple[FieldDecode, ...]
    name: str
    alias: str | None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VariantDecode:
    """One enum member's terminal name, JSON tag, identity, display name, and fields.

    ``alias`` is the member's own ``@name`` spelling when it differs from
    ``name``, or ``None`` when the member carries no alias. ``aliases`` carries
    further spellings.
    """

    name: str
    json_name: str
    nominal: NominalId
    display_name: str
    fields: tuple[FieldDecode, ...]
    alias: str | None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EnumDecode:
    """Decode an enum: a member's JSON tag string when plain, else a ``$case``-tagged object.

    See :func:`is_plain_enum`. ``name`` is the enum's terminal declared name (unqualified, unlike
    ``display_name``). ``host_agent`` is ``True`` exactly for the standard
    library's ``Agent`` enum (see
    ``semantics.types.is_standard_agent_enum``); an enum has no ``@name``
    alias of its own — only its members and their fields do.
    """

    nominal: NominalId
    display_name: str
    variants: tuple[VariantDecode, ...]
    name: str
    host_agent: bool


@dataclass(frozen=True, slots=True)
class RefDecode:
    """Reference to a recursive instantiation's entry in an enclosing ``defs`` table.

    Mirrors a ``{"$ref": "#/$defs/<key>"}`` node in the JSON Schema derived by
    ``derive_schema_and_decode`` (``type_derivation.py``): both are emitted from the SAME
    recursion plan, so ``key`` matches the JSON Schema's own ``$defs`` key for
    the same instantiation one-to-one.  Resolved against the ``defs`` table
    carried alongside the decode schema (see ``DecodePlan``) wherever the walk
    encounters one — the root itself, if the whole type is recursive, or any
    field/variant/element position reachable from it.
    """

    key: str


#: Closed union of decode-schema nodes.  Dispatch with a structural ``match``
#: whose final arm is ``assert_never``.
DecodeSchema = ScalarDecode | ArrayDecode | DictDecode | RecordDecode | EnumDecode | RefDecode


@dataclass(frozen=True, slots=True)
class DecodePlan:
    """A decode schema paired with its ``$defs`` table, as ``derive_schema_and_decode`` returns it.

    ``root`` is the decode schema for the requested type itself (a
    ``RefDecode`` when the type's own root instantiation is recursive).
    ``defs`` holds one entry per recursive instantiation reachable from
    *root*, keyed identically to the JSON Schema's own ``$defs`` keys for
    the same type (same recursion plan, see ``type_derivation._plan_types``) — a
    tuple of ``(key, schema)`` pairs (not a ``dict``) so the plan stays
    hashable like every other IR descriptor. Empty by default for a non-recursive type.

    Carriers that persist a decode schema (``ContractRequest``,
    ``DecodeRecipe``, ``ParamDecoder``) store ``decode``/``defs`` as sibling
    fields. A non-recursive carrier needs only a bare ``DecodeSchema``;
    ``defs`` defaults to an empty tuple.
    """

    root: DecodeSchema
    defs: "tuple[tuple[str, DecodeSchema], ...]" = ()


# ---------------------------------------------------------------------------
# Encode schema — typeless mirror of static Value → JSON conversion.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ScalarEncode:
    """Encode a scalar or opaque ``json`` value."""

    kind: ScalarKind


@dataclass(frozen=True, slots=True)
class ArrayEncode:
    """Encode an array by recursively encoding each element."""

    elem: "EncodeSchema"


class DictKeyForm(enum.Enum):
    """Wire shape for a dict's key, decided by :func:`dict_key_form` off its own encode schema.

    ``OBJECT_TEXT``: ``text`` (and text aliases) key directly as a JSON object key.
    ``OBJECT_STRINGIFIED``: int/decimal/bool/all-nullary-enum keys stringified as a JSON
    object key. ``ENTRIES``: every other hashable key, as a ``{"key":..., "value":...}``
    array.
    """

    OBJECT_TEXT = "object_text"
    OBJECT_STRINGIFIED = "object_stringified"
    ENTRIES = "entries"


@dataclass(frozen=True, slots=True)
class DictEncode:
    """Encode a dict by recursively encoding each key and value.

    The wire shape is :func:`dict_key_form` of the key schema resolved at encode time.
    """

    key: "EncodeSchema"
    value: "EncodeSchema"


@dataclass(frozen=True, slots=True)
class FieldEncode:
    """One record or exception field's declared name, JSON key, and encoder."""

    name: str
    json_name: str
    schema: "EncodeSchema"


@dataclass(frozen=True, slots=True)
class RecordEncode:
    """Encode a record as its statically ordered field object."""

    nominal: NominalId
    fields: tuple[FieldEncode, ...]


@dataclass(frozen=True, slots=True)
class ExceptionEncode:
    """Encode an exception-typed slot by its value's own runtime nominal.

    A leaf: a slot's runtime value may be a more-derived subtype than its
    static type and encodes with all of its own fields, so the field plans
    are selected at encode time from the program's ``exception_field_encodes``
    table by the value's ``nominal`` (see ``runtime.serialize.encode_value``).
    ``nominal`` is the slot's static exception type.
    """

    nominal: NominalId


@dataclass(frozen=True, slots=True)
class VariantEncode:
    """One enum member's terminal name, JSON tag, identity, and ordered field encoders."""

    name: str
    json_name: str
    nominal: NominalId
    fields: tuple[FieldEncode, ...]


@dataclass(frozen=True, slots=True)
class EnumEncode:
    """Encode an enum slot: the member's JSON tag string when plain, else a ``$case`` object.

    See :func:`is_plain_enum`.
    """

    nominal: NominalId
    variants: tuple[VariantEncode, ...]


@dataclass(frozen=True, slots=True)
class RefEncode:
    """Reference to a plan definition, applied to its type-parameter arguments.

    A definition with no parameters is referenced with no *arguments*, and its
    ``key`` is the ``$defs`` key its instantiation also has in the decode plan
    and the JSON Schema (same recursion plan, see ``type_derivation._plan_types``)
    — the shape every finite plan emits.  A generic-template definition instead
    takes parameters, and each reference supplies one encode schema per
    parameter; that is how a growing polymorphic-recursive source, whose
    concrete instantiations never close, is still described by finitely many
    bodies.
    """

    key: str
    arguments: "tuple[EncodeSchema, ...]" = ()


@dataclass(frozen=True, slots=True)
class TypeParameterEncode:
    """The encoding shape supplied for one enclosing definition parameter."""

    index: int


EncodeSchema = (
    ScalarEncode
    | ArrayEncode
    | DictEncode
    | RecordEncode
    | ExceptionEncode
    | EnumEncode
    | RefEncode
    | TypeParameterEncode
)


@dataclass(frozen=True, slots=True)
class EncodeDefinition:
    """One reusable encode body, referenced by ``key`` from anywhere in its plan.

    ``parameter_count`` is zero for a concrete instantiation's body and
    positive for a generic template, whose ``body`` reaches its parameters
    through :class:`TypeParameterEncode`.
    """

    key: str
    parameter_count: int
    body: EncodeSchema


@dataclass(frozen=True, slots=True)
class EncodePlan:
    """An encode schema paired with the definitions its references resolve against."""

    root: EncodeSchema
    definitions: "tuple[EncodeDefinition, ...]" = ()
    definitions_by_key: "dict[str, EncodeDefinition]" = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self.definitions_by_key.update((d.key, d) for d in self.definitions)


def dict_key_form(schema: EncodeSchema) -> DictKeyForm:
    """Classify a dict key's wire shape from its own, already-RESOLVED encode schema.

    *schema* must already be resolved past any ``TypeParameterEncode``/
    ``RefEncode`` indirection. The ONE classifier, consulted by schema
    derivation and decode-plan emission (``type_derivation``) and by the runtime
    encoder; see ``DictKeyForm``.
    """
    if isinstance(schema, ScalarEncode):
        if schema.kind is ScalarKind.TEXT:
            return DictKeyForm.OBJECT_TEXT
        if schema.kind is ScalarKind.JSON:
            return DictKeyForm.ENTRIES
        return DictKeyForm.OBJECT_STRINGIFIED
    if isinstance(schema, EnumEncode) and is_plain_enum(schema):
        return DictKeyForm.OBJECT_STRINGIFIED
    return DictKeyForm.ENTRIES


def is_plain_enum(schema: "EnumDecode | EnumEncode") -> bool:
    """Whether every member of *schema* is fieldless.

    A plain enum crosses JSON as its member's tag string; any other enum as a
    ``$case``-tagged object.
    """
    return not any(variant.fields for variant in schema.variants)


def forwarded_encode_key(definition: "EncodeDefinition") -> str | None:
    """Onward key when a definition's body is a bare reference, else ``None``.

    Shared by the runtime encoder and the IR validator so both agree on where a
    reference chain terminates.  A reference carrying arguments is a template
    application rather than a forwarding link, so it ends the chain.
    """
    body = definition.body
    if isinstance(body, RefEncode) and not body.arguments:
        return body.key
    return None


@dataclass(frozen=True, slots=True)
class ExceptionFieldEncode:
    """Static reporting provenance for one exception field, JSON-keyed.

    ``plan`` is ``None`` for a field with no JSON form (``unit``, ``agent``,
    function, ...); ``json_name`` is always its effective JSON name, so every
    field — JSON-convertible or not — is covered and uniquely keyed.
    """

    field_name: str
    json_name: str
    plan: EncodePlan | None


@dataclass(frozen=True, slots=True)
class ParamDecoder:
    """Typeless decoder for one host-supplied entry parameter.

    A type with no data form has no ``decode``: it takes only text, read by its own
    ``Parse``. ``envelopes`` then maps each ``$case`` of an ``Option``/``Optional`` of it to
    the member it builds.

    Whether a raw value is taken verbatim (``text``) or read through the
    Agent host-text conventions is derived from ``decode`` itself at decode
    time (see ``runtime.value_decode.host_text_to_json``), not stored here.
    """

    target_type_label: str
    json_schema: str
    decode: DecodeSchema | None
    defs: "tuple[tuple[str, DecodeSchema], ...]" = ()
    envelopes: "tuple[tuple[str, NominalId], ...]" = ()


# ---------------------------------------------------------------------------
# Conversion strategy and decode recipe — what ``IrConvert`` and ``IrDecode`` execute.
# ---------------------------------------------------------------------------


class ConversionStrategy(enum.Enum):
    """How a total cast other than ``as json`` realizes its conversion (resolved at lowering)."""

    NOOP = "noop"  # identity / already-assignable (return value unchanged)
    WIDEN_INT_TO_DECIMAL = "widen_int_to_decimal"
    NARROW_DECIMAL_TO_INT = "narrow_decimal_to_int"  # fallible: a non-integral decimal fails
    RENDER_TO_TEXT = "render_to_text"


class DecodeSource(enum.Enum):
    """The runtime kind of the value an ``IrDecode`` decodes."""

    TEXT = "text"  # parsed as host text, then validated and decoded
    JSON = "json"  # a ``json`` value, validated and decoded


class ConversionFailureMode(enum.Enum):
    """What a failed fallible conversion does at runtime."""

    RAISE_CAST_ERROR = "raise_cast_error"  # `as`
    RAISE_VALUE_PARSE_ERROR = "raise_value_parse_error"  # `std/value::parse`
    RETURN_OPTION = "return_option"  # `as?`


@dataclass(frozen=True, slots=True)
class JsonEncoding:
    """The conversion of an ``as json`` cast: its encode plan for the source type.

    ``definitions`` carries the plan's ``$defs``, whose parameters a source
    with growing polymorphic recursion binds at each reference.
    """

    encode: EncodeSchema
    definitions: "tuple[EncodeDefinition, ...]" = ()


@dataclass(frozen=True, slots=True)
class DecodeRecipe:
    """Decode a JSON document into one target type: validate against ``json_schema``, then walk.

    ``json_schema`` is the target's JSON Schema serialized as a **key-sorted** JSON
    string, so validation errors list in a canonical order and the recipe stays
    frozen and hashable (a bare ``dict`` would break ``__hash__``, the invariant
    every IR node maintains); ``decode`` is the typeless decode walk and ``defs``
    its ``$defs`` table for a recursive target (empty otherwise, see ``DecodePlan``).
    """

    json_schema: str
    decode: DecodeSchema
    defs: "tuple[tuple[str, DecodeSchema], ...]" = ()


# ---------------------------------------------------------------------------
# Type tree — typeless description of the type a `Decodable` entry names for an extern.
# ---------------------------------------------------------------------------


class TypeNodeKind(enum.Enum):
    """Shape of one type-tree node."""

    TEXT = "text"
    INT = "int"
    DECIMAL = "decimal"
    BOOL = "bool"
    JSON = "json"
    ARRAY = "array"
    DICT = "dict"
    RECORD = "record"
    ENUM = "enum"
    MEMBER = "member"
    UNIT = "unit"


@dataclass(frozen=True, slots=True)
class TypeNodeRef:
    """Reference to the ``TypeTree.defs`` entry keyed like the JSON Schema's ``$defs``."""

    key: str


@dataclass(frozen=True, slots=True)
class TypeNodeField:
    """One record or member field: declared name, JSON key, field ``@doc``, and type."""

    name: str
    json_name: str
    doc: str | None
    node: "TypeTreeEntry"


@dataclass(frozen=True, slots=True)
class TypeNode:
    """One described type.

    ``label`` is the type's schema-canonical spelling (shared by every
    occurrence of a hoisted definition); the root's own label is
    the descriptor's ``label``. ``schema`` is the node's JSON Schema
    fragment as a JSON string, whose ``$ref``s resolve against the tree's ``defs``.
    ``doc`` is the declaration's ``@doc``. ``nominal`` identifies a record,
    enum, or member declaration. ``fields`` (records, members) and
    ``members`` (enums, as ``(json_tag, member)``) keep declaration order;
    ``items`` is an array's elements, ``keys``/``values`` are a dict's keys and values.
    """

    kind: TypeNodeKind
    label: str
    schema: str
    doc: str | None = None
    nominal: NominalId | None = None
    fields: tuple[TypeNodeField, ...] = ()
    members: "tuple[tuple[str, TypeNode], ...]" = ()
    items: "TypeTreeEntry | None" = None
    keys: "TypeTreeEntry | None" = None
    values: "TypeTreeEntry | None" = None


TypeTreeEntry = TypeNode | TypeNodeRef


@dataclass(frozen=True, slots=True)
class TypeTree:
    """A target type's description mirroring its ``DecodePlan``: root plus recursive ``defs``."""

    root: TypeTreeEntry
    defs: tuple[tuple[str, TypeNode], ...] = ()


# ---------------------------------------------------------------------------
# Contract request — per-call ask/exec descriptor
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UnitContractRequest:
    """A ``unit`` target: the evaluator discards the output without parsing it.

    Its common fields are constants. See ``JsonContractRequest`` for the
    common-field documentation shared by every ``ContractRequest`` variant.
    """

    codec_name: ClassVar[Literal["none"]] = "none"
    target_type_label: ClassVar[str] = "unit"
    structured_exec: ClassVar[bool] = False
    format_instructions: ClassVar[str] = ""


@dataclass(frozen=True, slots=True)
class TextContractRequest:
    """No-schema contract descriptor for the built-in ``text`` codec.

    See ``JsonContractRequest`` for the common-field documentation shared by
    every ``ContractRequest`` variant.
    """

    codec_name: ClassVar[Literal["text"]] = "text"
    format_instructions: ClassVar[str] = ""
    target_type_label: str
    structured_exec: bool


@dataclass(frozen=True, slots=True)
class JsonContractRequest:
    """Contract descriptor for the built-in ``json`` codec: ``json_schema``
    and ``decode`` are always derived and present.

    Derived by ``TypeDescriptor.output_contract``; evaluated WITHOUT any
    checker ``Type``.  The evaluator parses agent output using only this descriptor;
    the per-call ``strict-json`` setting is a separate operand of the call.

    ``json_schema``         — JSON string of the derived schema, in derivation
                              key order.
    ``decode``              — typeless ``DecodeSchema`` walk for the target type.
    ``target_type_label``   — ``repr(target_type)`` stored for ``AgentParseError``
                              field text and failure-message formatting.
    ``structured_exec``     — ``True`` for structured exec; ``False`` for ``ask``.
    ``format_instructions`` — format instructions embedding the schema.
    ``defs``                — ``$defs`` table for a recursive target type (empty
                              for a non-recursive one, see ``DecodePlan``).
    """

    json_schema: str
    decode: "DecodeSchema"
    target_type_label: str
    structured_exec: bool
    format_instructions: str
    codec_name: ClassVar[Literal["json"]] = "json"
    defs: "tuple[tuple[str, DecodeSchema], ...]" = ()


#: Closed tagged-data describing one ask/exec output contract, one variant per
#: codec shape. ``codec_name`` alone never determines which fields are present;
#: match on the variant instead.
type ContractRequest = UnitContractRequest | TextContractRequest | JsonContractRequest


def build_format_instructions(schema: dict[str, object]) -> str:
    """Build agent instructions embedding the authoritative JSON schema."""
    if not schema:
        return "Return exactly one JSON value.\nDo not include Markdown, prose, or code fences."
    schema_text = json.dumps(schema, indent=2, ensure_ascii=False)
    return (
        "Return exactly one JSON value conforming to the following JSON Schema.\n"
        "Do not include Markdown, prose, or code fences.\n"
        "\n"
        f"```json\n{schema_text}\n```"
    )


@dataclass(frozen=True, slots=True)
class TargetContractRequest:
    """A type's description for an extern companion.

    ``json_schema`` is the type's JSON Schema string. ``unit`` has no JSON form: its schema
    admits only ``null``. The type's ``TypeTree`` is not stored: the extern host derives it
    from the descriptor's ``term`` (``derive_type_tree``).
    """

    json_schema: str


@dataclass(frozen=True, slots=True)
class TypeDescriptor:
    """Everything every target position needs to know about one type.

    One entry per type in the program's descriptor table, referenced by
    ``IrTypeDescriptor`` and read by the evaluator through a ``DescriptorValue``.
    The JSON Schema is stored twice, deliberately: key-sorted in
    ``decode.json_schema`` so decode errors list in a canonical order, and in
    derivation order in ``target.json_schema`` for ask schemas and extern
    targets. Ask and exec contracts are derived from the descriptor by
    ``output_contract``.

    The table is addressed by ``term`` and ``display``, so every other field must be a
    function of those two and the nominal shapes.

    ``label`` is the type's spelling, rendered from ``display``. ``decode`` decodes a JSON document
    into the type and is ``None`` exactly for ``unit``, which has no JSON form.
    ``target`` is the type as an extern companion sees it. ``codec`` is the
    codec the type defaults to (``none`` for ``unit``).

    ``term`` is the type itself and ``display`` its display term, which may name aliases;
    both let the descriptor be an argument of a template composition (see
    ``DescriptorTemplate``).

    The content hash is computed once at construction, so a descriptor used as a dict key
    costs O(1) to hash however deep its decode plan. It is recomputed on unpickling.
    """

    label: str
    codec: str
    decode: DecodeRecipe | None
    target: TargetContractRequest
    term: TypeTerm
    display: TypeTerm
    _hash: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_hash",
            hash((self.label, self.codec, self.decode, self.target, self.term, self.display)),
        )

    def __hash__(self) -> int:
        return self._hash

    def __reduce__(self) -> tuple[type[TypeDescriptor], tuple[object, ...]]:
        return (
            TypeDescriptor,
            (self.label, self.codec, self.decode, self.target, self.term, self.display),
        )

    def is_structured_exec(self, exec_result: NominalId | None) -> bool:
        """Whether an ``exec`` of this target returns the raw result record, not parsed output.

        *exec_result* is the host's ``ExecResult`` nominal when the call is an ``exec``.
        """
        return exec_result is not None and self.term == NominalTerm(exec_result)

    def option_conflict(
        self, format_name: str, strict_json: bool | None, *, exec_result: NominalId | None
    ) -> str | None:
        """Describe how a call's ``format``/``strict-json`` conflict with this type, else ``None``.

        A ``format`` must be ``""`` or the type's own codec, and ``strict-json = true`` needs
        the ``json`` codec. ``unit`` and a structured ``exec`` (:meth:`is_structured_exec`) have
        no user-selectable codec, so they accept neither a ``format`` nor ``strict-json = true``.
        """
        if self.decode is None or self.is_structured_exec(exec_result):
            if format_name:
                return f"Format {format_name!r} is not accepted by a {self.label} target"
            if strict_json:
                return f"Argument 'strict-json' is not accepted by a {self.label} target"
            return None
        if format_name not in ("", self.codec):
            return f"Format {format_name!r} does not match the {self.codec!r} codec of {self.label}"
        if strict_json and self.codec != "json":
            return (
                f"Argument 'strict-json' requires the 'json' codec, "
                f"but {self.label} uses {self.codec!r}"
            )
        return None

    def output_contract(
        self, format_name: str, *, exec_result: NominalId | None
    ) -> ContractRequest:
        """Derive the output contract of an ``ask`` (or ``exec``) targeting this type.

        *format_name* is the call's codec, where ``""`` selects the type's own;
        *exec_result* is the host's ``ExecResult`` nominal for an ``exec``, ``None`` for an ``ask``.
        """
        if self.decode is None:
            return UnitContractRequest()
        if self.is_structured_exec(exec_result):
            return TextContractRequest(target_type_label=self.label, structured_exec=True)
        if (format_name or self.codec) == "text":
            return TextContractRequest(target_type_label=self.label, structured_exec=False)
        schema = cast("dict[str, object]", json.loads(self.target.json_schema))
        return JsonContractRequest(
            json_schema=self.target.json_schema,
            decode=self.decode.decode,
            target_type_label=self.label,
            structured_exec=False,
            format_instructions=build_format_instructions(schema),
            defs=self.decode.defs,
        )


_SchemaT = TypeVar("_SchemaT")


def resolve_schema_ref(
    key: str,
    defs: Mapping[str, _SchemaT],
    forwarded_key: Callable[[_SchemaT], str | None],
) -> _SchemaT:
    """Follow ``$defs`` references to the first non-reference body.

    *forwarded_key* returns the onward key of a reference node, or ``None``
    once the walk reaches a body. Encode and decode plans share the same
    ``$defs`` keying, so they share this walk.
    """
    current = key
    while True:
        resolved = defs[current]
        onward = forwarded_key(resolved)
        if onward is None:
            return resolved
        current = onward
