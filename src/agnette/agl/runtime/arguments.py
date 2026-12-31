"""Runtime program-argument binding: host-supplied raw values -> checked ``Value``s.

A program's arguments are host parameters like any
other (:mod:`agnette.agl.runtime.param_resolution` ranks and decodes them):
:func:`bind_positional_arguments` maps the positional ones onto parameter names
through the shared zone binder (``agnette.agl.semantics.arguments``),
:func:`decode_program_argument` and :func:`decode_host_param` decode a raw value
through its ``ParamDecoder``, and :func:`complete_program_arguments` fills the
remaining defaults and reports the missing required ones. Every violation is a
pre-execution :class:`~agnette.agl.diagnostics.Diagnostic`, anchored at the offending
parameter's declaration span — or the program's own span when no single
parameter is at fault (an excess or misdirected positional argument, an unknown name).
"""

from __future__ import annotations

import enum
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, assert_never, cast

from agnette.agl.diagnostics import Diagnostic, diagnostic_from_span
from agnette.agl.ir.nodes import UseDefault
from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey
from agnette.agl.runtime.messages import invalid_value_message
from agnette.agl.semantics.arguments import (
    ArgumentBindingError,
    ArgumentBindingErrorKind,
    BindParam,
    bind_arguments,
)
from agnette.agl.zones import ParamZone
from agnette.util.text import counted, name_clause, quoted, quoted_excerpt
from agnette.util.unicode import require_scalar_text, surrogate_index, visible_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from collections.abc import Set as AbstractSet
    from contextlib import AbstractContextManager

    from agnette.agl.ir.contracts import DecodeSchema, ParamDecoder
    from agnette.agl.ir.program import ExecutableProgram, IrProgramParam
    from agnette.agl.runtime.convert import DefaultResolver
    from agnette.agl.runtime.slot_reading import PlanCursor
    from agnette.agl.runtime.types import ProgramDeclInfo, ProgramParamInfo
    from agnette.agl.semantics.values import Value
    from agnette.agl.syntax.spans import SourceSpan
    from agnette.core.origin import HostValue

__all__ = [
    "NativeText",
    "OptionSome",
    "Unparsed",
    "ParamTier",
    "bind_positional_arguments",
    "complete_program_arguments",
    "decode_host_param",
    "decode_param_value",
    "decode_program_argument",
    "TextReader",
    "host_param_name",
    "default_program_arguments",
    "diagnose_process_environment",
    "duplicate_argument_diagnostic",
    "option_none_raw",
    "positional_only_by_name_diagnostic",
    "program_signature",
    "unknown_argument_diagnostic",
]


def diagnose_process_environment(
    environment: "Mapping[str, str] | None",
) -> Diagnostic | None:
    """Return a diagnostic for the first environment entry that is not valid Unicode.

    The host decodes the process environment with ``surrogateescape``, so a
    name or value can carry a surrogate that AgL ``text`` must never hold. It
    is reported here, before execution, rather than at whichever interpolation
    hole or ``std/env`` read first encodes it. Both the value and the name are
    rendered with :func:`visible_text`, so building the diagnostic cannot fail
    in turn.
    """
    if environment is None:
        return None
    for name, value in environment.items():
        if surrogate_index(name) is not None or surrogate_index(value) is not None:
            return Diagnostic(
                message=(
                    f"environment variable {visible_text(name)} is not "
                    f"valid UTF-8: '{visible_text(value)}'"
                )
            )
    return None


def _missing_required_message(name: str, decoder: "ParamDecoder") -> str:
    """The diagnostic message for the missing required program argument *name*, read by *decoder*.

    The sole place this wording is generated: every diagnostic that reports
    a missing required program argument, however it is reached, calls this.
    """
    return f"Missing required program argument {quoted(name)}, of type {decoder.target_type_label}"


