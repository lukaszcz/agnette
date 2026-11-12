"""Runtime-neutral JSON Schema, decode-plan, type-tree and encode-plan derivation.

Every entry point takes a :data:`~agnette.agl.ir.type_terms.TypeTerm` and the
``NominalId -> NominalShape`` table that describes the nominals it mentions; nothing
here knows the checker.  Lowering derives concrete descriptors from terms built from
checker types, and the runtime derives a composed descriptor from a template's term with
its parameters replaced by the argument descriptors' terms, so both produce identical
output.  The derived schema is used:

1. Embedded in the contract's format instructions (pretty-printed) so the agent receives
   the precise shape, and as the contract's JSON Schema so API-backed agents can request
   native structured output.
2. For schema validation inside :func:`~agnette.agl.runtime.codec.parse_contract_output`.

The decode plan (a :class:`~agnette.agl.ir.contracts.DecodeSchema` root plus its ``$defs``
table) lets the evaluator rebuild typed values from validated JSON, and
:func:`derive_schema_decode_and_tree` describes a type as an extern companion sees it, as a
:class:`~agnette.agl.ir.contracts.TypeTree` from the same recursion plan, keyed and
ordered like the decode plan's ``$defs``.

Derivation rules:
- ``text``    -> ``{"type": "string"}``
- ``int``     -> ``{"type": "integer"}``
- ``decimal`` -> ``{"type": "number"}``
- ``bool``    -> ``{"type": "boolean"}``
- ``json``    -> ``{}``  (permissive, accepts any JSON value)
- ``array[T]`` -> ``{"type": "array", "items": <schema for T>}``
- ``dict[K, V]`` -> one of three forms chosen by ``K`` (see ``ir.contracts.DictKeyForm``):
  a ``text``-keyed dict is ``{"type": "object", "additionalProperties": <schema for V>}``;
  an int/decimal/bool/all-nullary-enum key stringifies onto the same object shape with a
  ``propertyNames`` constraint; every other hashable key emits ``{"type": "array",
  "items": {"type": "object", "properties": {"key": <schema for K>, "value": <schema for
  V>}, ...}}``.
- record -> object schema with ``additionalProperties: false``, ``required``, and
  per-field ``properties``, keyed by each field's effective JSON name, with each field's
  ``@doc`` as its property's ``description`` when present.  A field with a constant
  default is dropped from ``required``.
- enum -> ``{"oneOf": [...]}``, one object per variant with the member's ``@doc`` as
  ``description``, a ``"$case"`` const (the member's effective JSON tag) and its payload
  fields.  A plain enum (every member fieldless) is instead its member's tag string:
  ``{"enum": [tags]}``, or ``{"oneOf": [...]}`` of ``{"const": tag}`` alternatives when
  any member carries a ``@doc``.

Recursion and sharing: every derivation expands the concrete *instantiation graph*
reachable from the root (nodes are canonical nominal terms, edges the nominals in a
node's own substituted fields) and finds its strongly-connected components once, as a
shared :class:`_SchemaPlan`.  An instantiation is *hoisted* when it is recursive for this
root or occurs more than once; every hoisted instantiation gets one entry under a
top-level ``"$defs"`` object (JSON Schema) / ``DecodePlan.defs`` (decode schema), keyed
identically in both by a sanitized, collision-free name derived from its display form, and
every occurrence is a reference to it.  A type that is neither recursive nor shared has no
``$defs``.  Instantiations differing only at phantom parameters are one node.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import cast

from agnette.agl.ir.codecs import select_codec
from agnette.agl.ir.contracts import (
    ArrayDecode,
    ArrayEncode,
    DecodePlan,
    DecodeRecipe,
    DecodeSchema,
    DictDecode,
    DictEncode,
    DictKeyForm,
    EncodeDefinition,
    EncodePlan,
    EncodeSchema,
    EnumDecode,
    EnumEncode,
    ExceptionEncode,
    FieldDecode,
    FieldEncode,
    RecordDecode,
    RecordEncode,
    RefDecode,
    RefEncode,
    ScalarDecode,
    ScalarEncode,
    TargetContractRequest,
    TypeDescriptor,
    TypeNode,
    TypeNodeField,
    TypeNodeKind,
    TypeNodeRef,
    TypeParameterEncode,
    TypeTree,
    TypeTreeEntry,
    VariantDecode,
    VariantEncode,
    dict_key_form,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import (
    ArrayTerm,
    DictTerm,
    EnumShape,
    ExceptionShape,
    FieldShape,
    NominalShape,
    NominalTerm,
    ParamTerm,
    RecordShape,
    ScalarKind,
    ScalarTerm,
    TypeTerm,
    UnitTerm,
    render_term,
    substitute_params,
)
from agnette.util.decimal import JSON_NUMBER_TEXT_PATTERN
from agnette.util.graph import sccs

__all__ = [
    "NoWireFormError",
    "derive_descriptor",
    "derive_finite_encode_plan",
    "derive_schema_and_decode",
    "derive_schema_decode_and_tree",
    "derive_template_encode_plan",
    "sanitize_defs_key",
    "schema_ref",
]


class NoWireFormError(ValueError):
    """A type has no JSON form: ``unit`` (or an open parameter) sits in a wire position."""


# A concrete, canonical record or enum instantiation: a node of the instantiation graph.
# An exception is never a node: it encodes by its runtime nominal.
Instantiation = NominalTerm

_SCALAR_SCHEMAS: dict[ScalarKind, Callable[[], dict[str, object]]] = {
    ScalarKind.TEXT: lambda: {"type": "string"},
    ScalarKind.INT: lambda: {"type": "integer"},
    ScalarKind.DECIMAL: lambda: {"type": "number"},
    ScalarKind.BOOL: lambda: {"type": "boolean"},
    ScalarKind.JSON: lambda: {},
}

_SCALAR_NODE_KINDS: dict[ScalarKind, TypeNodeKind] = {
    ScalarKind.TEXT: TypeNodeKind.TEXT,
    ScalarKind.INT: TypeNodeKind.INT,
    ScalarKind.DECIMAL: TypeNodeKind.DECIMAL,
    ScalarKind.BOOL: TypeNodeKind.BOOL,
    ScalarKind.JSON: TypeNodeKind.JSON,
}

_UNIT_SCHEMA = '{"type": "null"}'
_UNIT_TARGET = TargetContractRequest(
    json_schema=_UNIT_SCHEMA,
    type_tree=TypeTree(root=TypeNode(kind=TypeNodeKind.UNIT, label="unit", schema=_UNIT_SCHEMA)),
)


def schema_ref(key: str) -> dict[str, object]:
    """Return the JSON Schema fragment referencing the ``$defs`` entry *key*."""
    return {"$ref": f"#/$defs/{key}"}


# ---------------------------------------------------------------------------
# The shape table as the derivation reads it.
# ---------------------------------------------------------------------------


class _World:
    """The shape table plus memoised views of it: canonical terms, substituted fields."""

    def __init__(self, shapes: Mapping[NominalId, NominalShape]) -> None:
        self.shapes = shapes
        self._canonical: dict[TypeTerm, TypeTerm] = {}
        self._fields: dict[NominalTerm, tuple[tuple[FieldShape, TypeTerm], ...]] = {}
        self._members: dict[NominalTerm, tuple[NominalTerm, ...]] = {}

    def render(self, term: TypeTerm) -> str:
        return render_term(term, self.shapes)

    def record(self, term: NominalTerm) -> RecordShape:
        return cast(RecordShape, self.shapes[term.nominal])

    def enum(self, term: NominalTerm) -> EnumShape:
        return cast(EnumShape, self.shapes[term.nominal])

    def canonical(self, term: TypeTerm) -> TypeTerm:
        """Return *term* with every phantom nominal argument replaced by ``unit``.

        Phantom parameters cannot affect a declaration's wire shape, so instantiations
        differing only there are one node.  Relevant arguments are canonicalized
        recursively.
        """
        cached = self._canonical.get(term)
        if cached is not None:
            return cached
        result = self._canonicalize(term)
        self._canonical[term] = result
        return result

    def _canonicalize(self, term: TypeTerm) -> TypeTerm:
        if isinstance(term, ArrayTerm):
            return ArrayTerm(self.canonical(term.elem))
        if isinstance(term, DictTerm):
            return DictTerm(self.canonical(term.key), self.canonical(term.value))
        if isinstance(term, NominalTerm):
            relevant = self._relevant(term.nominal)
            return NominalTerm(
                term.nominal,
                tuple(
                    self.canonical(arg) if index in relevant else UnitTerm()
                    for index, arg in enumerate(term.args)
                ),
            )
        return term

    def _relevant(self, nominal: NominalId) -> tuple[int, ...]:
        shape = self.shapes[nominal]
        return () if isinstance(shape, ExceptionShape) else shape.relevant

    def relevant_args(self, term: NominalTerm) -> tuple[TypeTerm, ...]:
        """Return *term*'s canonical arguments at its declaration's relevant parameters."""
        canonical = cast(NominalTerm, self.canonical(term))
        return tuple(canonical.args[index] for index in self._relevant(term.nominal))

    def fields(self, term: NominalTerm) -> tuple[tuple[FieldShape, TypeTerm], ...]:
        """Return a record's fields, each with its type under *term*'s arguments."""
        cached = self._fields.get(term)
        if cached is None:
            cached = self._fields[term] = tuple(
                (shape_field, substitute_params(shape_field.type, term.args))
                for shape_field in self.record(term).fields
            )
        return cached

    def members(self, term: NominalTerm) -> tuple[NominalTerm, ...]:
        """Return an enum's member records under *term*'s arguments."""
        cached = self._members.get(term)
        if cached is None:
            cached = self._members[term] = tuple(
                NominalTerm(
                    member.nominal,
                    tuple(substitute_params(arg, term.args) for arg in member.args),
                )
                for member in self.enum(term).members
            )
        return cached

    def is_plain_enum(self, term: NominalTerm) -> bool:
        """Whether every member of enum *term* is fieldless."""
        return not any(self.record(member).fields for member in self.members(term))

    def references(self, term: TypeTerm) -> tuple[NominalTerm, ...]:
        """Return the canonical record/enum references that can affect *term*'s schema.

        A nominal is always relevant itself, but its arguments only where the declaration's
        parameter reaches its fields, so phantom arguments pull nothing in.
        """
        return tuple(
            cast(NominalTerm, self.canonical(ref))
            for ref in self._references(term)
            if not isinstance(self.shapes[ref.nominal], ExceptionShape)
        )

    def _references(self, term: TypeTerm) -> Iterable[NominalTerm]:
        if isinstance(term, NominalTerm):
            yield term
            for index in self._relevant(term.nominal):
                yield from self._references(term.args[index])
        elif isinstance(term, ArrayTerm):
            yield from self._references(term.elem)
        elif isinstance(term, DictTerm):
            yield from self._references(term.key)
            yield from self._references(term.value)


# ---------------------------------------------------------------------------
# Public entry points.
# ---------------------------------------------------------------------------


def derive_schema_and_decode(
    term: TypeTerm, shapes: Mapping[NominalId, NominalShape]
) -> tuple[dict[str, object], DecodePlan]:
    """Derive the JSON Schema and the decode plan for *term* from one shared recursion plan.

    A field with a constant default is dropped from its schema's ``required`` list and
    marked via ``FieldDecode.default_index`` in the decode plan.
    """
    world = _World(shapes)
    plan = _plan_types((term,), world)
    return _emit_schema_with_plan(term, world, plan), _build_decode_plan(term, world, plan)


def derive_schema_decode_and_tree(
    term: TypeTerm, shapes: Mapping[NominalId, NominalShape]
) -> tuple[dict[str, object], DecodePlan, TypeTree]:
    """Derive *term*'s JSON Schema, decode plan and ``TypeTree`` from one shared plan."""
    world = _World(shapes)
    plan = _plan_types((term,), world)
    return (
        _emit_schema_with_plan(term, world, plan),
        _build_decode_plan(term, world, plan),
        _build_type_tree(term, world, plan),
    )


