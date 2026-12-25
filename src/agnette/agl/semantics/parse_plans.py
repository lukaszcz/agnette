"""Build the :mod:`parse plan <agnette.agl.ir.parse_plans>` definitions of static types.

A definition is read off its type alone: a component that *is_slot* accepts is a slot, any
record or enum refers to its own definition, and the rest is derived from its structure.
Within a type nesting itself at ever larger arguments, the components mentioning its cycle
are read off the type with canonical arguments, so that the definitions are finitely many.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterator, Mapping
from dataclasses import dataclass

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.parse_plans import (
    ParseArray,
    ParseDict,
    ParseFields,
    ParseNode,
    ParseRef,
    ParseSlot,
    ParseVariants,
)
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    DictType,
    EnumType,
    RecordType,
    Type,
    TypePool,
)

__all__ = ["ParseReference", "ParseStructure", "parse_structure", "prune_structures"]


@dataclass(frozen=True, slots=True)
class ParseReference:
    """A type a structure refers to, as a slot or for its own structure, met at *path*."""

    type: Type
    path: str
    slot: bool


@dataclass(frozen=True, slots=True)
class ParseStructure:
    """The unpruned node of one type's derived reading, whose indices are those of *refs*."""

    node: ParseNode | None
    refs: tuple[ParseReference, ...]


class _Builder:
    def __init__(
        self,
        outer: Type,
        table: TypeTable,
        is_slot: Callable[[Type], bool],
        is_given: Callable[[Type], bool],
    ) -> None:
        self._outer = outer
        self._table = table
        self._is_slot = is_slot
        self._is_given = is_given
        self._pool = TypePool()
        self._indices: dict[object, int] = {}
        self.refs: list[ParseReference] = []

    def node(self, typ: Type, canonical: Type, path: str) -> ParseNode | None:
        """The node of the component type *typ*, met at *path*.

        *canonical* is the component within the type with canonical arguments. A given reads
        the component as written.
        """
        if self._is_given(typ):
            return ParseSlot(self._ref(typ, path, slot=True))
        chosen = canonical if self._table.on_growing_cycle(self._outer, typ) else typ
        if self._is_slot(chosen):
            return ParseSlot(self._ref(chosen, path, slot=True))
        if isinstance(chosen, (RecordType, EnumType)):
            return ParseRef(self._ref(chosen, path, slot=False))
        return self.container(typ, canonical, path)

    def container(self, typ: Type, canonical: Type, path: str) -> ParseNode | None:
        match typ, canonical:
            case ArrayType(), ArrayType():
                element = self.node(typ.elem, canonical.elem, f"{path}[]")
                return None if element is None else ParseArray(element)
            case DictType(), DictType():
                key = self.node(typ.key, canonical.key, f"{path}{{key}}")
                value = self.node(typ.value, canonical.value, f"{path}{{}}")
                return None if key is None and value is None else ParseDict(key, value)
            case _:
                return None

    def structure(self, typ: Type) -> ParseNode | None:
        canonical = self._table.canonical_arguments(typ)
        match typ, canonical:
            case RecordType(), RecordType():
                return self._fields(typ, canonical)
            case EnumType(), EnumType():
                members = zip(
                    self._table.enum_members(typ), self._table.enum_members(canonical), strict=True
                )
                return ParseVariants(
                    tuple(
                        (NominalId(member.decl_id), self._fields(member, other))
                        for member, other in members
                    )
                )
            case _:
                return self.container(typ, typ, "")

    def _ref(self, typ: Type, path: str, *, slot: bool) -> int:
        key = self._pool.exact_key(typ)
        if (index := self._indices.get(key)) is None:
            index = self._indices[key] = len(self.refs)
            self.refs.append(ParseReference(typ, path, slot))
        return index

    def _fields(self, record: RecordType, canonical: RecordType) -> ParseFields:
        others = self._table.record_fields(canonical)
        return ParseFields(
            tuple(
                (name, node)
                for name, field_type in self._table.record_fields(record).items()
                if (node := self.node(field_type, others[name], f".{name}")) is not None
            )
        )