class ParamTier(enum.IntEnum):
    """The sources a host parameter's value comes from, lowest precedence first."""

    #: The declaration route and a package manifest's ``[config]``.
    DECLARED = 0
    #: The selected program's own ``@config`` entries.
    CONFIG = 1
    #: An ``@inherit`` address.
    INHERITED = 2
    #: The selected program's route in the config tables.
    CONFIGURED = 3
    #: The command line or environment.
    SUPPLIED = 4


def host_param_name(key: HostParamKey) -> str:
    """Return *key*'s qualified name as written in source, without the entry module's name."""
    if isinstance(key, FunctionParamKey):
        module, path = key.module, (*key.scope_path, key.function, key.param)
    else:
        module, scope_path, name = key
        path = (*scope_path, name)
    return "::".join(path if module.is_entry else (module.display(), *path))


@dataclass(frozen=True, slots=True)
class ProgramParameter:
    """One ``program def`` value parameter, fused for binding and diagnostics.

    ``name``, ``kind``, and ``has_default`` drive zone binding; ``span`` is
    its declaration span, the anchor for a diagnostic naming this parameter; ``decoder`` decodes one
    raw host-supplied value into this parameter's checked type.
    """

    name: str
    kind: "ParamZone"
    has_default: bool
    span: "SourceSpan"
    decoder: "ParamDecoder"


@dataclass(frozen=True, slots=True)
class ProgramSignature:
    """A program's parameter signature, ready for binding and diagnostics.

    ``span`` anchors a diagnostic that names no single parameter (an unknown
    name, or an excess/misdirected positional argument). Build with
    :meth:`fuse` from the two independent descriptions a host has on hand —
    never pair ``IrProgramParam``/``ProgramParamInfo`` tuples by hand.
    """

    parameters: "tuple[ProgramParameter, ...]"
    span: "SourceSpan"

    @classmethod
    def fuse(
        cls,
        params: "tuple[IrProgramParam, ...]",
        infos: "tuple[ProgramParamInfo, ...]",
        span: "SourceSpan",
    ) -> "ProgramSignature":
        """Pair each executable parameter with its declaration info, by name.

        *params* (an executable's per-program decoders) and *infos* (a
        program declaration's spans and types) describe the same parameters
        independently. Pairing them by name — rather than assuming matching
        order — means a reordering between the two sources can never produce
        a wrong pairing. Both are built from the same declaration, so a name
        present in one and absent from the other is a compiler bug.
        """
        infos_by_name = {info.name: info for info in infos}
        parameters = []
        for param in params:
            info = infos_by_name[param.name]
            parameters.append(
                ProgramParameter(
                    name=param.name,
                    kind=param.kind,
                    has_default=info.has_default,
                    span=info.span,
                    decoder=param.external_decoder,
                )
            )
        return cls(parameters=tuple(parameters), span=span)


def option_none_raw() -> object:
    """Return the ``None`` envelope :func:`decode_param_value` takes for an ``Option[T]``."""
    return {"$case": "None"}


@dataclass(frozen=True, slots=True)
class OptionSome:
    """A host-supplied optional enum's ``Some`` raw payload, awaiting decode.

    Boxes the raw ``VALUE`` a CLI flag or config table supplied for an
    ``Option[T]`` or ``Optional[T]`` parameter
    (:func:`~agnette.host_params.projection.token_raw_value` and
    ``native_raw_value`` build it) so :func:`decode_param_value` can decode ``value`` against the
    ``Some`` variant's own field type before wrapping it back into the enum's
    JSON shape — a string is read through the same host-text dispatch as any
    other textual value; a native value is already decoded data.
    """

    value: object


@dataclass(frozen=True, slots=True)
class NativeText:
    """A string a config table holds for a ``json`` slot: the value itself, not JSON text.

    The program's own ``Parse`` reads it as written; the derived reading gets it JSON-encoded.
    """

    value: str


class Unparsed(ValueError):
    """The program's own reading has no value for a text; no effect of it was refused."""