def derive_descriptor(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> TypeDescriptor:
    """Derive the descriptor of the closed type *term*.

    Raises :class:`NoWireFormError` when *term* mentions ``unit`` in a wire position.
    ``unit`` itself is a descriptor without a wire form or decode recipe.
    """
    label = render_term(term, shapes)
    if isinstance(term, UnitTerm):
        return TypeDescriptor(
            label=label, codec="none", decode=None, target=_UNIT_TARGET, term=term
        )
    try:
        schema, decode_plan, tree = derive_schema_decode_and_tree(term, shapes)
    except NoWireFormError as error:
        raise NoWireFormError(f"type {label} has no JSON form: {error}") from None
    codec = select_codec(_kind(term, shapes))
    assert codec is not None, f"compiler bug: no codec for {label}"
    return TypeDescriptor(
        label=label,
        codec=codec,
        # Key-sorted: decode errors list in a canonical order.
        decode=DecodeRecipe(json.dumps(schema, sort_keys=True), decode_plan.root, decode_plan.defs),
        target=TargetContractRequest(json_schema=json.dumps(schema), type_tree=tree),
        term=term,
        structured_exec=_is_exec_result(term, shapes),
    )


def _is_exec_result(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> bool:
    if not isinstance(term, NominalTerm):
        return False
    shape = shapes[term.nominal]
    return isinstance(shape, RecordShape) and shape.exec_result


def _kind(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> str:
    """Return the checker kind name of a derivable *term* (what ``select_codec`` reads)."""
    if isinstance(term, ScalarTerm):
        return term.kind.value
    if isinstance(term, ArrayTerm):
        return "array"
    if isinstance(term, DictTerm):
        return "dict"
    return "record" if isinstance(shapes[cast(NominalTerm, term).nominal], RecordShape) else "enum"


# ---------------------------------------------------------------------------
# Schema emission.
# ---------------------------------------------------------------------------


def _emit_schema_with_plan(term: TypeTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Emit *term*'s JSON Schema (with ``$defs`` if *plan* has any) from an existing plan."""
    schema = _emit(term, world, plan)
    if plan.keys:
        schema = dict(schema)
        schema["$defs"] = {plan.keys[node]: _emit_body(node, world, plan) for node in plan.order}
    return schema


def _emit(term: TypeTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Emit *term*'s schema, ``$ref``-ing it out if it is hoisted."""
    return _emit_planned(
        term,
        world,
        plan,
        plan.schemas,
        lambda body_term: _emit_body(body_term, world, plan),
        schema_ref,
    )


def _emit_body(term: TypeTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Emit *term*'s own schema body once per plan, never ``$ref``-ing *term* itself."""
    body = plan.bodies.get(term)
    if body is None:
        body = plan.bodies[term] = _derive_body(term, world, plan)
    return body


def _derive_body(term: TypeTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    if isinstance(term, ScalarTerm):
        return _SCALAR_SCHEMAS[term.kind]()
    if isinstance(term, ArrayTerm):
        return {"type": "array", "items": _emit(term.elem, world, plan)}
    if isinstance(term, DictTerm):
        return _dict_schema(term, world, plan)
    if isinstance(term, NominalTerm):
        shape = world.shapes[term.nominal]
        if isinstance(shape, RecordShape):
            return _record_schema(term, world, plan)
        if isinstance(shape, EnumShape):
            return _enum_schema(term, world, plan)
    raise NoWireFormError(world.render(term))


def _stringified_key_schema(head: EncodeSchema) -> dict[str, object]:
    """``propertyNames`` constraint matching a stringified key's exact wire text.

    *head* is the key's own resolved encode-schema head, the SAME head ``dict_key_form``
    classified to choose this form.
    """
    if isinstance(head, ScalarEncode):
        if head.kind is ScalarKind.BOOL:
            return {"enum": ["true", "false"]}
        return {"pattern": JSON_NUMBER_TEXT_PATTERN}
    enum_head = cast(EnumEncode, head)
    return {"enum": [variant.json_name for variant in enum_head.variants]}


def _dict_key_head_and_form(
    key: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, EncodeSchema]
) -> tuple[EncodeSchema, EncodeSchema, DictKeyForm]:
    """Return a dict key's emitted encode schema, its resolved head and its ``DictKeyForm``.

    The one classification step shared by schema derivation and decode-plan emission, so
    both agree on every key's wire shape.
    """
    key_schema = _emit_encode(key, world, plan, memo)
    key_head = _key_head(key, key_schema, world, plan, memo)
    return key_schema, key_head, dict_key_form(key_head)


def _dict_schema(term: DictTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Derive a dict type's JSON Schema, branching on its key's ``DictKeyForm``."""
    value_schema = _emit(term.value, world, plan)
    _, key_head, form = _dict_key_head_and_form(term.key, world, plan, plan.encode_heads)
    if form is DictKeyForm.OBJECT_TEXT:
        return {"type": "object", "additionalProperties": value_schema}
    if form is DictKeyForm.OBJECT_STRINGIFIED:
        return {
            "type": "object",
            "propertyNames": _stringified_key_schema(key_head),
            "additionalProperties": value_schema,
        }
    return {
        "type": "array",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["key", "value"],
            "properties": {"key": _emit(term.key, world, plan), "value": value_schema},
        },
    }


def _record_properties(
    term: NominalTerm, world: _World, plan: _SchemaPlan
) -> tuple[list[str], dict[str, object]]:
    """Build one record/member's ``required``+``properties`` pair, JSON-keyed.

    A field with a constant default is dropped from ``required``.  Shared by records and
    enum members, which each own their object's envelope (``$case`` for a variant).
    """
    required: list[str] = []
    properties: dict[str, object] = {}
    for shape_field, field_type in world.fields(term):
        field_schema = _emit(field_type, world, plan)
        if shape_field.doc is not None:
            field_schema = {**field_schema, "description": shape_field.doc}
        properties[shape_field.json_name] = field_schema
        if not shape_field.has_default:
            required.append(shape_field.json_name)
    return required, properties


def _record_schema(term: NominalTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Derive the JSON Schema for a record type, keyed by its effective JSON field names."""
    required, properties = _record_properties(term, world, plan)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _enum_schema(term: NominalTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Derive the JSON Schema for an enum type.

    Each variant becomes a ``oneOf`` alternative whose ``"$case"`` const is the member's
    effective JSON tag.  A plain enum's value is its member's tag string, so its
    alternatives are ``const`` tags, collapsing to one ``enum`` list when no member is
    documented.
    """
    members = world.members(term)
    if not world.is_plain_enum(term):
        return {"oneOf": [_variant_schema(member, world, plan) for member in members]}
    alternatives = [_plain_variant_schema(member, world) for member in members]
    if any("description" in alternative for alternative in alternatives):
        return {"oneOf": alternatives}
    return {"enum": [alternative["const"] for alternative in alternatives]}


def _plain_variant_schema(member: NominalTerm, world: _World) -> dict[str, object]:
    """Emit one plain-enum member's alternative: its ``const`` tag, documented when it has a doc."""
    shape = world.record(member)
    schema: dict[str, object] = {"const": shape.json_tag}
    if shape.doc is not None:
        schema["description"] = shape.doc
    return schema


def _variant_schema(member: NominalTerm, world: _World, plan: _SchemaPlan) -> dict[str, object]:
    """Emit one enum member's ``oneOf`` alternative once per plan."""
    cached = plan.variants.get(member)
    if cached is not None:
        return cached
    shape = world.record(member)
    required_fields, field_properties = _record_properties(member, world, plan)
    variant_schema: dict[str, object] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["$case", *required_fields],
        "properties": {"$case": {"const": shape.json_tag}, **field_properties},
    }
    if shape.doc is not None:
        variant_schema["description"] = shape.doc
    plan.variants[member] = variant_schema
    return variant_schema


# ---------------------------------------------------------------------------
# Recursion planning: the concrete instantiation graph, its SCCs, and the
# deterministic $defs key scheme.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _SchemaPlan:
    """Which concrete instantiations reachable from one root get their own ``$defs`` entry.

    ``hoisted`` -- every instantiation emitted once into ``$defs`` and referenced
    everywhere it occurs.  An instantiation is hoisted when it is recursive FOR THIS ROOT
    (in a non-trivial strongly-connected component of the root's own instantiation graph,
    or with a self-loop), where a reference is the only way to emit it at all, or when it
    occurs more than once, where sharing one body keeps the emitted document proportional
    to the number of distinct instantiations instead of the number of paths that reach
    them.  ``order`` -- those instantiations in first-encounter (breadth-first) order, the
    order ``$defs`` entries are built in and key collisions are resolved in.  ``keys`` --
    each hoisted instantiation's ``$defs`` key (see :func:`_assign_defs_keys`).
    ``schemas``/``bodies``/``variants`` memoize the schema fragments emitted under this
    plan.  ``encode_heads`` memoizes each dict key's emitted encode schema, and
    ``hoisted_bodies`` each hoisted instantiation's resolved encode-schema body (see
    :func:`_hoisted_body`), so a key's body, needed to classify its ``DictKeyForm``, is
    built at most once per plan.
    """

    hoisted: frozenset[Instantiation]
    order: tuple[Instantiation, ...]
    keys: dict[Instantiation, str] = field(default_factory=dict)
    schemas: dict[TypeTerm, dict[str, object]] = field(default_factory=dict)
    bodies: dict[TypeTerm, dict[str, object]] = field(default_factory=dict)
    variants: dict[NominalTerm, dict[str, object]] = field(default_factory=dict)
    encode_heads: dict[TypeTerm, EncodeSchema] = field(default_factory=dict)
    hoisted_bodies: dict[Instantiation, EncodeSchema] = field(default_factory=dict)


def _plan_types(types: Iterable[TypeTerm], world: _World) -> _SchemaPlan:
    """Build one shared recursion plan spanning every term in *types*."""
    order, adjacency, occurrences = _build_instantiation_plan(types, world)
    if not adjacency:
        return _SchemaPlan(hoisted=frozenset(), order=())
    components = sccs(adjacency, key=lambda node: _instantiation_sort_key(node, world))
    hoisted: set[Instantiation] = {node for node, count in occurrences.items() if count > 1}
    for component in components:
        if len(component) > 1:
            hoisted.update(component)
        elif component[0] in adjacency[component[0]]:
            hoisted.add(component[0])
    hoisted_order = tuple(node for node in order if node in hoisted)
    return _SchemaPlan(
        hoisted=frozenset(hoisted),
        order=hoisted_order,
        keys=_assign_defs_keys(hoisted_order, world),
    )


def _build_instantiation_plan(
    roots: Iterable[TypeTerm], world: _World
) -> tuple[
    tuple[Instantiation, ...],
    dict[Instantiation, frozenset[Instantiation]],
    dict[Instantiation, int],
]:
    """Breadth-first expand the concrete record/enum instantiation graph reachable from *roots*.

    Nodes are canonical nominal terms; an edge from a node to another is a nominal
    occurring anywhere in the node's OWN substituted fields (including nested under
    ``array``/``dict`` or in another reference's own arguments).  Returns ``(order,
    adjacency, occurrences)``: *order* is first-encounter (BFS) order, used for
    deterministic ``$defs`` key assignment; *adjacency* maps each reached node to its
    direct neighbours; *occurrences* counts how many times each node is referenced across
    the roots and every expanded node's own fields, WITH multiplicity.
    """
    order: list[Instantiation] = []
    adjacency: dict[Instantiation, frozenset[Instantiation]] = {}
    occurrences: dict[Instantiation, int] = {}
    seen: set[Instantiation] = set()
    root_refs = [ref for root in roots for ref in world.references(root)]
    for ref in root_refs:
        occurrences[ref] = occurrences.get(ref, 0) + 1
    queue: deque[Instantiation] = deque(root_refs)
    while queue:
        node = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        order.append(node)
        references = _direct_references(node, world)
        for ref in references:
            occurrences[ref] = occurrences.get(ref, 0) + 1
        neighbours = frozenset(references)
        adjacency[node] = neighbours
        # Sorted, never frozenset-iteration order: that depends on per-process string-hash
        # randomization, and this order drives both the $defs insertion order and the
        # numeric-suffix collision tiebreak in _assign_defs_keys.
        unseen: list[Instantiation] = [n for n in neighbours if n not in seen]
        unseen.sort(key=lambda n: _instantiation_sort_key(n, world))
        queue.extend(unseen)
    return tuple(order), adjacency, occurrences


def _direct_references(node: Instantiation, world: _World) -> tuple[Instantiation, ...]:
    """Return every instantiation named in *node*'s own fields/variants, with repeats."""
    if isinstance(world.shapes[node.nominal], RecordShape):
        field_types = [field_type for _, field_type in world.fields(node)]
    else:
        field_types = [
            field_type for member in world.members(node) for _, field_type in world.fields(member)
        ]
    return tuple(ref for field_type in field_types for ref in world.references(field_type))


def _instantiation_sort_key(node: Instantiation, world: _World) -> tuple[object, ...]:
    """Deterministic sort key for :func:`~agnette.util.graph.sccs`, never object identity.

    Ends in the declaration identity: two distinct declarations can share every other
    component (a REPL redeclaration mints a fresh identity for the same name path).
    """
    display = world.shapes[node.nominal].display
    return (
        display.module_id.segments,
        display.scope_path,
        display.name,
        tuple(world.render(arg) for arg in node.args),
        node.nominal.value,
    )


# JSON-Schema-safe `$defs` key characters: letters, digits, ``_``, ``.``, ``-``.  Any run
# of other characters (brackets, commas, spaces, the ``::`` module-qualifier separator)
# becomes a single ``_`` separator.
_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")


def sanitize_defs_key(raw: str) -> str:
    """Return *raw* in the ``$defs`` key alphabet, unsafe runs collapsed to ``_``."""
    return _UNSAFE_KEY_CHARS.sub("_", raw).strip("_")


def _bare_display(node: Instantiation, world: _World) -> str:
    """*node*'s display form WITHOUT its module qualifier (bare name[, relevant args])."""
    name = world.shapes[node.nominal].display.scoped_name
    args = world.relevant_args(node)
    if args:
        return f"{name}[{', '.join(world.render(arg) for arg in args)}]"
    return name


def _assign_defs_keys(order: tuple[Instantiation, ...], world: _World) -> dict[Instantiation, str]:
    """Assign each hoisted instantiation in *order* a deterministic, collision-free key.

    Base key: the sanitized bare display form (``Tree``, ``Tree_int``).  If two DISTINCT
    instantiations sanitize to the same bare key, BOTH are promoted to their
    module-qualified form (``mod/sub.Tree``).  Any collision still remaining (e.g. two
    same-module instantiations whose argument lists sanitize identically) is broken by a
    numeric suffix in first-encounter order.
    """
    bare = {node: sanitize_defs_key(_bare_display(node, world)) for node in order}
    bare_counts: dict[str, int] = {}
    for key in bare.values():
        bare_counts[key] = bare_counts.get(key, 0) + 1
    candidates: dict[Instantiation, str] = {}
    for node in order:
        module_id = world.shapes[node.nominal].display.module_id
        if bare_counts[bare[node]] > 1 and not module_id.is_entry:
            qualified = f"{module_id.path_str()}.{_bare_display(node, world)}"
            candidates[node] = sanitize_defs_key(qualified)
        else:
            candidates[node] = bare[node]
    used: set[str] = set()
    assigned: dict[Instantiation, str] = {}
    for node in order:
        key = candidates[node]
        if key in used:
            suffix = 2
            while f"{key}_{suffix}" in used:
                suffix += 1
            key = f"{key}_{suffix}"
        used.add(key)
        assigned[node] = key
    return assigned


def _emit_planned[S](
    term: TypeTerm,
    world: _World,
    plan: _SchemaPlan,
    memo: dict[TypeTerm, S],
    body: Callable[[TypeTerm], S],
    ref: Callable[[str], S],
) -> S:
    """Emit *term* once per plan: a *ref* to its ``$defs`` key when hoisted, else its *body*."""
    schema_term = world.canonical(term)
    cached = memo.get(schema_term)
    if cached is not None:
        return cached
    emitted = ref(plan.keys[schema_term]) if schema_term in plan.hoisted else body(schema_term)
    memo[schema_term] = emitted
    return emitted


# ---------------------------------------------------------------------------
# Decode plan.
# ---------------------------------------------------------------------------


def _emit_field_decodes(
    term: NominalTerm, world: _World, emit_field: Callable[[TypeTerm], DecodeSchema]
) -> tuple[FieldDecode, ...]:
    """Build one record/member's field decoders via *emit_field*, JSON-keyed and zoned.

    ``default_index`` is the field's position when it carries a declared default.
    """
    return tuple(
        FieldDecode(
            shape_field.name,
            shape_field.json_name,
            emit_field(field_type),
            zone=shape_field.zone,
            alias=shape_field.alias,
            aliases=shape_field.aliases,
            default_index=index if shape_field.has_default else None,
        )
        for index, (shape_field, field_type) in enumerate(world.fields(term))
    )


def _build_decode_plan(term: TypeTerm, world: _World, plan: _SchemaPlan) -> DecodePlan:
    """Build *term*'s ``DecodePlan`` (root + ``$defs`` entries) from an existing plan."""
    memo: dict[TypeTerm, DecodeSchema] = {}
    root = _emit_decode(term, world, plan, memo)
    defs = tuple(
        (plan.keys[node], _emit_decode_body(node, world, plan, memo)) for node in plan.order
    )
    return DecodePlan(root=root, defs=defs)


def _emit_decode(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, DecodeSchema]
) -> DecodeSchema:
    return _emit_planned(
        term,
        world,
        plan,
        memo,
        lambda body_term: _emit_decode_body(body_term, world, plan, memo),
        RefDecode,
    )


def _emit_decode_body(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, DecodeSchema]
) -> DecodeSchema:
    """Emit *term*'s own decode schema body, never ``RefDecode``-ing *term* itself."""
    if isinstance(term, ScalarTerm):
        return ScalarDecode(term.kind)
    if isinstance(term, ArrayTerm):
        return ArrayDecode(_emit_decode(term.elem, world, plan, memo))
    if isinstance(term, DictTerm):
        _, _, form = _dict_key_head_and_form(term.key, world, plan, plan.encode_heads)
        return DictDecode(
            form,
            _emit_decode(term.key, world, plan, memo),
            _emit_decode(term.value, world, plan, memo),
        )
    # The schema pass has already rejected every other term.
    assert isinstance(term, NominalTerm)
    shape = world.shapes[term.nominal]
    if isinstance(shape, RecordShape):
        return RecordDecode(
            nominal=term.nominal,
            display_name=shape.display.scoped_name,
            fields=_emit_field_decodes(
                term, world, lambda ftype: _emit_decode(ftype, world, plan, memo)
            ),
            name=shape.display.name,
            alias=shape.alias,
            aliases=shape.aliases,
        )
    enum = world.enum(term)
    return EnumDecode(
        nominal=term.nominal,
        display_name=enum.display.scoped_name,
        variants=tuple(
            _variant_decode(member, world, plan, memo) for member in world.members(term)
        ),
        name=enum.display.name,
        host_agent=enum.host_agent,
    )


def _variant_decode(
    member: NominalTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, DecodeSchema]
) -> VariantDecode:
    shape = world.record(member)
    return VariantDecode(
        name=shape.display.name,
        json_name=shape.json_tag,
        nominal=member.nominal,
        display_name=shape.display.scoped_name,
        fields=_emit_field_decodes(
            member, world, lambda ftype: _emit_decode(ftype, world, plan, memo)
        ),
        alias=shape.alias,
        aliases=shape.aliases,
    )


# ---------------------------------------------------------------------------
# Type tree.
# ---------------------------------------------------------------------------


def _build_type_tree(term: TypeTerm, world: _World, plan: _SchemaPlan) -> TypeTree:
    """Build *term*'s ``TypeTree`` (root + ``defs``) from an existing plan."""
    memo: dict[TypeTerm, TypeTreeEntry] = {}
    return TypeTree(
        root=_emit_tree(term, world, plan, memo),
        defs=tuple(
            (plan.keys[node], _emit_tree_body(node, world, plan, memo)) for node in plan.order
        ),
    )


def _emit_tree(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, TypeTreeEntry]
) -> TypeTreeEntry:
    return _emit_planned(
        term,
        world,
        plan,
        memo,
        lambda body_term: _emit_tree_body(body_term, world, plan, memo),
        TypeNodeRef,
    )


def _emit_tree_body(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, TypeTreeEntry]
) -> TypeNode:
    """Emit *term*'s own tree node, never ``TypeNodeRef``-ing *term* itself."""
    schema = json.dumps(_emit_body(term, world, plan))
    label = world.render(term)
    if isinstance(term, ArrayTerm):
        return TypeNode(
            TypeNodeKind.ARRAY, label, schema, items=_emit_tree(term.elem, world, plan, memo)
        )
    if isinstance(term, DictTerm):
        return TypeNode(
            TypeNodeKind.DICT,
            label,
            schema,
            keys=_emit_tree(term.key, world, plan, memo),
            values=_emit_tree(term.value, world, plan, memo),
        )
    if isinstance(term, NominalTerm):
        if isinstance(world.shapes[term.nominal], RecordShape):
            return _nominal_tree_node(
                TypeNodeKind.RECORD,
                term,
                schema,
                world,
                fields=_emit_tree_fields(term, world, plan, memo),
            )
        plain = world.is_plain_enum(term)
        return _nominal_tree_node(
            TypeNodeKind.ENUM,
            term,
            schema,
            world,
            members=tuple(
                (
                    world.record(member).json_tag,
                    _nominal_tree_node(
                        TypeNodeKind.MEMBER,
                        member,
                        json.dumps(
                            _plain_variant_schema(member, world)
                            if plain
                            else _variant_schema(member, world, plan)
                        ),
                        world,
                        fields=_emit_tree_fields(member, world, plan, memo),
                    ),
                )
                for member in world.members(term)
            ),
        )
    # The schema emitter above has already rejected every non-data term but scalars.
    return TypeNode(_SCALAR_NODE_KINDS[cast(ScalarTerm, term).kind], label, schema)


def _nominal_tree_node(
    kind: TypeNodeKind,
    term: NominalTerm,
    schema: str,
    world: _World,
    *,
    fields: tuple[TypeNodeField, ...] = (),
    members: tuple[tuple[str, TypeNode], ...] = (),
) -> TypeNode:
    """Build a record, enum, or member node carrying its declaration's doc and identity."""
    return TypeNode(
        kind,
        world.render(term),
        schema,
        doc=cast("RecordShape | EnumShape", world.shapes[term.nominal]).doc,
        nominal=term.nominal,
        fields=fields,
        members=members,
    )


def _emit_tree_fields(
    term: NominalTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, TypeTreeEntry]
) -> tuple[TypeNodeField, ...]:
    """Build one record/member's field entries, JSON-keyed and documented."""
    return tuple(
        TypeNodeField(
            shape_field.name,
            shape_field.json_name,
            shape_field.doc,
            _emit_tree(field_type, world, plan, memo),
        )
        for shape_field, field_type in world.fields(term)
    )


# ---------------------------------------------------------------------------
# Encode plans.
# ---------------------------------------------------------------------------


def _emit_field_encodes(
    term: NominalTerm, world: _World, emit_field: Callable[[TypeTerm], EncodeSchema]
) -> tuple[FieldEncode, ...]:
    """Build one record/member's field encoders via *emit_field*, JSON-keyed."""
    return tuple(
        FieldEncode(shape_field.name, shape_field.json_name, emit_field(field_type))
        for shape_field, field_type in world.fields(term)
    )


def derive_finite_encode_plan(
    term: TypeTerm, shapes: Mapping[NominalId, NominalShape]
) -> EncodePlan:
    """Compile a plan over the concrete instantiations a finite source reaches.

    The plan follows the same concrete-instantiation recursion graph as decode planning,
    but is independent of JSON Schema emission.  It accepts exceptions because ``as json``
    may serialize their fields although exceptions are not JSON decode targets.
    """
    world = _World(shapes)
    plan = _plan_types((term,), world)
    # One memo per plan: a type reachable by several paths is emitted once and its encoder
    # shared, so plan size follows the number of distinct instantiations.
    memo: dict[TypeTerm, EncodeSchema] = {}
    return EncodePlan(
        root=_emit_encode(term, world, plan, memo),
        definitions=tuple(
            EncodeDefinition(plan.keys[node], 0, _hoisted_body(node, world, plan, memo))
            for node in plan.order
        ),
    )


def _template_key(nominal: NominalId) -> str:
    """Key a declaration template's definition in a growing plan.

    A growing plan has no JSON Schema counterpart, so this key is internal and need only
    be deterministic and collision-free per declaration.
    """
    return f"n{nominal.value}"


def derive_template_encode_plan(
    term: TypeTerm, shapes: Mapping[NominalId, NominalShape]
) -> EncodePlan:
    """Compile a finite declaration-template plan for a growing JSON source.

    Concrete instantiations such as ``Perfect[Pair[T, T]]`` grow without a finite closure,
    but their declaration templates are finite.  Every definition is one declaration's
    template, keyed by its identity and taking one parameter per schema-relevant type
    parameter; each reference binds those parameters at the point of use.
    """
    world = _World(shapes)
    definitions: dict[NominalId, EncodeDefinition] = {}
    in_progress: set[NominalId] = set()

    def emit(current: TypeTerm, parameters: Mapping[int, int]) -> EncodeSchema:
        if isinstance(current, ScalarTerm):
            return ScalarEncode(current.kind)
        if isinstance(current, ArrayTerm):
            return ArrayEncode(emit(current.elem, parameters))
        if isinstance(current, DictTerm):
            key_schema = emit(current.key, parameters)
            value_schema = emit(current.value, parameters)
            return DictEncode(key_schema, value_schema)
        if isinstance(current, ParamTerm):
            return TypeParameterEncode(parameters[current.index])
        if isinstance(current, NominalTerm):
            if isinstance(shapes[current.nominal], ExceptionShape):
                return ExceptionEncode(current.nominal)
            ensure_definition(current.nominal)
            return RefEncode(
                _template_key(current.nominal),
                tuple(emit(arg, parameters) for arg in world.relevant_args(current)),
            )
        raise NoWireFormError(world.render(current))

    def ensure_definition(nominal: NominalId) -> None:
        if nominal in definitions or nominal in in_progress:
            return
        # Marked in-progress (not yet registered) so a recursive template can refer to
        # itself while its body is being compiled.
        in_progress.add(nominal)
        shape = cast("RecordShape | EnumShape", shapes[nominal])
        # Only the declaration's schema-relevant parameters get a slot.
        parameters = {index: slot for slot, index in enumerate(shape.relevant)}
        template = NominalTerm(nominal, tuple(ParamTerm(i) for i in range(shape.param_count)))
        if isinstance(shape, RecordShape):
            body: EncodeSchema = RecordEncode(
                nominal, _emit_field_encodes(template, world, lambda ft: emit(ft, parameters))
            )
        else:
            body = EnumEncode(
                nominal,
                tuple(
                    VariantEncode(
                        name=world.record(member).display.name,
                        json_name=world.record(member).json_tag,
                        nominal=member.nominal,
                        fields=_emit_field_encodes(member, world, lambda ft: emit(ft, parameters)),
                    )
                    for member in world.members(template)
                ),
            )
        definitions[nominal] = EncodeDefinition(_template_key(nominal), len(parameters), body)
        in_progress.discard(nominal)

    root = emit(term, {})
    return EncodePlan(root=root, definitions=tuple(definitions.values()))


def _emit_encode(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, EncodeSchema]
) -> EncodeSchema:
    """Emit *term*'s encoder, referencing recursive bodies through ``defs``."""
    return _emit_planned(
        term,
        world,
        plan,
        memo,
        lambda body_term: _emit_encode_body(body_term, world, plan, memo),
        RefEncode,
    )


