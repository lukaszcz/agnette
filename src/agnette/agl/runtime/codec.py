"""Output parsing for the AgL runtime's built-in ``text`` and ``json`` formats.

``json`` is lenient by default: it extracts exactly one JSON value from chatty
output (fences/prose) using ``json-repair``, then validates strictly via
``jsonschema``. Both load only when output is decoded.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, cast

from agnette.agl.ir.contracts import (
    ArrayDecode,
    DecodeSchema,
    DictDecode,
    DictKeyForm,
    EnumDecode,
    JsonContractRequest,
    RecordDecode,
    TextContractRequest,
    is_plain_enum,
)
from agnette.agl.runtime.convert import (
    _EMPTY_DEFS,
    DefaultResolver,
    StrictJsonParseError,
    agl_validator_class,
    decode_value,
    enum_member_mismatch,
    json_excerpt,
    json_path,
    parse_json_strict,
    resolve_decode,
    validation_message,
    with_refusal,
)
from agnette.agl.runtime.request import ValidationError
from agnette.agl.runtime.slot_reading import RefusedText, UnreadText
from agnette.agl.semantics.values import TextValue, Value
from agnette.util.text import quoted

if TYPE_CHECKING:
    from jsonschema import ValidationError as JsonschemaValidationError


class OutputSource(Enum):
    """What produced the raw text a contract parses, as a failure message names it."""

    AGENT = "agent response"
    COMMAND = "command output"


# ---------------------------------------------------------------------------
# ParseResult — outcome of parse_contract_output()
# ---------------------------------------------------------------------------


class ParseResult:
    """The result of parsing a raw agent or command output string through a codec.

    ``ok``              — True iff parsing and validation succeeded.
    ``value``           — The typed Value on success; ``None`` on failure.
    ``error_msg``       — A human-readable failure description (empty on success).
    ``errors``          — Structured :class:`ValidationError` records describing
                          schema-validation failures.  Empty
                          on success and for non-validation failures (e.g. no JSON
                          could be extracted, ambiguous multi-value output).
    ``normalized_raw``  — The canonical JSON text that was actually parsed (after
                          fence stripping / repair), or ``None`` on failure.
                          Design : "the normalized (recovered) value is traced
                          alongside the raw output."
    """

    __slots__ = ("ok", "value", "error_msg", "errors", "normalized_raw")

    def __init__(
        self,
        *,
        ok: bool,
        value: Value | None,
        error_msg: str,
        errors: tuple[ValidationError, ...] = (),
        normalized_raw: str | None = None,
    ) -> None:
        self.ok = ok
        self.value = value
        self.error_msg = error_msg
        self.errors = errors
        self.normalized_raw = normalized_raw

    @classmethod
    def success(cls, value: Value, normalized_raw: str | None = None) -> "ParseResult":
        return cls(ok=True, value=value, error_msg="", normalized_raw=normalized_raw)

    @classmethod
    def failure(
        cls,
        msg: str,
        errors: tuple[ValidationError, ...] = (),
        normalized_raw: str | None = None,
    ) -> "ParseResult":
        return cls(
            ok=False,
            value=None,
            error_msg=msg,
            errors=errors,
            normalized_raw=normalized_raw,
        )


# ---------------------------------------------------------------------------
# JSON extraction helpers (lenient mode)
# ---------------------------------------------------------------------------

# Regex to capture a fenced block: ```json ... ``` or ``` ... ```
_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```")


#: Syntax-only JSON decoder: every number token and constant stays its own
#: text, so a syntactically valid document is recognized as such -- and kept
#: off the repair path, which would rewrite an unrepresentable number --
#: before :func:`~agnette.agl.runtime.convert.parse_json_strict` judges its numbers.
_SYNTAX_DECODER = json.JSONDecoder(parse_int=str, parse_float=str, parse_constant=str)


def _try_direct_parse(text: str) -> tuple[bool, str]:
    """Check whether *text* is syntactically one JSON value.

    Returns ``(success, text)`` where:
    - ``success=True`` and ``text`` is the input if it is valid JSON syntax.
    - ``success=False`` and ``text`` is empty if parsing fails.

    The returned text is the original *text* (not re-serialised), so its
    numbers are later parsed exactly.
    """
    try:
        _SYNTAX_DECODER.decode(text)
        return True, text
    except json.JSONDecodeError:
        return False, ""


# Sentinel returned by extraction when the candidate yields an *ambiguous*
# multi-value result.  See  ruling.
_AMBIGUOUS_MULTI_VALUE = object()


def _count_top_level_values(candidate: str) -> int:
    """Count complete top-level JSON values in *candidate*.

    Scans the stripped candidate with :meth:`json.JSONDecoder.raw_decode` in a
    whitespace-skipping loop.  ``{"a": 1} {"b": 2}`` and ``{"a": [1]} {"b": 2}``
    both yield ``2`` regardless of which brackets appear; a single value (even a
    fenced or bracketed one) yields ``1``.  Returns the count, capped once two
    values are seen (the caller only distinguishes 0 / 1 / 2+).

    Design ; 2+ top-level values are
    ambiguous.  If the candidate is not parseable as a run of JSON values
    (e.g. trailing prose ``json-repair`` already cleaned up), the count
    reflects only the leading values it could decode.
    """
    index = 0
    length = len(candidate)
    count = 0
    while index < length:
        # Skip whitespace between top-level values.  A run of trailing
        # whitespace makes the next ``raw_decode`` raise, ending the scan.
        while index < length and candidate[index].isspace():
            index += 1
        try:
            decoded: tuple[object, int] = _SYNTAX_DECODER.raw_decode(candidate, index)
        except json.JSONDecodeError:
            break
        end: int = decoded[1]
        count += 1
        if count >= 2:
            return count
        index = end
    return count


def _candidate_is_ambiguous_multi_value(candidate: str) -> bool:
    """Return True if *candidate* contains 2+ complete top-level JSON values."""
    return _count_top_level_values(candidate.strip()) >= 2


# One JSON-like token as json-repair reads it: a double- or single-quoted
# string, a structural character, or a bare word (an unquoted key or scalar).
_REPAIR_TOKEN_RE = re.compile(
    r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[{}\[\]:,]|[^\s{}\[\]:,\"']+"
)
_CONTAINER_OPEN_RE = re.compile(r"[{\[]")


def _member_name(token: str) -> str:
    """Return the member name a key *token* spells (quotes and escapes removed)."""
    if token[0] == '"':
        try:
            return cast(str, _SYNTAX_DECODER.decode(token))
        except json.JSONDecodeError:
            return token[1:-1]
    if token[0] == "'":
        import json_repair

        repaired = json_repair.repair_json(f"{{{token}: null}}", return_objects=True)
        return next(iter(cast(dict[str, object], repaired)))
    return token


def _has_duplicate_member(candidate: str) -> bool:
    """Return True if any JSON-like object in *candidate* repeats a member name.

    Lenient recovery repairs format damage but never resolves ambiguous
    content, and ``json-repair`` silently keeps the last duplicate. This scans
    the text handed to it: a quoted or bare token followed by ``:`` inside the
    innermost ``{`` is a key, tracked per open object. Text outside every
    container is prose and is ignored.
    """
    # One entry per open container: its key set for ``{``, ``None`` for ``[``.
    stack: list[set[str] | None] = []
    last: str | None = None
    position = 0
    while True:
        if not stack:
            opener = _CONTAINER_OPEN_RE.search(candidate, position)
            if opener is None:
                return False
            position = opener.start()
        match = _REPAIR_TOKEN_RE.search(candidate, position)
        if match is None:
            return False
        token = match.group()
        position = match.end()
        keys = stack[-1] if stack else None
        if token == ":" and keys is not None and last is not None:
            member_name = _member_name(last)
            if member_name in keys:
                return True
            keys.add(member_name)
            last = None
        elif token in "{[":
            stack.append(set() if token == "{" else None)
            last = None
        elif token in "}]":
            stack.pop()
            last = None
        elif token in ":,":
            last = None
        else:
            last = token


# JSON scalar keywords recoverable from prose (bool / null).
_SCALAR_KEYWORD_RE = re.compile(r"(?<![A-Za-z0-9_])(true|false|null)(?![A-Za-z0-9_])")
# JSON numbers recoverable from prose.
_SCALAR_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])(-?\d+(?:\.\d+)?)(?![A-Za-z0-9_.])")


def _scan_bare_scalar(text: str) -> str | None | object:
    """Recover a single bare JSON scalar (bool/null/number) embedded in prose.

    Lenient recovery strips prose around a single JSON value.
    ``json-repair`` does not pull bare scalars out of prose (e.g.
    ``"The flag is:\\nfalse"``), so this fallback finds keyword/number tokens
    via word-boundary-anchored regexes and returns the value's JSON text when
    **exactly one** is present.  Two or more distinct scalar tokens are
    ambiguous (``_AMBIGUOUS_MULTI_VALUE``); none yields ``None``.
    """
    matches = [m.group(1) for m in _SCALAR_KEYWORD_RE.finditer(text)]
    matches += [m.group(1) for m in _SCALAR_NUMBER_RE.finditer(text)]
    if not matches:
        return None
    if len(matches) >= 2:
        return _AMBIGUOUS_MULTI_VALUE
    return matches[0]


def _scan_member_tags(text: str, member_tags: tuple[str, ...]) -> set[str]:
    """Return the distinct plain-enum member tags *text* names as whole words.

    ``-`` counts as a word character (identifiers are kebab-case) and the
    longest tag wins at a position, so a tag is never read out of a longer one.
    """
    longest_first = sorted(member_tags, key=len, reverse=True)
    pattern = rf"(?<![\w-])(?:{'|'.join(re.escape(tag) for tag in longest_first)})(?![\w-])"
    return {m.group(0) for m in re.finditer(pattern, text)}


def _extract_json_text(raw: str) -> str | None | object:
    """Extract a single JSON text from potentially chatty agent output.

    Strategy (lenient mode):
    0. Check the stripped input's JSON syntax alone (:func:`_try_direct_parse`)
       — if it is one valid JSON value, return the stripped text verbatim.
       Its numbers are judged only by the later strict parse, so an
       unrepresentable number fails there instead of being rewritten by
       ``json-repair``, and full decimal precision is preserved.
    1. Check for a Markdown code fence (```json ... ``` or ``` ... ```).
       If found, try direct parse on the fenced content; if that fails,
       try ``repair_json`` on the fenced content.
    2. Fall back to ``repair_json`` on the whole raw string (handles
       prose-wrapped JSON such as "Here you go:\\n{...}").
    3. Scan the prose for a single bare scalar.
    4. Return ``None`` if no JSON value could be extracted, or the
       ``_AMBIGUOUS_MULTI_VALUE`` sentinel if json-repair fused several
       top-level values into an array.

    A candidate that needs ``json-repair`` and repeats a member name within
    one object is unrecoverable (``None``): repair never picks a duplicate's
    winner.

    When ``json-repair`` is needed, it returns the repaired JSON *text*
    (without ``return_objects=True``), which is then re-parsed strictly.
    Note that ``json-repair`` may lose decimal precision for very
    high-precision numbers; the direct-parse path (step 0 / step 1 inner)
    avoids this.
    """
    import json_repair

    stripped = raw.strip()

    # Step 0: already valid JSON → return as-is, full precision preserved.
    ok, direct = _try_direct_parse(stripped)
    if ok:
        return direct

    # Step 1: fenced block.
    fence_match = _FENCE_RE.search(stripped)
    if fence_match:
        candidate: str = fence_match.group(1).strip()
        # Ambiguity: the fenced candidate holds 2+ top-level JSON values.
        if _candidate_is_ambiguous_multi_value(candidate):
            return _AMBIGUOUS_MULTI_VALUE
        # Try direct parse on fenced content first.
        ok2, direct2 = _try_direct_parse(candidate)
        if ok2:
            return direct2
        # Fall back to repair within the fence, unless it would pick a winner.
        if _has_duplicate_member(candidate):
            return None
        repaired = json_repair.repair_json(candidate)
        if isinstance(repaired, str) and repaired and repaired not in ('""', "null"):
            return repaired

    # Step 2: repair_json on the whole string (handles prose-wrapped).
    # Ambiguity: the whole response holds 2+ top-level JSON values
    # (e.g. ``{"a":1} {"b":2}`` or ``{"a":[1]} {"b":2}``).
    if _candidate_is_ambiguous_multi_value(stripped):
        return _AMBIGUOUS_MULTI_VALUE
    if _has_duplicate_member(stripped):
        return None
    repaired_full = json_repair.repair_json(stripped)
    if isinstance(repaired_full, str) and repaired_full and repaired_full not in ('""', "null"):
        return repaired_full

    # Step 3: recover a single bare scalar (bool/null/number) from prose that
    # ``json-repair`` cannot extract (e.g. ``"The flag is:\nfalse"``).
    return _scan_bare_scalar(stripped)


def extract_json_text(raw: str) -> str | None:
    """Recover one JSON text from chatty output using the codec's recovery rules.

    The explicit ``std/json`` lenient parser calls this public adapter instead
    of maintaining a second fence/prose/repair implementation. Ambiguous and
    unrecoverable inputs both return ``None``; output contracts retain their
    distinct diagnostics through the internal extraction result.
    """
    extracted = _extract_json_text(raw)
    return extracted if isinstance(extracted, str) else None


# ---------------------------------------------------------------------------
# Typeless validation-error classification and shared JSON parse core
# ---------------------------------------------------------------------------


def _path_sort_key(error: JsonschemaValidationError) -> str:
    """A stable, comparable sort key for a jsonschema error (by path)."""
    return "/".join(str(p) for p in error.path)


def _find_enum_decode_at_path(
    decode: DecodeSchema,
    path_elements: list[object],
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
    *,
    at_key: bool = False,
) -> EnumDecode | None:
    """Navigate the decode schema to the ``EnumDecode`` at the given JSON path, if any.

    The path leads through arrays, dicts, and record fields; it ends at no enum for a
    ``bool`` dict key, whose stringified form is constrained by an ``enum`` of its own.
    *at_key*: the error is a ``propertyNames`` failure, whose path stops at the
    stringified-key object itself; the enum sought is that dict's key type.
    """
    decode = resolve_decode(decode, defs)
    elements = iter(path_elements)
    for elem in elements:
        if isinstance(decode, ArrayDecode):
            decode = decode.elem
        elif isinstance(decode, DictDecode) and decode.key_form is DictKeyForm.ENTRIES:
            # An entries array: an index, then ``key`` or ``value`` of that entry.
            decode = decode.key if next(elements, None) == "key" else decode.value
        elif isinstance(decode, DictDecode):
            decode = decode.value
        else:
            record = cast(RecordDecode, decode)
            decode = next(field.schema for field in record.fields if field.json_name == elem)
        decode = resolve_decode(decode, defs)
    if at_key and isinstance(decode, DictDecode):
        decode = resolve_decode(decode.key, defs)
    return decode if isinstance(decode, EnumDecode) else None


def _plain_enum_tags(decode: DecodeSchema, defs: Mapping[str, DecodeSchema]) -> tuple[str, ...]:
    resolved = resolve_decode(decode, defs)
    if isinstance(resolved, EnumDecode) and is_plain_enum(resolved):
        return tuple(variant.json_name for variant in resolved.variants)
    return ()


def _make_validation_error(
    error: JsonschemaValidationError,
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema],
    missing_seen: dict[tuple[object, ...], int],
) -> ValidationError:
    """Map a jsonschema error into a structured :class:`ValidationError`.

    *missing_seen* counts the ``required`` errors already mapped per instance path.
    """
    path = json_path(error.path)

    if error.validator == "required":
        # jsonschema yields one error per missing field, in ``required`` order, and
        # names the field only in its message: the n-th error at a path is the
        # n-th missing field there.
        required = cast(list[str], error.validator_value)
        instance = cast(dict[str, object], error.instance)
        missing = [field for field in required if field not in instance]
        key = tuple(error.absolute_path)
        index = missing_seen.get(key, 0)
        missing_seen[key] = index + 1
        field = missing[index]
        return ValidationError(
            category="missing_field",
            message=f"missing field {quoted(field)}",
            path=path,
            field=field,
        )
    message = validation_message(error)
    if error.validator == "additionalProperties":
        return ValidationError(category="unknown_field", message=message, path=path, field=None)
    if error.validator == "type":
        field_elem = error.path[-1] if error.path else None
        fname: str | None = field_elem if isinstance(field_elem, str) else None
        return ValidationError(category="wrong_type", message=message, path=path, field=fname)
    if error.validator in ("oneOf", "enum"):
        return _classify_enum_failure(error, path, decode_schema, defs)
    return ValidationError(category="wrong_type", message=message, path=path, field=None)


def classify_violations(
    errors: Iterable[JsonschemaValidationError],
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
) -> tuple[ValidationError, ...]:
    """Return jsonschema *errors*, in order, each worded against *decode_schema*.

    The one wording of a schema violation, whichever boundary found it: agent or
    command output, a cast, or a host parameter value. *errors* holds every error
    jsonschema yields, its per-instance order kept (a stable sort keeps it).
    """
    found = tuple(errors)
    # A slot left unread is no failure of its own.
    found = tuple(e for e in found if not isinstance(e.instance, UnreadText)) or found
    missing_seen: dict[tuple[object, ...], int] = {}
    worded = (
        (error, _make_validation_error(error, decode_schema, defs, missing_seen)) for error in found
    )
    return tuple(
        replace(result, message=with_refusal(result.message, error.instance))
        for error, result in worded
    )


def violations_summary(errors: Iterable[ValidationError]) -> str:
    """Join *errors* into one line, each naming the path of the value it rejects."""
    return "; ".join(error.describe() for error in errors)


def _classify_enum_failure(
    error: JsonschemaValidationError,
    path: str,
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
) -> ValidationError:
    """Classify an enum validation failure using the typeless ``DecodeSchema``.

    Covers a tagged enum's ``oneOf`` and a plain enum's ``oneOf``/``enum``. A failure
    at no enum (a ``bool`` dict key) keeps the generic wording.
    """
    instance = error.instance
    enum_decode = _find_enum_decode_at_path(
        decode_schema,
        list(error.absolute_path),
        defs,
        at_key="propertyNames" in error.relative_schema_path,
    )
    if enum_decode is None:
        return ValidationError(
            category="bad_case", message=validation_message(error), path=path, field=None
        )
    valid = ", ".join(v.json_name for v in enum_decode.variants)
    name = quoted(enum_decode.display_name)
    if is_plain_enum(enum_decode):
        return ValidationError(
            category="bad_case",
            message=enum_member_mismatch(enum_decode, instance),
            path=path,
            field=None,
        )
    if not isinstance(instance, dict):
        return ValidationError(
            category="bad_case",
            message=(
                f'expected an object whose "$case" names a member of enum {name} ({valid}), '
                f"got {json_excerpt(instance)}"
            ),
            path=path,
            field=None,
        )

    case_val = instance.get("$case")
    if not isinstance(case_val, str):
        return ValidationError(
            category="bad_case",
            message=f'object has no text "$case" naming a member of enum {name} ({valid})',
            path=path,
            field="$case",
        )

    known_variants = {v.json_name: v for v in enum_decode.variants}
    if case_val not in known_variants:
        return ValidationError(
            category="bad_case",
            message=(
                f'unknown "$case" {json_excerpt(case_val)} for enum {name} (valid members: {valid})'
            ),
            path=path,
            field="$case",
        )

    variant = known_variants[case_val]
    variant_field_names = [vfield.json_name for vfield in variant.fields]
    for field_name in variant_field_names:
        if field_name not in instance:
            return ValidationError(
                category="missing_field",
                message=f"enum member {quoted(case_val)} is missing field {quoted(field_name)}",
                path=path,
                field=field_name,
            )
    declared = set(variant_field_names) | {"$case"}
    for key in instance:
        if key not in declared:
            return ValidationError(
                category="unknown_field",
                message=(
                    f"enum member {quoted(case_val)} has an unexpected field {json_excerpt(key)}"
                ),
                path=path,
                field=key,
            )

    message = f"a field of enum member {quoted(case_val)} has a value of the wrong type"
    if (refused := _first_refused(error)) is not None:
        where = json_path(refused.absolute_path)
        message = with_refusal(
            f"{message}: {validation_message(refused)} at {where}", refused.instance
        )
    return ValidationError(category="bad_case", message=message, path=path, field=None)


def _first_refused(error: JsonschemaValidationError) -> JsonschemaValidationError | None:
    """Return the first failure within *error* of a text a slot's ``parse`` refused."""
    pending = list(error.context or ())
    for inner in pending:
        if isinstance(inner.instance, RefusedText):
            return inner
        pending.extend(inner.context or ())
    return None


def _parse_json_core(
    raw: str,
    schema_dict: dict[str, object],
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
    *,
    strict: bool,
    source: OutputSource,
    default_resolver: DefaultResolver | None = None,
) -> ParseResult:
    """JSON parse core of ``parse_contract_output``.

    Takes pre-compiled *schema_dict* (a JSON Schema dict) and *decode_schema*
    (a typeless ``DecodeSchema``), as embedded in the ``ContractRequest``.
    *defs* is *decode_schema*'s ``$defs`` table for a recursive target type
    (empty for a non-recursive one). *default_resolver*, when given, fills an
    omitted defaulted field (see ``runtime.convert.decode_value``).

    A lenient plain-enum target whose recovered JSON is not a member falls back
    to the one member *raw* names anywhere in its text.
    """
    if strict:
        try:
            parsed_obj = parse_json_strict(raw)
        except StrictJsonParseError as exc:
            return ParseResult.failure(
                f"{exc.message} (with strict-json, the {source.value} must be one JSON value)"
            )
        return _validate_and_decode_core(
            raw.strip(), parsed_obj, schema_dict, decode_schema, defs, default_resolver
        )

    result = _parse_recovered_json(raw, schema_dict, decode_schema, defs, default_resolver, source)
    member_tags = _plain_enum_tags(decode_schema, defs)
    if result.ok or not member_tags:
        return result
    named = _scan_member_tags(raw, member_tags)
    if not named:
        return result
    if len(named) >= 2:
        return ParseResult.failure(
            f"Ambiguous {source.value}: more than one enum member is named, but "
            "exactly one is required."
        )
    (tag,) = named
    return _validate_and_decode_core(
        json.dumps(tag, ensure_ascii=False), tag, schema_dict, decode_schema, defs
    )


def _parse_recovered_json(
    raw: str,
    schema_dict: dict[str, object],
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema],
    default_resolver: DefaultResolver | None,
    source: OutputSource,
) -> ParseResult:
    """Leniently recover one JSON value from *raw*, the output of *source*, and decode it."""
    json_text = _extract_json_text(raw)
    if json_text is _AMBIGUOUS_MULTI_VALUE:
        return ParseResult.failure(
            f"Ambiguous {source.value}: multiple JSON values were found, but "
            "exactly one is required."
        )
    if json_text is None or not isinstance(json_text, str):
        return ParseResult.failure(f"Could not extract a JSON value from the {source.value}")
    try:
        parsed_obj = parse_json_strict(json_text)
    except StrictJsonParseError as exc:
        return ParseResult.failure(f"JSON parse failed after repair attempt: {exc.message}")
    return _validate_and_decode_core(
        json_text, parsed_obj, schema_dict, decode_schema, defs, default_resolver
    )