@dataclass(frozen=True, slots=True)
class TextReader:
    """Reads what a host supplies for a parameter with the program's own ``Parse``.

    ``read`` takes the text, the text the derived reading takes if that differs, and whether
    to try that reading. It returns the value, or raises ``ValueError`` saying why the text
    has none, :class:`Unparsed` if no reading it tried accepts it. ``planned`` yields the
    cursor over the parse plan that the strings within other data are read by, ``None``
    without one; reading them raises as ``read`` does. With ``wraps`` both read the value
    type of an ``Option``/``Optional`` parameter. ``read_payload`` reads that value type
    when a whole optional reading refuses text and the parameter has no data form.
    """

    read: "Callable[[str, str | None, bool], Value]"
    planned: "Callable[[], AbstractContextManager[PlanCursor | None]]"
    wraps: bool
    read_payload: "Callable[[str, str | None, bool], Value] | None" = None


def decode_param_value(
    decoder: "ParamDecoder",
    raw: object,
    *,
    default_resolver: "DefaultResolver | None" = None,
    trusted: bool = False,
    reader: TextReader | None = None,
) -> "Value":
    """Decode a raw host param value against *decoder* into a typed ``Value``.

    The single decode path shared by program-argument and parameter decoding
    (:func:`decode_program_argument`, :func:`decode_host_param`) and the host
    engine-config decode path
    (``runtime.engine_config.decode_engine_raw``). A textual value is read
    through the shared host-text dispatch
    (``runtime.value_decode.host_param_text_to_json``): ``text`` params
    verbatim, the standard ``Agent`` enum through its own text conventions, a
    plain enum member's bare JSON name as itself, everything else as strict
    JSON when it decodes into the slot, else AgL value syntax. An :class:`OptionSome` payload
    decodes its own ``value`` the same way (when textual) before being wrapped
    back into the optional enum's JSON shape. A native value's nested strings
    are read the same way for their own slots, a slot with a ``Parse`` of its own by
    *reader*. Every value then crosses the
    canonical JSON boundary (JSON-Schema validation, then the typeless
    ``decode_value`` walk).
    *default_resolver*, when given, fills an omitted defaulted field nested in
    *raw* (see ``runtime.convert.decode_value``); omitted, such a field is an
    ordinary missing-field error. The host engine-config decode path supplies
    its own resolver, reading a reserved record's field defaults as host-side
    constants rather than evaluating IR (no program exists yet there) — see
    ``runtime.engine_config.decode_engine_raw``. A *trusted* value (fixed host data
    known to fit) skips JSON-Schema validation, which costs a ``jsonschema`` import.

    An ``Option``/``Optional`` takes its value's text or data only in an
    :class:`OptionSome`, and otherwise only its other members' envelopes. A textual value,
    also in an :class:`OptionSome`, is read by *reader* when given. Where that reads a whole
    ``Option`` and fails, the text is read as its value type, as without a ``Parse`` of the
    ``Option``'s own; plain text is read whole only by such a ``Parse``. A *decoder* without
    a decode plan takes nothing but that and its optional envelopes.

    :raises ValueError: on a type/shape mismatch, schema-validation failure, or a raw
        string that is not valid Unicode (:class:`~agnette.util.unicode.LoneSurrogateError`).
    """
    from agnette.agl.runtime.serialize import dumps_exact
    from agnette.agl.semantics.values import RecordValue

    wrapped = isinstance(raw, OptionSome)
    text = raw.value if isinstance(raw, OptionSome) else raw
    encoded: str | None = None
    if isinstance(text, NativeText):
        text = require_scalar_text(text.value)
        encoded = dumps_exact(text, indent=None)
        if reader is None:
            raw = OptionSome(encoded) if wrapped else encoded

    decode = partial(
        _decode_data,
        decoder,
        reader=reader,
        default_resolver=default_resolver,
        trusted=trusted,
    )
    schema = decoder.decode
    # Whether a ``Parse`` of the whole parameter reads *raw*.
    parsed_whole = reader is not None and not reader.wraps and isinstance(text, str)
    if decoder.envelopes and not wrapped and not parsed_whole:
        if isinstance(raw, dict) and raw.keys() == {"$case"}:
            tag = cast("dict[str, object]", raw)["$case"]
            nominal = dict(decoder.envelopes).get(tag) if isinstance(tag, str) else None
            if nominal is not None and tag != "Some":
                return RecordValue(nominal=nominal, fields={})
        raise ValueError("expected an OptionSome, or a None or Default envelope")
    if reader is not None and isinstance(text, str):
        # The derived reading of a whole ``Option`` would not take its value's text.
        whole = wrapped and not reader.wraps
        try:
            value = reader.read(require_scalar_text(text), encoded, not whole)
        except Unparsed as exc:
            if not whole:
                raise
            if schema is None:
                if reader.read_payload is None:
                    raise
                try:
                    payload = reader.read_payload(text, encoded, True)
                except Unparsed as refused:
                    raise ValueError(f"{exc}; {refused}") from refused
                return RecordValue(
                    nominal=dict(decoder.envelopes)["Some"], fields={"value": payload}
                )
            try:
                return decode(
                    raw if encoded is None else OptionSome(encoded),
                    payload_text=text,
                    payload_derived_text=encoded,
                )
            except ValueError as derived:
                raise ValueError(f"{exc}; read as data: {derived}") from derived
        if not reader.wraps:
            return value
        return RecordValue(nominal=dict(decoder.envelopes)["Some"], fields={"value": value})
    if schema is None:
        raise ValueError("expected text")
    return decode(raw)


