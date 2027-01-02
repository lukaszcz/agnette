"""Compile-time adapter onto the term-based wire-format derivation.

A checker :class:`~agnette.agl.semantics.types.Type` and its
:class:`~agnette.agl.semantics.type_table.TypeTable` become a runtime-neutral term plus
the shapes of the nominals it reaches (:mod:`agnette.agl.semantics.shapes`); the one
derivation in :mod:`agnette.agl.type_derivation` then produces the JSON Schema, decode plan,
``TypeTree`` and encode plans.

:func:`build_type_descriptor`, :func:`derive_schema_and_decode` and
:func:`build_encode_plan` keep their checker-type signatures, and the host-parameter
decoders are built here from the same derivation.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from typing import cast

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.contracts import (
    DecodePlan,
    EncodePlan,
    ExceptionFieldEncode,
    ParamDecoder,
    TypeDescriptor,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import EnumShape, RecordShape, render_term
from agnette.agl.semantics.engine_keys import ENGINE_KEY_TYPES
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import (
    DeclarationNames,
    DeclId,
    TypeDef,
    TypeTable,
    create_seeded_type_table,
    is_json_convertible,
    no_builtin_given,
    satisfies,
)
from agnette.agl.semantics.types import (
    ExceptionType,
    Type,
    is_standard_option_enum,
    is_standard_optional_enum,
)
from agnette.agl.type_derivation import (
    derive_descriptor,
    derive_finite_encode_plan,
    derive_template_encode_plan,
)
from agnette.agl.type_derivation import (
    derive_schema_and_decode as _derive_schema_and_decode,
)


def derive_schema_and_decode(
    typ: Type, type_table: TypeTable
) -> tuple[dict[str, object], DecodePlan]:
    """Derive the JSON Schema and the decode plan for *typ* from one shared recursion plan."""
    builder = ShapeBuilder(type_table)
    term = builder.term(typ)
    return _derive_schema_and_decode(term, builder.closure([term]))


def build_encode_plan(typ: Type, builder: ShapeBuilder) -> EncodePlan:
    """Compile a checker ``Type`` into the typeless JSON encode plan for it.

    A type with a finite instantiation closure gets a plan over its concrete
    instantiations, any other a plan over declaration templates.
    """
    term = builder.term(typ)
    shapes = builder.closure([term])
    if builder.type_table.has_finite_schema(typ):
        return derive_finite_encode_plan(term, shapes)
    return derive_template_encode_plan(term, shapes)


class ExceptionFieldEncodes:
    """Compiles exception field encodes, each exception extending its base's.

    An exception's entries are its base chain's, base first, then its own
    (the entries ``ExceptionEncode`` selects). Each field's JSON name is its
    effective external name (``@json-name`` ?? ``@name`` ?? declared),
    covering every field so no two can collide. A field with no JSON form
    carries no plan: a cast of it fails, and an uncaught-exception report
    falls back to the value-directed walk (see ``runtime.serialize``).

    Every distinct type's plan is compiled once, every distinct ``(field, JSON
    name, type)`` entry is built once, and every exception is built from its
    base's entries, so compiling a whole hierarchy costs work proportional to
    its declared fields plus one flat tuple copy per exception.
    """

    def __init__(self, builder: ShapeBuilder) -> None:
        self._builder = builder
        self._entries: dict[tuple[str, str, Type], ExceptionFieldEncode] = {}
        self._plans: dict[Type, EncodePlan | None] = {}
        self._by_decl: dict[DeclId, tuple[ExceptionFieldEncode, ...]] = {}

    def _plan(self, field_type: Type) -> EncodePlan | None:
        if field_type not in self._plans:
            self._plans[field_type] = (
                build_encode_plan(field_type, self._builder)
                if is_json_convertible(field_type, self._builder.type_table)
                else None
            )
        return self._plans[field_type]

    def _encode(self, field: tuple[str, str, Type]) -> ExceptionFieldEncode:
        entry = self._entries.get(field)
        if entry is None:
            field_name, json_name, field_type = field
            entry = self._entries[field] = ExceptionFieldEncode(
                field_name, json_name, self._plan(field_type)
            )
        return entry

    def of(self, handle: ExceptionType) -> tuple[ExceptionFieldEncode, ...]:
        """Return *handle*'s flattened field encodes."""
        table = self._builder.type_table

        def extend(
            base: tuple[ExceptionFieldEncode, ...],
            link: TypeDef,
            own: tuple[tuple[str, str, Type], ...],
        ) -> tuple[ExceptionFieldEncode, ...]:
            return (*base, *map(self._encode, own))

        return table.extend_exception_chain(
            table.exception_def(handle),
            built=lambda link: self._by_decl.get(link.decl_node_id),
            empty=(),
            extend=extend,
            keep=lambda link, entries: self._by_decl.__setitem__(link.decl_node_id, entries),
        )


