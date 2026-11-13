"""Type-descriptor builder for the AgL lowering phase.

``build_type_descriptor`` is the ONLY place that reads a checker ``Type`` to
produce the typeless ``TypeDescriptor`` every ask, exec, cast and type-directed
extern position reads: it turns the type into a runtime-neutral term plus nominal
shapes (``type_schema.ShapeBuilder``) and runs the one derivation over them
(``type_derivation``). ``descriptor_id`` content-addresses a descriptor or template, so
modules lowered independently still agree on one table entry per type; ``merge_table``
adds entries to a table and, under self-validation, checks that equal keys name equal
entries.

A type with type-variable leaves has no concrete derivation. It becomes a
``DescriptorTemplate`` over the same term language, composed at run time from its
leaves' descriptors (``runtime.descriptors``). ``DescriptorRegistry`` is the lowering-time
table: it registers descriptors, templates and the shapes they need once, and builds the
operands that read them.
"""

from __future__ import annotations

import hashlib
from collections import ChainMap
from collections.abc import Mapping, MutableMapping

from agnette.agl.ir.contracts import TypeDescriptor
from agnette.agl.ir.ids import DescriptorId, Location
from agnette.agl.ir.nodes import IrComposeDescriptor, IrExpr, IrTypeDescriptor
from agnette.agl.ir.program import DescriptorTables
from agnette.agl.ir.type_terms import DescriptorTemplate, TypeTerm
from agnette.agl.ir.validate import InvalidIrError
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import Type, TypeVarType, free_type_vars
from agnette.agl.type_derivation import derive_descriptor
from agnette.agl.type_schema import ShapeBuilder

__all__ = [
    "DescriptorRegistry",
    "build_type_descriptor",
    "descriptor_id",
    "merge_table",
    "merge_tables",
]


def build_type_descriptor(
    target: Type, type_table: TypeTable, builder: ShapeBuilder | None = None
) -> TypeDescriptor:
    """Build the descriptor of the closed type *target*."""
    builder = builder or ShapeBuilder(type_table)
    term = builder.term(target)
    return derive_descriptor(term, builder.closure([term]))


def descriptor_id(entry: TypeDescriptor | DescriptorTemplate) -> DescriptorId:
    """Return the content-addressed handle of a descriptor or template."""
    return DescriptorId(hashlib.sha256(repr(entry).encode()).hexdigest()[:24])


def merge_table[K, V](table: MutableMapping[K, V], entries: Mapping[K, V]) -> None:
    """Add the entries of *entries* missing from *table*, keeping existing objects.

    Keeping the first object preserves identity-keyed caches across inputs.
    Self-validation checks a shared key names an equal entry.
    """
    if self_validation_enabled():
        for key, entry in entries.items():
            existing = table.get(key)
            if existing is not None and existing != entry:
                raise InvalidIrError(f"table key {key!r} names two different entries")
    for key, entry in entries.items():
        table.setdefault(key, entry)


def merge_tables(table: DescriptorTables, entries: DescriptorTables) -> None:
    """Merge each of *entries*' three tables into *table* (see :func:`merge_table`)."""
    merge_table(table.descriptors, entries.descriptors)
    merge_table(table.templates, entries.templates)
    merge_table(table.shapes, entries.shapes)


class DescriptorRegistry:
    """The descriptor tables one module's lowering fills, with the operands that read them.

    Entries land in the module's tables and the program link's tables, content-addressed so
    independently lowered modules share them. The module's tables carry the shapes of every
    nominal its entries reach. A type is derived once per registry.
    """

    def __init__(self, type_table: TypeTable, link: DescriptorTables, module: DescriptorTables):
        self._builder = ShapeBuilder(type_table)
        self._link = link
        self._module = module
        self._closed: dict[Type, DescriptorId] = {}
        self._templates: dict[Type, tuple[DescriptorId, tuple[str, ...]]] = {}

    def _publish(self, terms: list[TypeTerm]) -> DescriptorTables:
        """Return a table holding the shapes of *terms* the module does not hold yet."""
        shapes = self._builder.closure(terms, self._module.shapes.keys())
        return DescriptorTables(shapes=shapes)

    def _install(self, entries: DescriptorTables) -> None:
        merge_tables(self._link, entries)
        merge_tables(self._module, entries)

    def _closed_id(self, target: Type) -> DescriptorId:
        key = self._closed.get(target)
        if key is None:
            term = self._builder.term(target)
            entries = self._publish([term])
            descriptor = derive_descriptor(term, ChainMap(entries.shapes, self._module.shapes))
            key = descriptor_id(descriptor)
            entries.descriptors[key] = descriptor
            self._install(entries)
            self._closed[target] = key
        return key

    def term(self, target: Type) -> tuple[TypeTerm, tuple[str, ...]]:
        """Return *target* as a term and its leaves' names in order, publishing its shapes."""
        leaves: dict[str, int] = {}
        term = self._builder.term(target, leaves)
        self._install(self._publish([term]))
        return term, tuple(leaves)

    def _template_id(self, target: Type) -> tuple[DescriptorId, tuple[str, ...]]:
        """Register *target*'s template, returning its id and the leaves' names in order."""
        cached = self._templates.get(target)
        if cached is None:
            term, names = self.term(target)
            template = DescriptorTemplate(term, len(names))
            entries = DescriptorTables()
            key = descriptor_id(template)
            entries.templates[key] = template
            self._install(entries)
            cached = self._templates[target] = (key, names)
        return cached

    def operand(
        self, target: Type, evidence: Mapping[TypeVarType, IrExpr], location: Location
    ) -> IrExpr:
        """Return the operand evaluating to *target*'s descriptor.

        A closed *target* reads its table descriptor (:class:`IrTypeDescriptor`). A bare
        type variable is its *evidence* expression itself. Any other type with variables
        composes its template from the evidence of each variable, in order of first
        occurrence (:class:`IrComposeDescriptor`).
        """
        if not free_type_vars(target):
            return IrTypeDescriptor(location=location, descriptor_id=self._closed_id(target))
        if isinstance(target, TypeVarType):
            return evidence[target]
        template_id, names = self._template_id(target)
        return IrComposeDescriptor(
            location=location,
            template_id=template_id,
            args=tuple(evidence[TypeVarType(name)] for name in names),
        )