def _decode_data(
    decoder: "ParamDecoder",
    raw: object,
    *,
    reader: TextReader | None,
    default_resolver: "DefaultResolver | None",
    trusted: bool,
    payload_text: str | None = None,
    payload_derived_text: str | None = None,
) -> "Value":
    """Decode *raw* against *decoder*'s decode plan (see :func:`decode_param_value`)."""
    from agnette.agl.runtime.accepted_values import record_accepted, was_accepted
    from agnette.agl.runtime.convert import decode_value, parse_json_strict, validator_for_schema
    from agnette.agl.runtime.serialize import JsonShaped, dumps_exact
    from agnette.agl.runtime.slot_reading import RefusedText, wire_value
    from agnette.agl.runtime.value_decode import (
        host_data_to_json,
        host_param_text_to_json,
        option_some_field_schema,
        option_some_json_name,
        option_some_nominal,
    )

    defs = dict(decoder.defs)
    schema = decoder.decode
    assert schema is not None

    def native_to_json(
        value: object, schema: "DecodeSchema", cursor: "PlanCursor | None"
    ) -> object:
        """Cross an already-native (non-string) host value into JSON-native form.

        Round-trips through the same strict-parse boundary a textual value's
        JSON branch uses, so a native ``float`` becomes an exact ``Decimal``,
        and a value with no JSON shape (a TOML datetime, say) or a non-finite
        number reports a clean error instead of reaching JSON-Schema
        validation as a foreign type. A string nested in it is then read as
        *schema*'s slot reads host text, so a string means the same at every
        depth. Shared by the top-level native branch and an ``OptionSome``
        payload's non-string inner value, so neither can drift from the other.
        """
        if not _is_json_shaped(value):
            raise ValueError(f"expected a JSON-compatible value, got {type(value).__name__}")
        return host_data_to_json(
            parse_json_strict(dumps_exact(cast(JsonShaped, value), indent=None)),
            schema,
            defs,
            cursor=cursor,
        )

    obj: object
    content = raw.value if isinstance(raw, OptionSome) else raw
    needs_plan = _contains_host_text(content)
    with nullcontext() if reader is None or not needs_plan else reader.planned() as cursor:
        if isinstance(raw, OptionSome):
            inner = raw.value
            field_schema = option_some_field_schema(schema, defs)
            # A plan of the whole ``Option`` leads to its value through ``Some``.
            if cursor is not None and reader is not None and not reader.wraps:
                structure = cursor.structure()
                some = structure and structure.member(option_some_nominal(schema, defs))
                cursor = some and some.field("value")
            marked = (
                cursor.mark(payload_text)
                if cursor is not None and payload_text is not None
                else None
            )
            if marked is not None:
                inner_obj = marked.slot.read(marked.text, payload_derived_text, derive=False)
                if isinstance(inner_obj, RefusedText):
                    assert cursor is not None
                    inner_obj = host_param_text_to_json(
                        require_scalar_text(cast(str, inner)),
                        field_schema,
                        defs,
                        cursor=cursor.structure(),
                    )
            elif isinstance(inner, str):
                inner_obj = host_param_text_to_json(
                    require_scalar_text(inner), field_schema, defs, cursor=cursor
                )
            else:
                inner_obj = native_to_json(inner, field_schema, cursor)
            obj = {"$case": option_some_json_name(schema, defs), "value": inner_obj}
        elif isinstance(raw, str):
            # Text reaches here with a reader only once that has refused it as a whole.
            obj = host_param_text_to_json(require_scalar_text(raw), schema, defs, cursor=cursor)
        else:
            obj = native_to_json(raw, schema, cursor)
        wire = wire_value(obj)
        if not trusted and not was_accepted(decoder.json_schema, wire):
            validation_errors = list(validator_for_schema(decoder.json_schema).iter_errors(wire))
            if validation_errors:
                # The codec's JSON-recovery dependency is costly to import.
                from agnette.agl.runtime.codec import classify_violations, violations_summary

                raise ValueError(
                    violations_summary(classify_violations(validation_errors, schema, defs))
                )
            record_accepted(decoder.json_schema, wire)
        return decode_value(schema, obj, defs, default_resolver=default_resolver)


