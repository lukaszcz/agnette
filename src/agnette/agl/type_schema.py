"""Compile-time adapter onto the term-based wire-format derivation.

A checker :class:`~agnette.agl.semantics.types.Type` and its
:class:`~agnette.agl.semantics.type_table.TypeTable` become a runtime-neutral term plus
the shapes of the nominals it reaches (:class:`ShapeBuilder`); the one derivation in
:mod:`agnette.agl.type_derivation` then produces the JSON Schema, decode plan, ``TypeTree``
and encode plans.  The shapes record everything the derivation reads from the table:
field and member types as terms over the declaration's own parameters, JSON names, zones,
default presence, docs, external names, schema-relevant parameters and display data.

:func:`build_type_descriptor`, :func:`derive_schema_and_decode` and
:func:`build_encode_plan` keep their checker-type signatures, and the host-parameter
decoders are built here from the same derivation.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import assert_never, cast

from agnette.agl.ir.contracts import (
    DecodePlan,
    EncodePlan,
    ExceptionFieldEncode,
    ParamDecoder,
    TypeDescriptor,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import (
    ArrayTerm,
    DictTerm,
    EnumMember,
    EnumShape,
    ExceptionShape,
    FieldShape,
    FunctionTerm,
    NominalDisplay,
    NominalShape,
    NominalTerm,
    OpaqueTerm,
    ParamTerm,
    RecordShape,
    ScalarKind,
    ScalarTerm,
    TraitTerm,
    TypeTerm,
    UnitTerm,
    free_nominals,
    shape_nominals,
)
from agnette.agl.semantics.engine_keys import ENGINE_KEY_TYPES
from agnette.agl.semantics.external_names import NO_EXTERNAL_NAME
from agnette.agl.semantics.type_table import (
    DeclarationNames,
    DeclId,
    TypeDef,
    TypeTable,
    create_seeded_type_table,
    is_json_convertible,
)
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    BottomType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    UnitType,
    is_standard_agent_enum,
    runtime_label,
    spells_bare,
)
from agnette.agl.type_derivation import (
    derive_descriptor,
    derive_finite_encode_plan,
    derive_template_encode_plan,
)
from agnette.agl.type_derivation import (
    derive_schema_and_decode as _derive_schema_and_decode,
)

_SCALARS: dict[type[Type], ScalarKind] = {
    TextType: ScalarKind.TEXT,
    IntType: ScalarKind.INT,
    DecimalType: ScalarKind.DECIMAL,
    BoolType: ScalarKind.BOOL,
    JsonType: ScalarKind.JSON,
}


class ShapeBuilder:
    """Turns checker types into terms and collects the shapes of the nominals they reach.

    Shapes are built once per declaration and memoised, so one builder serves every type of
    a lowering pass.
    """

    def __init__(self, type_table: TypeTable) -> None:
        self._table = type_table
        self._shapes: dict[NominalId, NominalShape] = {}

    @property
    def type_table(self) -> TypeTable:
        """The table the shapes are read from."""
        return self._table

    def term(self, typ: Type, leaves: dict[str, int] | None = None) -> TypeTerm:
        """Return *typ* as a term.

        A type variable becomes the parameter leaf *leaves* maps its name to; a name not
        yet in *leaves* is numbered next, so leaves number in order of first occurrence.
        """
        if isinstance(typ, ArrayType):
            return ArrayTerm(self.term(typ.elem, leaves))
        if isinstance(typ, DictType):
            return DictTerm(self.term(typ.key, leaves), self.term(typ.value, leaves))
        if isinstance(typ, (RecordType, EnumType)):
            return NominalTerm(
                NominalId(typ.decl_id), tuple(self.term(arg, leaves) for arg in typ.type_args)
            )
        if isinstance(typ, ExceptionType):
            return NominalTerm(NominalId(typ.decl_id))
        if isinstance(typ, UnitType):
            return UnitTerm()
        if isinstance(typ, TypeVarType):
            assert leaves is not None, f"compiler bug: free type variable {typ.name}"
            return ParamTerm(leaves.setdefault(typ.name, len(leaves)))
        if isinstance(typ, (TextType, IntType, DecimalType, BoolType, JsonType)):
            return ScalarTerm(_SCALARS[type(typ)])
        if isinstance(typ, TraitType):
            return TraitTerm(
                NominalId(typ.decl_id),
                self._display(typ).qualified_name,
                tuple(self.term(arg, leaves) for arg in typ.type_args),
            )
        if isinstance(typ, FunctionType):
            return FunctionTerm(
                tuple(self.term(param, leaves) for param in typ.params),
                self.term(typ.result, leaves),
            )
        if isinstance(typ, (BottomType, InferenceVarType)):
            return OpaqueTerm(runtime_label(typ))
        assert_never(typ)  # pragma: no cover

    def closure(
        self, terms: Iterable[TypeTerm], known: Collection[NominalId] = ()
    ) -> dict[NominalId, NominalShape]:
        """Return the shapes of every nominal reachable from *terms*, except under *known*.

        A nominal in *known* is assumed to have its dependencies known as well.
        """
        result: dict[NominalId, NominalShape] = {}
        pending = [nominal for term in terms for nominal in free_nominals(term)]
        while pending:
            nominal = pending.pop()
            if nominal in result or nominal in known:
                continue
            shape = result[nominal] = self._shape(nominal)
            pending.extend(shape_nominals(shape))
        return result

    def _shape(self, nominal: NominalId) -> NominalShape:
        shape = self._shapes.get(nominal)
        if shape is None:
            typedef = self._table.typedef_of(nominal.value)
            if typedef.kind == "record":
                shape = self._record_shape(typedef)
            elif typedef.kind == "enum":
                shape = self._enum_shape(typedef)
            else:
                shape = ExceptionShape(
                    self._display(typedef),
                    tuple(
                        (name, self.term(field_type))
                        for name, _json_name, field_type in self._table.json_fields(
                            typedef.exception_handle()
                        )
                    ),
                )
            self._shapes[nominal] = shape
        return shape

    @staticmethod
    def _display(nominal: TypeDef | TraitType) -> NominalDisplay:
        return NominalDisplay(
            nominal.name,
            nominal.module_id,
            nominal.scope_path,
            spells_bare(nominal.module_id, nominal.name),
        )

    def _relevant(self, typedef: TypeDef) -> tuple[int, ...]:
        relevant = self._table.schema_relevant_params(typedef.decl_node_id)
        return tuple(i for i, name in enumerate(typedef.type_params) if name in relevant)

    def _record_shape(self, typedef: TypeDef) -> RecordShape:
        table = self._table
        params = {name: index for index, name in enumerate(typedef.type_params)}
        handle = typedef.record_handle(tuple(TypeVarType(name) for name in typedef.type_params))
        zones = dict(table.field_kinds(handle))
        externals = table.field_external_names(handle)
        defaults = dict(table.field_has_default(handle))
        docs = table.field_docs(handle)
        external = table.external_name(handle)
        return RecordShape(
            display=self._display(typedef),
            param_count=len(params),
            relevant=self._relevant(typedef),
            fields=tuple(
                FieldShape(
                    name,
                    json_name,
                    self.term(field_type, dict(params)),
                    zones[name],
                    externals.get(name, NO_EXTERNAL_NAME).alias(name),
                    externals.get(name, NO_EXTERNAL_NAME).extra_names,
                    defaults[name],
                    docs.get(name),
                )
                for name, json_name, field_type in table.json_fields(handle)
            ),
            alias=external.alias(typedef.name),
            aliases=external.extra_names,
            json_tag=external.json(typedef.name),
            doc=table.declaration_doc(handle),
        )

    def _enum_shape(self, typedef: TypeDef) -> EnumShape:
        table = self._table
        params = {name: index for index, name in enumerate(typedef.type_params)}
        handle = typedef.enum_handle(tuple(TypeVarType(name) for name in typedef.type_params))
        return EnumShape(
            display=self._display(typedef),
            param_count=len(params),
            relevant=self._relevant(typedef),
            members=tuple(
                EnumMember(
                    NominalId(member.decl_id),
                    tuple(self.term(arg, dict(params)) for arg in member.type_args),
                )
                for member in table.enum_members(handle)
            ),
            doc=table.declaration_doc(handle),
            host_agent=is_standard_agent_enum(handle),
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

    Every distinct ``(field, JSON name, type)`` entry is compiled once and
    every exception is built from its base's entries, so compiling a whole
    hierarchy costs work proportional to its declared fields plus one flat
    tuple copy per exception.
    """

    def __init__(self, builder: ShapeBuilder) -> None:
        self._builder = builder
        self._entries: dict[tuple[str, str, Type], ExceptionFieldEncode] = {}
        self._by_decl: dict[DeclId, tuple[ExceptionFieldEncode, ...]] = {}

    def _encode(self, field: tuple[str, str, Type]) -> ExceptionFieldEncode:
        entry = self._entries.get(field)
        if entry is None:
            field_name, json_name, field_type = field
            entry = self._entries[field] = ExceptionFieldEncode(
                field_name,
                json_name,
                build_encode_plan(field_type, self._builder)
                if is_json_convertible(field_type, self._builder.type_table)
                else None,
            )
        return entry

    def of(self, handle: ExceptionType) -> tuple[ExceptionFieldEncode, ...]:
        """Return *handle*'s flattened field encodes."""
        table = self._builder.type_table

        def extend(
            base: tuple[ExceptionFieldEncode, ...],
            link: TypeDef,
            own: tuple[tuple[str, str, Type], ...],
            redeclares: bool,
        ) -> tuple[ExceptionFieldEncode, ...]:
            if redeclares:
                return tuple(map(self._encode, table.json_fields(link.exception_handle())))
            return (*base, *map(self._encode, own))

        return table.extend_exception_chain(
            table.exception_def(handle),
            built=lambda link: self._by_decl.get(link.decl_node_id),
            empty=(),
            size=len,
            extend=extend,
            keep=lambda link, entries: self._by_decl.__setitem__(link.decl_node_id, entries),
        )


def build_type_descriptor(target: Type, builder: ShapeBuilder) -> TypeDescriptor:
    """Build the descriptor of the closed type *target*."""
    term = builder.term(target)
    return derive_descriptor(term, builder.closure([term]))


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
    runtime name when omitted.
    """
    descriptor = build_type_descriptor(typ, builder)
    recipe = descriptor.decode
    assert recipe is not None, f"compiler bug: parameter type {descriptor.label} has no decoder"
    return ParamDecoder(
        target_type_label=descriptor.label if label is None else label,
        json_schema=recipe.json_schema,
        decode=recipe.decode,
        defs=recipe.defs,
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
