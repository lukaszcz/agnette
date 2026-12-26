"""AgL-native value rendering.

This module is the single implementation of value-to-text rendering used by
template interpolation, ``print``, ``as text``, the AgL ``render(...)`` builtin,
and REPL display.  Callers choose two display options:

- ``pretty``: render containers, nominal values, and JSON over multiple indented
  lines when ``True``; keep the output on one line when ``False``.
- ``quote_strings``: quote a top-level ``text`` value as an AgL string literal
  when ``True``; leave top-level text verbatim when ``False``. A top-level
  ``json`` value is value syntax (``%`` escaped inside its strings)
  when ``True`` and pure JSON when ``False``.

Nested ``text`` values (including ``text`` dict keys) are always quoted so
structured output remains parseable as AgL surface syntax, and nested ``json``
strings escape ``%`` the same way; every dict key
renders in one-line value syntax.  A record or exception renders its nominal's
``positional_fields`` bare, then the rest as ``name = value``.

Custom ``Show`` instances apply through :class:`Shows`: the value within a structure
that one shows is a quoted text literal, whatever its own type.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Protocol, assert_never, cast

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.ir.show_plans import (
    ShowArray,
    ShowCustom,
    ShowDict,
    ShowFields,
    ShowGiven,
    ShowMarker,
    ShowVariants,
)
from agnette.agl.runtime.serialize import AglNonDataValue, JsonShaped, dumps_exact
from agnette.agl.semantics.cycles import enter_value
from agnette.agl.semantics.values import (
    ArrayValue,
    BoolValue,
    ConstructorValue,
    DecimalValue,
    DescriptorValue,
    DictValue,
    ExceptionValue,
    IntValue,
    IrClosureValue,
    JsonValue,
    ObservableValue,
    ParseScopeValue,
    RecordValue,
    ShowPosition,
    TextValue,
    TraitValue,
    TypeTermValue,
    UnitValue,
    Value,
)
from agnette.agl.value_syntax.lexical import escape_interpolation_triggers, quote_text, scalar_text


class Shows(Protocol):
    """The custom ``Show`` instances of one rendering."""

    @property
    def root(self) -> ShowPosition | None:
        """The position of the rendered value."""

    def exception_fields(self, nominal: NominalId) -> Mapping[str, ShowPosition]:
        """The positions of the fields of an exception of the runtime type *nominal*."""

    def custom_text(self, position: ShowPosition, value: Value) -> str:
        """Run the custom instance at *position* on *value*."""

    def marker_text(self, position: ShowPosition) -> str:
        """Render a placeholder at *position*."""


def _indent(level: int) -> str:
    return "  " * level


def _shift_after_first(text: str, *, level: int) -> str:
    """Indent every line after the first by *level* indentation levels."""
    if "\n" not in text:
        return text
    prefix = _indent(level)
    lines = text.split("\n")
    return "\n".join((lines[0], *(prefix + line for line in lines[1:])))


def _render_child(
    value: Value,
    descriptors: ValueDescriptors,
    position: ShowPosition | None,
    shows: Shows | None,
    *,
    pretty: bool,
    level: int,
    active: "set[int] | None",
) -> str:
    if position is not None:
        position = position.resolve()
        if position is not None and isinstance(position.node, ShowMarker):
            assert shows is not None
            return shows.marker_text(position)
        if position is not None and isinstance(position.node, (ShowCustom, ShowGiven)):
            assert shows is not None
            return quote_text(shows.custom_text(position, value))
    return _render(
        cast(ObservableValue, value),
        descriptors,
        pretty=pretty,
        quote_strings=False,
        top_level=False,
        level=level,
        active=active,
        position=position,
        shows=shows,
    )


def field_positions(
    value: RecordValue | ExceptionValue,
    declared_name: str,
    position: ShowPosition | None,
    shows: Shows | None,
) -> Mapping[str, ShowPosition | None]:
    """Where each field of *value* renders from; absent ones render the derived way."""
    if isinstance(value, ExceptionValue):
        assert shows is not None
        return shows.exception_fields(value.nominal)
    if position is None:
        return {}
    node = position.node
    if isinstance(node, ShowVariants):
        node = dict(node.variants).get(declared_name, ShowFields(()))
    assert isinstance(node, ShowFields)
    return {
        name: ShowPosition.at(child, position.env, position.shown) for name, child in node.fields
    }


def _element_positions(
    position: ShowPosition,
) -> tuple[ShowPosition | None, ShowPosition | None]:
    """Where the keys and the elements of a container at *position* render from."""
    node = position.node
    env, shown = position.env, position.shown
    if isinstance(node, ShowArray):
        return None, ShowPosition.at(node.element, env, shown)
    assert isinstance(node, ShowDict)
    return ShowPosition.at(node.key, env, shown), ShowPosition.at(node.value, env, shown)


def _render_sequence(
    open_token: str,
    close_token: str,
    items: list[str],
    *,
    level: int,
    pretty: bool,
) -> str:
    if not items:
        return f"{open_token}{close_token}"
    if not pretty:
        return f"{open_token}" + ", ".join(items) + f"{close_token}"
    item_indent = _indent(level + 1)
    close_indent = _indent(level)
    body = ",\n".join(item_indent + item for item in items)
    return f"{open_token}\n{body}\n{close_indent}{close_token}"


def _has_top_level_arrow(label: str) -> bool:
    square_depth = 0
    paren_depth = 0
    for index, char in enumerate(label):
        if char == "[":
            square_depth += 1
        elif char == "]" and square_depth > 0:
            square_depth -= 1
        elif char == "(":
            paren_depth += 1
        elif char == ")" and paren_depth > 0:
            paren_depth -= 1
        elif (
            char == "-"
            and square_depth == 0
            and paren_depth == 0
            and label[index : index + 2] == "->"
        ):
            return True
    return False


def _render_function_signature(param_labels: tuple[str, ...], result_label: str) -> str:
    if not param_labels:
        params = "()"
    elif len(param_labels) == 1:
        param = param_labels[0]
        params = f"({param})" if _has_top_level_arrow(param) else param
    else:
        params = f"({', '.join(param_labels)})"
    return f"{params} -> {result_label}"


def _render(
    value: ObservableValue,
    descriptors: ValueDescriptors,
    *,
    pretty: bool,
    quote_strings: bool,
    top_level: bool,
    level: int,
    position: ShowPosition | None,
    shows: Shows | None,
    active: "set[int] | None" = None,
) -> str:
    if isinstance(value, TextValue):
        if top_level and not quote_strings:
            return value.value
        return quote_text(value.value)

    if isinstance(value, UnitValue):
        return "()"

    if isinstance(value, (IntValue, DecimalValue, BoolValue)):
        return scalar_text(value.value)

    if isinstance(value, ConstructorValue):
        return f"<constructor {descriptors.nominals[value.nominal].display_name}>"

    if isinstance(value, IrClosureValue):
        function_desc = descriptors.functions[value.function_id]
        param_labels = function_desc.param_labels or ("?",) * len(function_desc.params)
        signature = _render_function_signature(param_labels, function_desc.result_label)
        return f"<function: {signature}>"

    if isinstance(value, JsonValue):
        rendered = dumps_exact(cast(JsonShaped, value.raw), indent=2 if pretty else None)
        if not top_level or quote_strings:
            # Value syntax: escape the interpolation trigger as a text literal
            # does. JSON syntax holds it only inside strings.
            rendered = escape_interpolation_triggers(rendered)
        return _shift_after_first(rendered, level=level) if pretty else rendered

    if isinstance(value, ArrayValue):
        element_position = None if position is None else _element_positions(position)[1]
        active = enter_value(id(value), active)
        try:
            items = [
                _render_child(
                    element,
                    descriptors,
                    element_position,
                    shows,
                    pretty=pretty,
                    level=level + 1,
                    active=active,
                )
                for element in tuple(value.elements)
            ]
        finally:
            active.discard(id(value))
        return _render_sequence("[", "]", items, level=level, pretty=pretty)

    if isinstance(value, DictValue):
        key_position = element_position = None
        if position is not None:
            key_position, element_position = _element_positions(position)
        active = enter_value(id(value), active)
        try:
            items = []
            keyed: Iterable[tuple[str | Value, Value]] = (
                value.text_items() if value.is_text_keyed() else value.items()
            )
            for key, child in tuple(keyed):
                # A key is immutable data, so it needs no cycle guard, and it
                # stays on one line even in pretty output.
                rendered_key = (
                    quote_text(key)
                    if isinstance(key, str) and key_position is None
                    else _render_child(
                        TextValue(key) if isinstance(key, str) else key,
                        descriptors,
                        key_position,
                        shows,
                        pretty=False,
                        level=level + 1,
                        active=active,
                    )
                )
                rendered = _render_child(
                    child,
                    descriptors,
                    element_position,
                    shows,
                    pretty=pretty,
                    level=level + 1,
                    active=active,
                )
                items.append(f"{rendered_key}: {rendered}")
        finally:
            active.discard(id(value))
        return _render_sequence("{", "}", items, level=level, pretty=pretty)

    if isinstance(value, TraitValue):
        return f"<{descriptors.nominals[value.nominal].display_name}>"

    if isinstance(value, (RecordValue, ExceptionValue)):
        descriptor = descriptors.nominals[value.nominal]
        display_name = descriptor.display_name
        # A nullary constructor is an auto-value, so a fieldless record's bare
        # spelling round-trips as written: every fieldless record renders bare,
        # whether it is an enum member (`E::A`) or a standalone record (`Root`).
        # A fieldless exception keeps its parens, and neither can be part of a
        # cycle, so both answer before the guard is entered.
        if not value.fields:
            return display_name if isinstance(value, RecordValue) else f"{display_name}()"
        fields = (
            None
            if shows is None
            else field_positions(value, descriptor.declared_name, position, shows)
        )
        active = enter_value(id(value), active)
        try:
            positional: list[str] = []
            named: list[str] = []
            for name, child in value.fields.items():
                rendered = _render_child(
                    child,
                    descriptors,
                    None if fields is None else fields.get(name),
                    shows,
                    pretty=pretty,
                    level=level + 1,
                    active=active,
                )
                if name in descriptor.positional_fields:
                    positional.append(rendered)
                else:
                    named.append(f"{name} = {rendered}")
            items = positional + named
        finally:
            active.discard(id(value))
        return _render_sequence(f"{display_name}(", ")", items, level=level, pretty=pretty)

    if isinstance(value, (DescriptorValue, ParseScopeValue)):
        raise AglNonDataValue("type descriptor")

    if isinstance(value, TypeTermValue):
        raise AglNonDataValue("type term")

    assert_never(value)  # pragma: no cover


def render_value(
    value: Value,
    descriptors: ValueDescriptors,
    *,
    pretty: bool = False,
    quote_strings: bool = False,
    shows: Shows | None = None,
) -> str:
    """Render *value* to AgL text, reading static spellings/labels from *descriptors*.

    ``pretty=False`` keeps output single-line where possible. ``pretty=True``
    expands structured values and JSON over multiple lines with two-space
    indentation. ``quote_strings`` only controls top-level ``text`` and ``json``
    values; nested text is always quoted and nested ``json`` is always value
    syntax. ``unit`` always renders ``()``. *shows* applies custom instances within
    *value*; its root is a derived position.
    """
    return _render(
        cast(ObservableValue, value),
        descriptors,
        pretty=pretty,
        quote_strings=quote_strings,
        top_level=True,
        level=0,
        position=None if shows is None or shows.root is None else shows.root.resolve(),
        shows=shows,
    )


def render_nested(
    value: Value,
    descriptors: ValueDescriptors,
    position: ShowPosition | None,
    shows: Shows,
) -> str:
    """Render *value* at *position* as :func:`render_value` renders one within a structure.

    One line, text quoted; a custom instance at *position* shows it, quoted.
    """
    return _render_child(value, descriptors, position, shows, pretty=False, level=0, active=None)


def render_key_value_syntax(value: Value, descriptors: ValueDescriptors) -> str:
    """Render a dict key in one-line AgL value syntax: text quoted, others their own spelling.

    The one key spelling: a rendered dict's keys and a raised exception's
    ``key`` field (``KeyError``, ``DuplicateKeyError``) both use it, so a key
    always shows in the syntax it would parse back from.
    """
    return render_value(value, descriptors, quote_strings=True)