def _contains_host_text(value: object) -> bool:
    """Whether native data contains text, including table keys."""
    if isinstance(value, str):
        return True
    if isinstance(value, list):
        return any(_contains_host_text(item) for item in value)
    if isinstance(value, dict):
        return bool(value)
    return False


def program_signature(
    executable: "ExecutableProgram", program: "ProgramDeclInfo"
) -> ProgramSignature:
    """Fuse *program*'s declaration info with *executable*'s signature.

    *program* and *executable* must describe the same selected program.
    """
    program_symbol = executable.program_symbols[program.node_id]
    return ProgramSignature.fuse(
        executable.program_signatures[program_symbol], program.parameters, program.span
    )


def bind_positional_arguments(
    signature: ProgramSignature, positional: "tuple[HostValue, ...]"
) -> "tuple[dict[str, HostValue], tuple[Diagnostic, ...]]":
    """Map *positional* raw values onto *signature*'s parameter names, in zone order.

    The shared zone binder is positional-greedy; a host supplies plain values rather
    than AST expressions, so no item is ever treated as a bare name. Returns the raw
    value of each positionally bound parameter, or one diagnostic for an excess or
    misdirected positional argument.
    """
    bind_params = [
        BindParam(name=p.name, kind=p.kind, has_default=True) for p in signature.parameters
    ]
    try:
        bound = bind_arguments(bind_params, positional, [])
    except ArgumentBindingError as exc:
        return {}, (_diagnose_binding_error(exc, signature, positional),)
    return {
        param.name: item
        for param, item in zip(signature.parameters, bound, strict=True)
        if item is not None
    }, ()


def _unparsable(raw: object, target_label: str, reason: Exception) -> str:
    """Word why host value *raw* does not decode as *target_label*, quoting *raw*."""
    from agnette.agl.runtime.convert import json_excerpt

    payload = raw.value if isinstance(raw, OptionSome) else raw
    if isinstance(payload, NativeText):
        payload = payload.value
    given = quoted_excerpt(payload) if isinstance(payload, str) else json_excerpt(payload)
    return f"could not parse {given} as {target_label}: {reason}"


