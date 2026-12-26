"""Checker types as runtime-neutral terms, and the shapes of the nominals they reach.

:class:`ShapeBuilder` reads a :class:`~agnette.agl.semantics.type_table.TypeTable` and records
everything a term consumer needs from it: field and member types as terms over the
declaration's own parameters, JSON names, zones, default presence, docs, external names,
schema-relevant parameters, display data and exception bases; and, apart from the shapes,
what the whole program allows of each nominal.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from typing import assert_never

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import (
    AliasTerm,
    ArrayTerm,
    DictTerm,
    EnumMember,
    EnumShape,
    ExceptionShape,
    FieldShape,
    FunctionTerm,
    NominalDisplay,
    NominalFacts,
    NominalShape,
    NominalTerm,
    NominalWorld,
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
    share_display,
)
from agnette.agl.semantics.external_names import NO_EXTERNAL_NAME
from agnette.agl.semantics.type_table import DataProperty, DeclId, TypeDef, TypeTable
from agnette.agl.semantics.types import (
    AliasRef,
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

__all__ = ["ShapeBuilder"]

_SCALARS: dict[type[Type], ScalarKind] = {
    TextType: ScalarKind.TEXT,
    IntType: ScalarKind.INT,
    DecimalType: ScalarKind.DECIMAL,
    BoolType: ScalarKind.BOOL,
    JsonType: ScalarKind.JSON,
}


class _OnLookup[V](Mapping[NominalId, V]):
    """Entries by nominal, each computed on first lookup."""

    def __init__(self, compute: Callable[[NominalId], V]) -> None:
        self._compute = compute
        self._entries: dict[NominalId, V] = {}

    def __getitem__(self, nominal: NominalId) -> V:
        entry = self._entries.get(nominal)
        if entry is None:
            entry = self._entries[nominal] = self._compute(nominal)
        return entry

    def __iter__(self) -> Iterator[NominalId]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)


class ShapeBuilder:
    """Turns checker types into terms and collects the shapes of the nominals they reach.

    Shapes are built once per declaration and memoised, so one builder serves every type of
    a lowering pass.
    """

    def __init__(self, type_table: TypeTable) -> None:
        self._table = type_table
        self._alias_targets: dict[DeclId, TypeTerm] = {}
        self._shapes = _OnLookup(self._build_shape)
        self._world = NominalWorld(self._shapes, _OnLookup(self._build_facts))

    @property
    def type_table(self) -> TypeTable:
        """The table the shapes are read from."""
        return self._table

    @property
    def world(self) -> NominalWorld:
        """Shapes and facts, built on lookup; an unregistered nominal is absent."""
        return self._world

    def term(self, typ: Type, leaves: dict[str, int] | None = None) -> TypeTerm:
        """Return *typ* as a term.

        A type variable becomes the parameter leaf *leaves* maps its name to; a name not
        yet in *leaves* is numbered next, so leaves number in order of first occurrence.
        """
        return self._term(typ, leaves, {}, display=False)

    def display_term(self, typ: Type, leaves: dict[str, int] | None = None) -> TypeTerm:
        """Return *typ* as a display term, naming the outermost alias of every aliased part.

        A type variable *leaves* numbers, as :meth:`term` fills it, is that parameter leaf.
        Any other, which only alias arguments mention, spells by its name.
        """
        return self._term(typ, leaves, {}, display=True)

    def _term(
        self, typ: Type, leaves: dict[str, int] | None, memo: dict[int, TypeTerm], *, display: bool
    ) -> TypeTerm:
        key = id(typ)
        result = memo.get(key)
        if result is None:
            result = memo[key] = self._convert_term(typ, leaves, memo, display=display)
        return result

    def _convert_term(
        self, typ: Type, leaves: dict[str, int] | None, memo: dict[int, TypeTerm], *, display: bool
    ) -> TypeTerm:
        def of(part: Type) -> TypeTerm:
            return self._term(part, leaves, memo, display=display)

        if display:
            alias = next((ref for ref in typ.aliases if ref.name), None)
            if alias is not None:
                return AliasTerm(
                    self._display(alias).qualified_name,
                    tuple(of(arg) for arg in alias.type_args),
                    self._alias_target(alias),
                )
        if isinstance(typ, ArrayType):
            return ArrayTerm(of(typ.elem))
        if isinstance(typ, DictType):
            return DictTerm(of(typ.key), of(typ.value))
        if isinstance(typ, (RecordType, EnumType)):
            return NominalTerm(NominalId(typ.decl_id), tuple(of(arg) for arg in typ.type_args))
        if isinstance(typ, ExceptionType):
            return NominalTerm(NominalId(typ.decl_id))
        if isinstance(typ, UnitType):
            return UnitTerm()
        if isinstance(typ, TypeVarType):
            if display:
                index = None if leaves is None else leaves.get(typ.name)
                return OpaqueTerm(typ.name) if index is None else ParamTerm(index)
            assert leaves is not None, f"compiler bug: free type variable {typ.name}"
            return ParamTerm(leaves.setdefault(typ.name, len(leaves)))
        if isinstance(typ, (TextType, IntType, DecimalType, BoolType, JsonType)):
            return ScalarTerm(_SCALARS[type(typ)])
        if isinstance(typ, TraitType):
            return TraitTerm(
                NominalId(typ.decl_id),
                self._display(typ).qualified_name,
                tuple(of(arg) for arg in typ.type_args),
            )
        if isinstance(typ, FunctionType):
            return FunctionTerm(tuple(of(param) for param in typ.params), of(typ.result))
        if isinstance(typ, (BottomType, InferenceVarType)):
            return OpaqueTerm(runtime_label(typ))
        assert_never(typ)  # pragma: no cover

    def _alias_target(self, alias: AliasRef) -> TypeTerm:
        """Return the display term of *alias*'s body over its parameters, one per alias."""
        target = self._alias_targets.get(alias.decl_id)
        if target is None:
            body, params = self._table.alias_body(alias)
            target = self._alias_targets[alias.decl_id] = self.display_term(
                body, {name: index for index, name in enumerate(params)}
            )
        return target

    def _described(
        self, typ: Type, params: Mapping[str, int] | None = None
    ) -> tuple[TypeTerm, TypeTerm]:
        """Return the term and display term of *typ*, a type over the parameters *params*."""
        term = self.term(typ, dict(params or {}))
        return term, share_display(term, self.display_term(typ, dict(params or {})))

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
            shape = result[nominal] = self.shape(nominal)
            pending.extend(shape_nominals(shape))
        return result

    def shape(self, nominal: NominalId) -> NominalShape:
        """Return the shape of the registered declaration *nominal*."""
        return self._shapes[nominal]

    def _build_shape(self, nominal: NominalId) -> NominalShape:
        typedef = self._table.typedef_of(nominal.value)
        if typedef.kind == "record":
            return self._record_shape(typedef)
        if typedef.kind == "enum":
            return self._enum_shape(typedef)
        return ExceptionShape(
            self._display(typedef),
            tuple(
                (name, *self._described(field_type))
                for name, _json_name, field_type in self._table.json_fields(
                    typedef.exception_handle()
                )
            ),
            None if typedef.base is None else NominalId(typedef.base),
        )

    @staticmethod
    def _display(nominal: TypeDef | TraitType | AliasRef) -> NominalDisplay:
        return NominalDisplay(
            nominal.name,
            nominal.module_id,
            nominal.scope_path,
            spells_bare(nominal.module_id, nominal.name),
        )

    def _build_facts(self, nominal: NominalId) -> NominalFacts:
        table = self._table
        typedef = table.typedef_of(nominal.value)
        decl_id = typedef.decl_node_id
        json = table.declaration_flags(DataProperty.JSON_CONVERTIBLE)
        hashable = table.declaration_flags(DataProperty.HASHABLE)
        decodable = table.declaration_flags(DataProperty.DECODABLE)
        keys = json.key_params[decl_id]
        return NominalFacts(
            json_ok=decl_id not in json.flagged,
            hashable=decl_id not in hashable.flagged,
            decodable=(
                typedef.kind != "exception"
                and decl_id not in decodable.flagged
                and not table.reaches_infinite(decl_id)
            ),
            key_params=tuple(i for i, name in enumerate(typedef.type_params) if name in keys),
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
                    term,
                    display,
                    zones[name],
                    externals.get(name, NO_EXTERNAL_NAME).alias(name),
                    externals.get(name, NO_EXTERNAL_NAME).extra_names,
                    defaults[name],
                    docs.get(name),
                )
                for name, json_name, field_type in table.json_fields(handle)
                for term, display in (self._described(field_type, params),)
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
                self._enum_member(member, params) for member in table.enum_members(handle)
            ),
            doc=table.declaration_doc(handle),
            host_agent=is_standard_agent_enum(handle),
        )

    def _enum_member(self, member: RecordType, params: Mapping[str, int]) -> EnumMember:
        described = tuple(self._described(arg, params) for arg in member.type_args)
        return EnumMember(
            NominalId(member.decl_id),
            tuple(term for term, _display in described),
            tuple(display for _term, display in described),
        )
