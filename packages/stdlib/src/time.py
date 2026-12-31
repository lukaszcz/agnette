"""Clock, ISO-8601, and strftime operations for ``std/time``."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import NoReturn

from agl import AglException, array, nominals

from agnette.agl.runtime.boundary import raise_parse_error
from agnette.core.parse import InvalidTimeoutError, duration_candidates
from agnette.core.parse import read_duration as _read_duration
from agnette.util.text import quoted_excerpt, sentence_case

TimeParseError = nominals.std.time.TimeParseError
RangeError = nominals.std.errors.RangeError
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECONDS_PER_SECOND = Decimal(1_000_000)
_NANOSECONDS_PER_SECOND = Decimal(1_000_000_000)


def _parse_error(raw: str, reason: str) -> NoReturn:
    raise_parse_error(TimeParseError, raw, f"Could not parse time {raw!r}: {reason}")


def _seconds_from_nanoseconds(nanoseconds: int) -> Decimal:
    return Decimal(nanoseconds) / _NANOSECONDS_PER_SECOND


def _epoch_seconds(value: datetime) -> Decimal:
    utc_value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    delta = utc_value - _EPOCH
    return Decimal(delta.days * 86_400 + delta.seconds) + Decimal(delta.microseconds).scaleb(-6)


def _range_error(message: str) -> NoReturn:
    raise AglException(RangeError(message=message))


def _datetime_from_epoch(epoch: Decimal) -> datetime:
    microseconds = int(
        (epoch * _MICROSECONDS_PER_SECOND).to_integral_value(rounding=ROUND_HALF_EVEN)
    )
    try:
        return _EPOCH + timedelta(microseconds=microseconds)
    except OverflowError:
        message = f"Epoch {epoch} is outside the representable date range"
        raise AglException(RangeError(message=message)) from None


def candidates(prefix: str) -> object:
    """Return the completions of the duration *prefix*."""
    return array(duration_candidates(prefix))


def read_duration(source: str) -> Decimal:
    """Read a number of seconds, or a number with unit ``s``, ``m`` or ``h``."""
    try:
        return _read_duration(source)
    except InvalidTimeoutError as exc:
        raise_parse_error(
            TimeParseError, source, f"{sentence_case(exc.problem)}, got {quoted_excerpt(source)}"
        )


def now() -> Decimal:
    """Return the current Unix epoch timestamp with nanosecond source precision."""
    return _seconds_from_nanoseconds(time.time_ns())


def now_iso() -> str:
    """Return the current UTC time as an ISO-8601 timestamp."""
    return datetime.now(UTC).isoformat()


def monotonic() -> Decimal:
    """Return a monotonic elapsed-time clock in seconds."""
    return _seconds_from_nanoseconds(time.monotonic_ns())


def sleep(seconds: Decimal) -> None:
    """Pause the current thread for *seconds*."""
    if seconds < 0:
        _range_error(f"Sleep duration must be non-negative, got {seconds}")
    try:
        time.sleep(float(seconds))
    except OverflowError:
        _range_error(f"Sleep duration {seconds} exceeds the platform maximum")


def parse_iso(raw: str) -> Decimal:
    """Parse an ISO-8601 timestamp, interpreting offset-free input as UTC."""
    try:
        return _epoch_seconds(datetime.fromisoformat(raw))
    except (OverflowError, ValueError):
        _parse_error(raw, "expected an ISO-8601 timestamp")


def format_iso(epoch: Decimal) -> str:
    """Format Unix epoch seconds as a UTC ISO-8601 timestamp."""
    return _datetime_from_epoch(epoch).isoformat()


def format(epoch: Decimal, fmt: str) -> str:
    """Format Unix epoch seconds in UTC with a strftime format."""
    return _datetime_from_epoch(epoch).strftime(fmt)


def parse(raw: str, fmt: str) -> Decimal:
    """Parse a strptime value, interpreting offset-free input as UTC."""
    try:
        return _epoch_seconds(datetime.strptime(raw, fmt))
    except (OverflowError, ValueError) as exc:
        # Python says whether the text or the format itself is wrong.
        _parse_error(raw, str(exc))


__all__ = [
    "candidates",
    "format",
    "format_iso",
    "monotonic",
    "now",
    "now_iso",
    "parse",
    "parse_iso",
    "read_duration",
    "sleep",
]