def decode_program_argument(
    param: ProgramParameter,
    raw: "HostValue",
    *,
    default_resolver: "DefaultResolver | None" = None,
    reader: TextReader | None = None,
) -> "Value | Diagnostic":
    """Decode *raw* against *param*'s decoder; a failure is a diagnostic at its declaration.

    *default_resolver*, when given, fills an omitted defaulted field nested in *raw*
    (see :func:`decode_param_value`).
    """
    from agnette.agl.runtime.convert import StrictJsonParseError

    try:
        return decode_param_value(
            param.decoder, raw.value, default_resolver=default_resolver, reader=reader
        )
    except (StrictJsonParseError, ValueError) as exc:
        return diagnostic_from_span(
            invalid_value_message(
                f"program argument '{param.name}'",
                raw.origin.label,
                _unparsable(raw.value, param.decoder.target_type_label, exc),
            ),
            param.span,
        )


def unknown_argument_diagnostic(signature: ProgramSignature, name: str) -> Diagnostic:
    """Return the diagnostic for a value of a program argument *signature* does not declare."""
    known = [
        param.name for param in signature.parameters if param.kind is not ParamZone.POSITIONAL_ONLY
    ]
    clause = name_clause(name, known, "arguments accepted by name")
    message = f"Unknown program argument {quoted(name)}"
    return diagnostic_from_span(f"{message}; {clause}" if clause else message, signature.span)


def duplicate_argument_diagnostic(param: ProgramParameter) -> Diagnostic:
    """Return the diagnostic for the argument *param* given both positionally and by name."""
    return diagnostic_from_span(
        f"Program argument {quoted(param.name)} is given both by position and by name; "
        "give it once",
        param.span,
    )


def positional_only_by_name_diagnostic(param: ProgramParameter) -> Diagnostic:
    """Return the diagnostic for a value of the positional-only *param* supplied by name."""
    return diagnostic_from_span(
        f"Program argument {quoted(param.name)} is positional-only; "
        "give its value by position, without the name",
        param.span,
    )


def complete_program_arguments(
    signature: ProgramSignature,
    values: "Mapping[str, Value]",
    *,
    failed: "AbstractSet[str]" = frozenset(),
) -> "tuple[tuple[Value | UseDefault, ...], tuple[Diagnostic, ...]]":
    """Return one entry per parameter, in declaration order, from the decoded *values*.

    A parameter *values* lacks takes ``UseDefault`` when it has a default and is
    otherwise reported missing, every missing required one in a single pass; a name in
    *failed* already has a decode diagnostic and is skipped. Returns ``(entries, ())``
    ready for ``IrInterpreter.run``'s ``arguments`` — a zero-parameter program returns
    ``((), ())``, so a caller must key success off the diagnostics tuple — or
    ``((), diagnostics)``.
    """
    entries: "list[Value | UseDefault]" = []
    diagnostics: list[Diagnostic] = []
    for index, param in enumerate(signature.parameters):
        if param.name in values:
            entries.append(values[param.name])
        elif param.name in failed:
            continue
        elif param.has_default:
            entries.append(UseDefault(param_index=index))
        else:
            diagnostics.append(
                diagnostic_from_span(
                    _missing_required_message(param.name, param.decoder), param.span
                )
            )
    if diagnostics or failed:
        return (), tuple(diagnostics)
    return tuple(entries), ()


def decode_host_param(
    executable: "ExecutableProgram",
    key: HostParamKey,
    raw: "HostValue",
    *,
    default_resolver: "DefaultResolver | None" = None,
    reader: TextReader | None = None,
) -> "Value | Diagnostic":
    """Decode a module- or function-parameter value *raw* against *executable*'s tables.

    An unknown *key* or a malformed value is a diagnostic (the latter at the parameter's
    declaration). *default_resolver*, when given, fills a defaulted field a value omits
    (built by the caller over *executable*'s own real nominal table).
    """
    from agnette.agl.runtime.convert import StrictJsonParseError

    decoder = executable.param_decoders.get(key)
    if decoder is None:
        return Diagnostic(message=f"Unknown parameter '{host_param_name(key)}'")
    try:
        return decode_param_value(
            decoder, raw.value, default_resolver=default_resolver, reader=reader
        )
    except (StrictJsonParseError, ValueError) as exc:
        message = invalid_value_message(
            f"parameter '{host_param_name(key)}'",
            raw.origin.label,
            _unparsable(raw.value, decoder.target_type_label, exc),
        )
        return diagnostic_from_span(message, cast("SourceSpan", executable.param_spans[key]))


