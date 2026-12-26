"""Generic string-parsing helpers shared across AgM layers."""

from __future__ import annotations

import decimal
import re
from threading import TIMEOUT_MAX

from agnette.util.decimal import AGL_DECIMAL_CONTEXT, decimal_in_range

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
_DURATION = re.compile(rf"([0-9]+(?:\.[0-9]+)?)({'|'.join(_UNIT_SECONDS)})?")
_SIGNED_SECONDS = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_TOO_LONG = "duration is too long"
_TOO_SHORT = "duration is too small"


def format_timeout(seconds: float | decimal.Decimal) -> str:
    """Render parsed seconds in syntax accepted by :func:`read_duration`."""
    return f"{format(decimal.Decimal(str(seconds)), 'f')}s"


def normalize_option_text(value: object) -> str | None:
    """Normalize a raw ``Option[text]`` config value; ``None`` means no value.

    A non-blank string passes through verbatim; a positive number becomes its
    text (``60`` -> ``"60"``); a blank string, a non-positive number, or anything
    else is none. The one reading of a configured optional setting
    (``timeout``, ``trace-file``): config files and package manifests.
    """
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if isinstance(value, (float, decimal.Decimal)) and value > 0:
        return format_timeout(value)
    return None


# How long a test run gives each test, in seconds.
DEFAULT_TEST_TIMEOUT = 60.0


class InvalidTimeoutError(ValueError):
    """Text that is no timeout; ``problem`` says why, for a caller naming the subject itself."""

    def __init__(self, value: str, problem: str) -> None:
        super().__init__(f"invalid timeout {value!r}: {problem}")
        self.value = value
        self.problem = problem


def read_duration(value: str) -> decimal.Decimal:
    """Read a duration as its number of seconds.

    Supports plain numbers (treated as seconds), which may have a sign and an exponent, and
    unsigned numbers without an exponent with a suffix: ``s`` (seconds), ``m`` (minutes),
    ``h`` (hours). Seconds are the number exactly as written; minutes and hours are converted
    in AgL's decimal context.

    Examples::

        read_duration("30")    -> Decimal("30")
        read_duration("30s")   -> Decimal("30")
        read_duration("10m")   -> Decimal("600")
        read_duration("2h")    -> Decimal("7200")

    Raises:
        InvalidTimeoutError: *value* is not such text, or its seconds are outside the AgL
            decimal range.
    """
    text = value.strip()
    if (match := _DURATION.fullmatch(text)) is not None and match.group(2) not in (None, "s"):
        try:
            return AGL_DECIMAL_CONTEXT.multiply(
                decimal.Decimal(match.group(1)), _UNIT_SECONDS[match.group(2)]
            )
        except decimal.Overflow as exc:
            raise InvalidTimeoutError(value, _TOO_LONG) from exc
    number = _SIGNED_SECONDS.fullmatch(text if match is None else match.group(1))
    if number is None:
        raise InvalidTimeoutError(
            value,
            "expected a number of seconds, or a number with unit s, m or h, such as 30, 10m or 2h",
        )
    try:
        seconds = decimal.Decimal(number.group())
    except decimal.InvalidOperation as exc:  # The exponent is beyond any representable one.
        raise InvalidTimeoutError(value, _TOO_SHORT if "e-" in text.lower() else _TOO_LONG) from exc
    if not decimal_in_range(seconds):
        raise InvalidTimeoutError(value, _TOO_LONG if seconds.adjusted() > 0 else _TOO_SHORT)
    return seconds


def duration_candidates(incomplete: str) -> list[str]:
    """Return the completions of the duration *incomplete*.

    A number gives itself with each unit and a complete duration itself; anything else,
    the empty prefix included, gives nothing.
    """
    match = _DURATION.fullmatch(incomplete)
    if match is None:
        return []
    if match.group(2) is not None:
        return [incomplete]
    return [f"{incomplete}{unit}" for unit in _UNIT_SECONDS]


def positive_timeout(seconds: decimal.Decimal, text: str | None = None) -> float:
    """Return *seconds* as a delay a thread wait can take: positive and representable.

    Raises:
        InvalidTimeoutError: they are not, naming *text*, or else the seconds.
    """
    wait = float(seconds)
    if not 0 < wait <= TIMEOUT_MAX:
        problem = "expected a positive duration" if wait <= 0 else _TOO_LONG
        raise InvalidTimeoutError(str(seconds) if text is None else text, problem)
    return wait


def parse_positive_timeout(value: str) -> float:
    """:func:`positive_timeout` of :func:`read_duration`."""
    return positive_timeout(read_duration(value), value)
