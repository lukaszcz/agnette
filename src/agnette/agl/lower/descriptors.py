"""Type-descriptor builder for the AgL lowering phase.

A checker ``Type`` becomes the typeless ``TypeDescriptor`` every ask, exec, cast and
type-directed extern position reads by turning into a runtime-neutral term plus nominal
shapes (``semantics.shapes.ShapeBuilder``) and running the one derivation over them
(``type_derivation``). ``descriptor_id`` addresses a descriptor or template by its term, so
modules lowered independently, and cached artifacts, agree on one table entry per type;
``merge_table`` adds entries to a table and, under self-validation, checks that equal keys
name equal entries.

A type with type-variable leaves has no concrete derivation. It becomes a
``DescriptorTemplate`` over the same term language, composed at run time from its
leaves' descriptors (``runtime.descriptors``). ``DescriptorRegistry`` is the lowering-time
table: it registers descriptors, templates and the shapes they need once per program, and
builds the operands that read them.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, MutableMapping
from enum import Enum

from agnette.agl.ir.contracts import TypeDescriptor
from agnette.agl.ir.ids import DescriptorId, Location
from agnette.agl.ir.nodes import IrComposeDescriptor, IrExpr, IrTypeDescriptor
from agnette.agl.ir.program import DescriptorTables
from agnette.agl.ir.type_terms import DescriptorTemplate, TypeTerm
from agnette.agl.ir.validate import InvalidIrError
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.types import Type, TypeVarType, free_type_vars
from agnette.agl.type_derivation import derive_descriptor

__all__ = [
    "DescriptorKind",
    "DescriptorRegistry",
    "descriptor_id",
    "merge_table",
    "merge_tables",
]


class DescriptorKind(Enum):
    """Which table an id addresses, so a closed descriptor and a template never collide."""

    CLOSED = "closed"
    TEMPLATE = "template"


def descriptor_id(kind: DescriptorKind, term: TypeTerm) -> DescriptorId:
    """Return the handle of the *kind* entry of *term*.

    A descriptor or template is a function of its term and the nominal shapes, so the term
    addresses it: independently lowered modules, and cached artifacts, agree on the id of
    one type with no derivation. ``repr`` of a term is deterministic across processes.
    """
    return DescriptorId(hashlib.sha256(repr((kind, term)).encode()).hexdigest()[:24])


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

    Entries land in the module's tables and the program link's tables under term-based ids.
    An entry the link already holds is copied, not derived again, so a program derives each
    distinct term once. The module's tables carry the shapes of every nominal their entries
    reach, so a module artifact is self-contained. *builder* is shared by every module of
    one lowering.
    """

    def __init__(self, builder: ShapeBuilder, link: DescriptorTables, module: DescriptorTables):
        self._builder = builder
        self._link = link
        self._module = module
        self._closed: dict[Type, DescriptorId] = {}
        self._templates: dict[Type, tuple[DescriptorId, tuple[str, ...]]] = {}

    def _publish_shapes(self, term: TypeTerm) -> None:
        """Add the shapes of *term*'s nominals the module does not hold yet."""
        shapes = self._builder.closure([term], self._module.shapes.keys())
        merge_table(self._link.shapes, shapes)
        merge_table(self._module.shapes, shapes)

    def _register[E: TypeDescriptor | DescriptorTemplate](
        self,
        key: DescriptorId,
        term: TypeTerm,
        entries: Callable[[DescriptorTables], dict[DescriptorId, E]],
        derive: Callable[[], E],
    ) -> None:
        """Make *key*'s entry of *entries*' kind available in the module's tables.

        The entry is the link's if it holds one, else *derive*d over the module's shapes.
        """
        if key in entries(self._module):
            return
        self._publish_shapes(term)
        linked = entries(self._link).get(key)
        # Self-validation re-derives a linked entry; the merge checks the two are equal.
        entry = derive() if linked is None or self_validation_enabled() else linked
        merge_table(entries(self._link), {key: entry})
        merge_table(entries(self._module), {key: entries(self._link)[key]})

    def _closed_id(self, target: Type) -> DescriptorId:
        key = self._closed.get(target)
        if key is None:
            term = self._builder.term(target)
            key = self._closed[target] = descriptor_id(DescriptorKind.CLOSED, term)
            self._register(
                key,
                term,
                lambda tables: tables.descriptors,
                lambda: derive_descriptor(term, self._module.shapes),
            )
        return key

    def term(self, target: Type) -> tuple[TypeTerm, tuple[str, ...]]:
        """Return *target* as a term and its leaves' names in order, publishing its shapes."""
        leaves: dict[str, int] = {}
        term = self._builder.term(target, leaves)
        self._publish_shapes(term)
        return term, tuple(leaves)

    def _template_id(self, target: Type) -> tuple[DescriptorId, tuple[str, ...]]:
        """Register *target*'s template, returning its id and the leaves' names in order."""
        cached = self._templates.get(target)
        if cached is None:
            term, names = self.term(target)
            key = descriptor_id(DescriptorKind.TEMPLATE, term)
            self._register(
                key, term, lambda tables: tables.templates, lambda: DescriptorTemplate(term)
            )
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