def default_program_arguments(
    signature: "tuple[IrProgramParam, ...]",
) -> "tuple[tuple[Value | UseDefault, ...], tuple[Diagnostic, ...]]":
    """Derive an argument list for a program invoked with no host-supplied values.

    Used when a caller runs a selected program without going through
    :func:`complete_program_arguments` — no argument value was ever
    collected, only the lowered signature is on hand. Every parameter defers
    to its own default (``UseDefault``); a parameter with none is reported
    with the same message :func:`complete_program_arguments` uses for an
    explicitly missing argument, without a location since no declaration span
    is reachable from an ``IrProgramParam`` alone.

    Returns ``(values, ())`` on success — one entry per parameter, in
    declaration order — or ``((), diagnostics)``, one diagnostic per missing
    required parameter.
    """
    diagnostics = tuple(
        Diagnostic(message=_missing_required_message(param.name, param.external_decoder))
        for param in signature
        if param.required
    )
    if diagnostics:
        return (), diagnostics
    return tuple(UseDefault(param_index=i) for i in range(len(signature))), ()


#: :func:`bind_positional_arguments` binds positional values only, with every parameter
#: defaulted, so only the two positional-territory violations can occur.
type StructuralBindingErrorKind = Literal[
    ArgumentBindingErrorKind.TOO_MANY_POSITIONAL,
    ArgumentBindingErrorKind.POSITIONAL_IN_NAMED_ONLY,
]


def _diagnose_binding_error(
    exc: ArgumentBindingError, signature: ProgramSignature, positional: "tuple[HostValue, ...]"
) -> Diagnostic:
    """Translate one positional zone-binding violation into a pre-execution diagnostic.

    It names the first positional value that has no parameter to bind to, and why.
    """
    index = cast(int, exc.positional_index)
    value = positional[index].value
    subject = f"Unexpected positional program argument {index + 1}" + (
        f" ({quoted_excerpt(value)})" if isinstance(value, str) else ""
    )
    named_only = [p.name for p in signature.parameters if p.kind is ParamZone.NAMED_ONLY]
    kind = cast(StructuralBindingErrorKind, exc.kind)
    match kind:
        case ArgumentBindingErrorKind.TOO_MANY_POSITIONAL:
            capable = len(signature.parameters) - len(named_only)
            reason = f"the program takes {counted(capable, 'positional argument')}"
        case ArgumentBindingErrorKind.POSITIONAL_IN_NAMED_ONLY:
            names = ", ".join(f"'{name}'" for name in named_only)
            reason = f"the remaining parameters ({names}) are named-only; supply them by name"
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)
    return diagnostic_from_span(f"{subject}: {reason}", signature.span)


def _is_json_shaped(obj: object) -> bool:
    """Return ``True`` iff *obj* is a JSON-compatible Python value.

    The closed set: ``None``, ``bool``, ``int``, a finite ``float`` or
    ``decimal.Decimal``, ``str``, ``list`` (elements recursively JSON-shaped),
    and ``dict`` (str keys, values recursively JSON-shaped).

    Used by :func:`decode_param_value` to detect non-JSON-shaped host objects
    (e.g. sets or custom classes) before attempting serialisation, so the
    caller can emit a clean diagnostic instead of a cryptic traceback.
    """
    import decimal as _decimal_mod
    import math

    if isinstance(obj, float):
        return math.isfinite(obj)
    if isinstance(obj, _decimal_mod.Decimal):
        return obj.is_finite()
    if obj is None or isinstance(obj, (bool, int, str)):
        return True
    if isinstance(obj, list):
        return all(_is_json_shaped(e) for e in obj)
    if isinstance(obj, dict):
        return all(isinstance(k, str) and _is_json_shaped(v) for k, v in obj.items())
    return False
