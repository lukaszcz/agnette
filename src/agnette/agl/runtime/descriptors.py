"""Run-time composition of type descriptors from templates.

A ``DescriptorTemplate`` is the descriptor of a type whose parameter leaves are not known
until run time. ``DescriptorComposer.compose`` substitutes the argument terms and display
terms for the leaves and runs the same derivation lowering runs for a closed type
(``agnette.agl.type_derivation``) over the program's nominal shapes, so a composed
descriptor equals the one lowering would have built for the instantiated type. A
composition is derived once per template and arguments' terms and display terms.

Eval-free: it reads only IR data.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from agnette.agl.ir.contracts import EncodePlan, TypeDescriptor
from agnette.agl.ir.ids import DescriptorId, NominalId
from agnette.agl.ir.type_terms import (
    DescriptorTemplate,
    NominalShape,
    TypeTerm,
    render_term,
    substitute_params,
)
from agnette.agl.type_derivation import (
    NoWireFormError,
    derive_descriptor,
    derive_template_encode_plan,
)

__all__ = ["DescriptorComposer", "EncodePlans", "NoWireFormError", "TermDescriptors"]


class _TermArgument(Protocol):
    @property
    def term(self) -> TypeTerm: ...

    @property
    def display(self) -> TypeTerm: ...


class DescriptorComposer:
    """Composes and memoises the descriptors of a program's templates.

    One composer serves one run.  Composition raises :class:`NoWireFormError` for an
    instantiation with no wire form, such as ``array[unit]``.
    """

    def __init__(
        self,
        templates: Mapping[DescriptorId, DescriptorTemplate],
        shapes: Mapping[NominalId, NominalShape],
    ) -> None:
        self._templates = templates
        self._shapes = shapes
        self._memo: dict[
            tuple[DescriptorId, tuple[TypeTerm, ...], tuple[TypeTerm, ...]], TypeDescriptor
        ] = {}

    def compose(self, template_id: DescriptorId, args: Sequence[_TermArgument]) -> TypeDescriptor:
        """Return the template's descriptor with its parameter ``i`` set to ``args[i]``."""
        terms = tuple(arg.term for arg in args)
        displays = tuple(arg.display for arg in args)
        key = (template_id, terms, displays)
        descriptor = self._memo.get(key)
        if descriptor is None:
            template = self._templates[template_id]
            descriptor = derive_descriptor(
                substitute_params(template.term, terms),
                self._shapes,
                substitute_params(template.display, displays),
            )
            self._memo[key] = descriptor
        return descriptor

    def label(self, template_id: DescriptorId, args: Sequence[_TermArgument]) -> str:
        """Return the label of the type that :meth:`compose` would describe."""
        template = self._templates[template_id]
        display = substitute_params(template.display, tuple(arg.display for arg in args))
        return render_term(display, self._shapes)


class TermDescriptors:
    """The descriptors of a run's closed types, by term and display term."""

    def __init__(self, shapes: Mapping[NominalId, NominalShape]) -> None:
        self._shapes = shapes
        self._memo: dict[tuple[TypeTerm, TypeTerm], TypeDescriptor] = {}

    def add(self, descriptor: TypeDescriptor) -> None:
        """Record a descriptor already built."""
        self._memo[descriptor.term, descriptor.display] = descriptor

    def of(self, term: TypeTerm, display: TypeTerm) -> TypeDescriptor:
        """Return the descriptor of the closed, decodable type *term* spelled as *display*."""
        descriptor = self._memo.get((term, display))
        if descriptor is None:
            descriptor = self._memo[term, display] = derive_descriptor(term, self._shapes, display)
        return descriptor


class EncodePlans:
    """The ``json`` encode plans of a run's type terms."""

    def __init__(self, shapes: Mapping[NominalId, NominalShape]) -> None:
        self._shapes = shapes
        self._memo: dict[int, tuple[TypeTerm, EncodePlan]] = {}

    def of(self, term: TypeTerm) -> EncodePlan:
        """Return the plan encoding values of the closed, json-convertible type *term*."""
        cached = self._memo.get(id(term))
        if cached is None:
            cached = (term, derive_template_encode_plan(term, self._shapes))
            self._memo[id(term)] = cached
        return cached[1]