def _validate_and_decode_core(
    json_text: str,
    parsed_obj: object,
    schema_dict: dict[str, object],
    decode_schema: DecodeSchema,
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
    default_resolver: DefaultResolver | None = None,
) -> ParseResult:
    """Validate *parsed_obj* against *schema_dict*, then decode to typed ``Value``."""
    validator = agl_validator_class()(schema_dict)
    errors = classify_violations(
        sorted(validator.iter_errors(parsed_obj), key=_path_sort_key), decode_schema, defs
    )
    if errors:
        return ParseResult.failure(
            f"Schema validation failed: {violations_summary(errors)}",
            errors=errors,
            normalized_raw=json_text,
        )
    try:
        value = decode_value(decode_schema, parsed_obj, defs, default_resolver=default_resolver)
    except ValueError as exc:
        return ParseResult.failure(f"Value conversion failed: {exc}", normalized_raw=json_text)
    return ParseResult.success(value, normalized_raw=json_text)


def parse_contract_output(
    raw: str,
    contract: "TextContractRequest | JsonContractRequest",
    *,
    effective_strict: bool,
    source: OutputSource,
    default_resolver: DefaultResolver | None = None,
) -> ParseResult:
    """Parse *raw*, the output of *source*, per a built-in-codec ``ContractRequest``.

    Handles the ``text`` passthrough and the ``json`` parse path; a
    ``JsonContractRequest`` always carries its ``json_schema``/``decode``.
    *default_resolver*, when given, fills an omitted defaulted field.
    """
    if isinstance(contract, TextContractRequest):
        return ParseResult.success(TextValue(raw))
    # The lowerer only ever writes a serialized JSON Schema object here.
    schema_raw = cast("dict[str, object]", json.loads(contract.json_schema))
    return _parse_json_core(
        raw,
        schema_raw,
        contract.decode,
        dict(contract.defs),
        strict=effective_strict,
        source=source,
        default_resolver=default_resolver,
    )
