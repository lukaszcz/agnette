"""Rendering values through ``Show``: derived layout with custom instances applied."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import cast

from agnette.agl.ir.ids import Location, NominalId, SymbolId
from agnette.agl.ir.program import ExceptionShows, ValueDescriptors
from agnette.agl.ir.show_plans import ShowCustom, ShowGiven, ShowPlan
from agnette.agl.runtime.render import render_value
from agnette.agl.semantics.values import (
    FunctionValue,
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

    *load* reads an instance's binding, for the fields of exceptions.
    """

    def __init__(
        self,
        descriptors: ValueDescriptors,
        exceptions: ExceptionShows | None,
        *,
        load: Callable[[SymbolId, Location], Value],
        invoke: Callable[[FunctionValue, tuple[Value, ...], Location], Value],
    ) -> None:
        self._descriptors = descriptors
        self._exceptions = exceptions
        self._load = load
        self._invoke = invoke

    def render(
        self,
        value: Value,
        evidence: TraitValue | None,
        location: Location,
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
        shows = None
        if root is not None or self._exceptions is not None:
            shows = _Rendering(self, root, location)
        return render_value(
            value, self._descriptors, pretty=pretty, quote_strings=quote_strings, shows=shows
        )

    def _exception_fields(
        self, nominal: NominalId, location: Location
    ) -> Mapping[str, ShowPosition]:
        exceptions = self._exceptions
        if exceptions is None:
            return {}
        positions = {
            name: root_position(
                exceptions.trait,
                plan,
                tuple(self._load(exceptions.instances[d], location) for d in plan.instances),
            )
            for name, plan in exceptions.fields.get(nominal, {}).items()
        }
        return {name: position for name, position in positions.items() if position is not None}

    def _run(self, show: Value, value: Value, location: Location) -> str:
        result = self._invoke(cast(FunctionValue, show), (value,), location)
        return cast(TextValue, result).value

    def _evidence(
        self, position: ShowPosition | None, shown: ShowInstances, location: Location
    ) -> TraitValue:
        """The ``Show`` trait value of *position*, as a contextual instance takes it."""
        if position is not None:
            position = position.resolve()
        if position is not None and isinstance(position.node, (ShowCustom, ShowGiven)):
            return self._instance(position, location)
        return TraitValue(nominal=shown.trait, position=position)

    def _instance(self, position: ShowPosition, location: Location) -> TraitValue:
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
        self, renderer: ShowRenderer, root: ShowPosition | None, location: Location
    ) -> None:
        self.root = root
        self._renderer = renderer
        self._location = location

    def exception_fields(self, nominal: NominalId) -> Mapping[str, ShowPosition]:
        return self._renderer._exception_fields(nominal, self._location)

    def custom_text(self, position: ShowPosition, value: Value) -> str:
        trait = self._renderer._instance(position, self._location)
        return self._renderer._run(trait.fields["show"], value, self._location)