def _hoisted_body(
    node: Instantiation, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, EncodeSchema]
) -> EncodeSchema:
    """Return *node*'s own resolved encode-schema body, built at most once per plan.

    *node* is always hoisted (a ``RefEncode`` names it), so its body cannot itself be
    reached again from within its own construction: any self/mutual reference to it is
    emitted as the SAME ``RefEncode``.  A dict key is ``Hashable``, so its body holds no
    ``DictTerm`` field anywhere in its own structure; building one body here therefore
    never re-enters ``_hoisted_body`` to resolve some OTHER key's head.
    """
    cached = plan.hoisted_bodies.get(node)
    if cached is not None:
        return cached
    body = _emit_encode_body(node, world, plan, memo)
    plan.hoisted_bodies[node] = body
    return body


def _key_head(
    dict_key: TypeTerm,
    key_schema: EncodeSchema,
    world: _World,
    plan: _SchemaPlan,
    memo: dict[TypeTerm, EncodeSchema],
) -> EncodeSchema:
    """Resolve a dict key's already-emitted *key_schema* to its concrete, non-ref head.

    A hoisted key emits as a ``RefEncode``; its body, the head ``dict_key_form``
    classifies, comes from :func:`_hoisted_body`.
    """
    return (
        _hoisted_body(cast(Instantiation, world.canonical(dict_key)), world, plan, memo)
        if isinstance(key_schema, RefEncode)
        else key_schema
    )