def build_type_descriptor(target: Type, builder: ShapeBuilder) -> TypeDescriptor:
    """Build the descriptor of the closed type *target*."""
    term = builder.term(target)
    display = builder.display_term(target)
    return derive_descriptor(term, builder.closure([term, display]), display)


def build_param_decoder(
    typ: Type, builder: ShapeBuilder, *, label: str | None = None
) -> ParamDecoder:
    """Compile a checker ``Type`` into the typeless ``ParamDecoder`` used to
    decode one host-supplied entry parameter.

    Single source of the param-decoder shape, shared by the lowerer (which
    embeds it in each ``IrProgramParam.external_decoder``)
    and the host engine-config decode path
    (:func:`agnette.agl.runtime.engine_config.decode_engine_raw`).  A textual raw
    value is read through the shared host-text dispatch
    (``runtime.value_decode.host_text_to_json``), which derives ``text``-verbatim
    and standard-``Agent`` handling from ``decode`` itself; every other type
    round-trips through the canonical JSON boundary
    (:func:`~agnette.agl.type_derivation.derive_descriptor`: schema validation, then the
    typeless decode walk).
    *builder* resolves record/enum shapes. *label* names the type to the host, its
    runtime name when omitted. A type that is not ``Decodable``, or has no finite schema,
    gets no decode plan.
    """
    table = builder.type_table
    if (
        not satisfies(typ, BuiltinTrait.DECODABLE, table, no_builtin_given)
        or table.no_finite_schema_reason(typ) is not None
    ):
        if label is None:
            label = render_term(builder.display_term(typ), builder.world.shapes)
        return ParamDecoder(
            target_type_label=label,
            json_schema="",
            decode=None,
            envelopes=_optional_envelopes(typ, builder),
        )
    descriptor = build_type_descriptor(typ, builder)
    recipe = descriptor.decode
    assert recipe is not None, f"compiler bug: parameter type {descriptor.label} has no decoder"
    return ParamDecoder(
        target_type_label=descriptor.label if label is None else label,
        json_schema=recipe.json_schema,
        decode=recipe.decode,
        defs=recipe.defs,
        envelopes=_optional_envelopes(typ, builder),
    )


def _optional_envelopes(typ: Type, builder: ShapeBuilder) -> tuple[tuple[str, NominalId], ...]:
    """Return each ``$case`` and member of *typ*, if it is an ``Option``/``Optional``."""
    if not (is_standard_option_enum(typ) or is_standard_optional_enum(typ)):
        return ()
    shapes = builder.world.shapes
    enum = cast(EnumShape, shapes[NominalId(typ.decl_id)])
    return tuple(
        (cast(RecordShape, shapes[member.nominal]).json_tag, member.nominal)
        for member in enum.members
    )


def engine_setting_decoders(names: Mapping[DeclId, DeclarationNames]) -> dict[str, ParamDecoder]:
    """Compile every engine setting's decoder onto the standard identity.

    *names* are the loaded ``builtin`` declarations' spellings
    (:func:`~agnette.agl.typecheck.builtin_contracts.loaded_builtin_names`); empty when no
    standard library is loaded.
    """
    return dict(_engine_setting_decoders(frozenset(names.items())))


_EngineNames = frozenset[tuple[DeclId, DeclarationNames]]


def _compile_engine_setting_decoders(names: _EngineNames) -> tuple[tuple[str, ParamDecoder], ...]:
    """Compile the decoders once per distinct spelling set; they are immutable."""
    builder = ShapeBuilder(create_seeded_type_table(dict(names)))
    return tuple(
        (name, build_param_decoder(key_type, builder))
        for name, key_type in ENGINE_KEY_TYPES.items()
    )


_engine_setting_decoders = cast(
    Callable[[_EngineNames], tuple[tuple[str, ParamDecoder], ...]],
    functools.lru_cache(maxsize=8)(_compile_engine_setting_decoders),
)
