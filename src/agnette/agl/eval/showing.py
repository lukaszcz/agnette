"""Rendering values through ``Show``: derived layout with custom instances applied."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import cast

from agnette.agl.ir.ids import Location, NominalId, SymbolId
from agnette.agl.ir.nodes import IrExpr
from agnette.agl.ir.program import ExceptionShows, ValueDescriptors
from agnette.agl.ir.show_plans import ShowCustom, ShowEvidence, ShowGiven, ShowMarker, ShowPlan
from agnette.agl.runtime.render import field_positions, render_nested, render_value
from agnette.agl.semantics.values import (
    FunctionValue,
    RecordValue,
    ShowInstances,
    ShowPosition,
    TextValue,
    TraitValue,
    Value,
)

__all__ = ["ShowRenderer", "root_position"]


def root_position(
    trait: NominalId, plan: ShowPlan, values: tuple[Value, ...]
) -> ShowPosition | None:
    """The root position of *plan* given its instance *values*, ``None`` where derived."""
    return ShowPosition.at(plan.root, (), ShowInstances(trait, plan, values))


class ShowRenderer:
    """Renders a program's values, running custom ``show`` members through *invoke*.

    *load* reads an instance's binding and *evaluate* other evidence, for the fields of
    exceptions. *location* of :meth:`render` is that of the rendering, ``None`` for a host's.
    ``ran`` records whether any custom ``show`` ran, or a marker stood for a value.
    """

    def __init__(
        self,
        descriptors: ValueDescriptors,
        exceptions: ExceptionShows | None,
        *,
        load: Callable[[SymbolId], Value],
        evaluate: Callable[[IrExpr], Value],
        invoke: Callable[[FunctionValue, tuple[Value, ...], Location | None], Value],
    ) -> None:
        self._descriptors = descriptors
        self._exceptions = exceptions
        self._load = load
        self._evaluate = evaluate
        self._invoke = invoke
        self.ran = False

    def render(
        self,
        value: Value,
        evidence: TraitValue | None,
        location: Location | None,
        *,
        pretty: bool = False,
        quote_strings: bool = False,
    ) -> str:
        """Render *value* by the ``Show`` trait value *evidence*, by default the derived one.

        Raises ``AglCyclicValue`` on a cycle in the derived structure.
        """
        root = None
        if evidence is not None:
            show = evidence.fields.get("show")
            if show is not None:
                result = self._run(show, value, location)
                return render_value(
                    TextValue(result),
                    self._descriptors,
                    quote_strings=quote_strings and isinstance(value, TextValue),
                )
            root = evidence.position
        if root is not None and isinstance(root.node, ShowMarker):
            self.ran = True
            return root.node.text
        shows = None
        if root is not None or self._exceptions is not None:
            shows = _Rendering(self, root, location)
        return render_value(
            value, self._descriptors, pretty=pretty, quote_strings=quote_strings, shows=shows
        )

    def field_evidence(
        self, evidence: TraitValue, record: RecordValue, name: str
    ) -> TraitValue | None:
        """The ``Show`` of field *name* of *record* shown by the derived *evidence*; ``None``
        where the field renders the derived way.
        """
        assert evidence.position is not None
        root = evidence.position.resolve()
        if root is not None and isinstance(root.node, ShowMarker):
            return evidence  # the record's fields have no plan of their own
        declared_name = self._descriptors.nominals[record.nominal].declared_name
        position = field_positions(record, declared_name, root, None).get(name)
        if position is None:
            return None
        return cast(TraitValue, self._evidence(position, position.shown, None))

    def render_field(self, nominal: NominalId, name: str, value: Value) -> str:
        """Render the field *name*, holding *value*, of an uncaught exception *nominal*."""
        exceptions = self._exceptions
        field = exceptions.fields.get(nominal, {}).get(name) if exceptions is not None else None
        position = self._position(exceptions.trait, *field) if exceptions and field else None
        return render_nested(
            value,
            self._descriptors,
            position,
            _Rendering(self, None, None),
        )

    def _position(
        self, trait: NominalId, plan: ShowPlan, extras: tuple[IrExpr, ...]
    ) -> ShowPosition | None:
        assert self._exceptions is not None
        symbols = self._exceptions.instances
        values = (
            *(self._load(symbols[d]) for d in plan.instances),
            *map(self._evaluate, extras),
        )
        return root_position(trait, plan, values)

    def _exception_fields(self, nominal: NominalId) -> Mapping[str, ShowPosition]:
        exceptions = self._exceptions
        if exceptions is None:
            return {}
        positions = {
            name: self._position(exceptions.trait, plan, extras)
            for name, (plan, extras) in exceptions.fields.get(nominal, {}).items()
        }
        return {name: position for name, position in positions.items() if position is not None}

    def _run(self, show: Value, value: Value, location: Location | None) -> str:
        self.ran = True
        result = self._invoke(cast(FunctionValue, show), (value,), location)
        return cast(TextValue, result).value

    def _evidence(
        self, position: ShowPosition | None, shown: ShowInstances, location: Location | None
    ) -> Value:
        """The evidence value of *position*, as a contextual instance takes it."""
        if position is not None:
            position = position.resolve()
        if position is not None and isinstance(position.node, ShowEvidence):
            return position.shown.evidence(position.node.index)
        if position is not None and isinstance(position.node, (ShowCustom, ShowGiven)):
            return self._instance(position, location)
        return TraitValue(nominal=shown.trait, position=position)

    def _instance(self, position: ShowPosition, location: Location | None) -> TraitValue:
        """The trait value of the custom or given node at *position*."""
        node = position.node
        if isinstance(node, ShowGiven):
            return position.shown.given(node.index)
        assert isinstance(node, ShowCustom)
        instance = position.shown.instances[node.instance]
        if node.is_function:
            context = tuple(
                self._evidence(
                    ShowPosition.at(child, position.env, position.shown), position.shown, location
                )
                for child in node.context
            )
            instance = self._invoke(cast(FunctionValue, instance), context, location)
        return cast(TraitValue, instance)


class _Rendering:
    """The custom instances of one rendering (see ``runtime.render.Shows``)."""

    def __init__(
        self, renderer: ShowRenderer, root: ShowPosition | None, location: Location | None
    ) -> None:
        self.root = root
        self._renderer = renderer
        self._location = location

    def exception_fields(self, nominal: NominalId) -> Mapping[str, ShowPosition]:
        return self._renderer._exception_fields(nominal)

    def marker_text(self, position: ShowPosition) -> str:
        self._renderer.ran = True
        assert isinstance(position.node, ShowMarker)
        return position.node.text

    def custom_text(self, position: ShowPosition, value: Value) -> str:
        trait = self._renderer._instance(position, self._location)
        return self._renderer._run(trait.fields["show"], value, self._location)