def _emit_encode_body(
    term: TypeTerm, world: _World, plan: _SchemaPlan, memo: dict[TypeTerm, EncodeSchema]
) -> EncodeSchema:
    """Emit a non-reference encoder body for one static type."""
    if isinstance(term, ScalarTerm):
        return ScalarEncode(term.kind)
    if isinstance(term, ArrayTerm):
        return ArrayEncode(_emit_encode(term.elem, world, plan, memo))
    if isinstance(term, DictTerm):
        return DictEncode(
            _emit_encode(term.key, world, plan, memo), _emit_encode(term.value, world, plan, memo)
        )
    if isinstance(term, NominalTerm):
        shape = world.shapes[term.nominal]
        if isinstance(shape, ExceptionShape):
            return ExceptionEncode(term.nominal)
        if isinstance(shape, RecordShape):
            return RecordEncode(
                nominal=term.nominal,
                fields=_emit_field_encodes(
                    term, world, lambda ftype: _emit_encode(ftype, world, plan, memo)
                ),
            )
        return EnumEncode(
            nominal=term.nominal,
            variants=tuple(
                VariantEncode(
                    name=world.record(member).display.name,
                    json_name=world.record(member).json_tag,
                    nominal=member.nominal,
                    fields=_emit_field_encodes(
                        member, world, lambda ftype: _emit_encode(ftype, world, plan, memo)
                    ),
                )
                for member in world.members(term)
            ),
        )
    raise NoWireFormError(world.render(term))