def parse_structure(
    typ: Type,
    table: TypeTable,
    is_slot: Callable[[Type], bool],
    is_given: Callable[[Type], bool],
) -> ParseStructure:
    """Return the structure of *typ*'s derived reading, *is_given* accepting the components
    that a given reads.

    A path extends that of *typ* by ``.field``, ``[]``, ``{key}`` and ``{}``. The type itself
    is never a slot, its reading being the one planned.
    """
    builder = _Builder(typ, table, is_slot, is_given)
    return ParseStructure(builder.structure(typ), tuple(builder.refs))


class _Pruner[K]:
    """Rewrite one node, keeping what reaches a slot and renumbering the references."""

    def __init__(self, refs: tuple[K, ...], reaching: set[K]) -> None:
        self._refs = refs
        self._reaching = reaching
        self.kept: dict[K, int] = {}

    def prune(self, node: ParseNode | None) -> ParseNode | None:
        match node:
            case ParseSlot(slot=slot):
                return ParseSlot(self._keep(slot))
            case ParseRef(definition=definition):
                if self._refs[definition] not in self._reaching:
                    return None
                return ParseRef(self._keep(definition))
            case ParseArray(element=element):
                pruned = self.prune(element)
                return None if pruned is None else ParseArray(pruned)
            case ParseDict(key=key, value=value):
                key, value = self.prune(key), self.prune(value)
                return None if key is None and value is None else ParseDict(key, value)
            case ParseFields():
                fields = self._fields(node)
                return fields if fields.fields else None
            case ParseVariants(variants=variants):
                kept = tuple(
                    (member, pruned)
                    for member, fields in variants
                    if (pruned := self._fields(fields)).fields
                )
                return ParseVariants(kept) if kept else None
            case _:
                return None

    def _keep(self, index: int) -> int:
        return self.kept.setdefault(self._refs[index], len(self.kept))

    def _fields(self, node: ParseFields) -> ParseFields:
        return ParseFields(pruned_fields(node.fields, self.prune))


def pruned_fields[N](
    fields: tuple[tuple[str, N], ...], prune: Callable[[N], N | None]
) -> tuple[tuple[str, N], ...]:
    """Return *fields* with each node passed through *prune*, leaving out those it drops."""
    return tuple((name, pruned) for name, node in fields if (pruned := prune(node)) is not None)


def prune_structures[K: Hashable](
    structures: Mapping[K, tuple[ParseNode | None, tuple[K, ...]]],
) -> dict[K, tuple[ParseNode | None, tuple[K, ...]]]:
    """Drop what reaches no slot from *structures*, each a node and the keys its indices name.

    Every key a ``ParseRef`` names must be among them.
    """
    referrers: dict[K, list[K]] = {}
    reaching: set[K] = set()
    for key, (node, refs) in structures.items():
        for part in _parts(node):
            if isinstance(part, ParseSlot):
                reaching.add(key)
            elif isinstance(part, ParseRef):
                referrers.setdefault(refs[part.definition], []).append(key)
    pending = list(reaching)
    while pending:
        for key in referrers.get(pending.pop(), ()):
            if key not in reaching:
                reaching.add(key)
                pending.append(key)
    pruned: dict[K, tuple[ParseNode | None, tuple[K, ...]]] = {}
    for key, (node, refs) in structures.items():
        pruner = _Pruner(refs, reaching)
        kept = pruner.prune(node) if key in reaching else None
        pruned[key] = kept, tuple(pruner.kept)
    return pruned


def _parts(node: ParseNode | None) -> Iterator[ParseNode]:
    """*node* and the nodes within it."""
    pending = [node]
    while pending:
        match pending.pop():
            case None:
                continue
            case ParseArray(element=element) as part:
                pending.append(element)
            case ParseDict(key=key, value=value) as part:
                pending.extend((key, value))
            case ParseFields(fields=fields) as part:
                pending.extend(child for _, child in fields)
            case ParseVariants(variants=variants) as part:
                pending.extend(fields for _, fields in variants)
            case part:
                pass
        yield part
