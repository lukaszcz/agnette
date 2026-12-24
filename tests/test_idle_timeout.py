"""Tests for the idle-timeout watchdog in process helpers."""

from __future__ import annotations

import sys
import time
from decimal import Decimal

import pytest

from agnette.core.parse import (
    parse_positive_timeout,
    parse_timeout,
    positive_timeout,
    read_duration,
)
from agnette.core.process import run_capture_result

# ---------------------------------------------------------------------------
# parse_timeout
# ---------------------------------------------------------------------------


class TestParseTimeout:
    def test_plain_integer_is_seconds(self) -> None:
        assert parse_timeout("30") == 30.0

    def test_seconds_suffix(self) -> None:
        assert parse_timeout("30s") == 30.0

    def test_minutes_suffix(self) -> None:
        assert parse_timeout("10m") == 600.0

    def test_hours_suffix(self) -> None:
        assert parse_timeout("2h") == 7200.0

    def test_fractional_value(self) -> None:
        assert parse_timeout("1.5m") == 90.0

    def test_whitespace_is_stripped(self) -> None:
        assert parse_timeout("  5m  ") == 300.0

    def test_invalid_format_raises(self) -> None:
        with pytest.raises(ValueError, match="invalid timeout 'abc': expected .*10m"):
            parse_timeout("abc")

    def test_empty_raises(self) -> None:
        with pytest.raises(ValueError, match="invalid timeout ''"):
            parse_timeout("")

    def test_zero_value(self) -> None:
        assert parse_timeout("0") == 0.0

    def test_zero_with_suffix(self) -> None:
        assert parse_timeout("0h") == 0.0


class TestReadDuration:
    @pytest.mark.parametrize(
        ("value", "seconds"),
        [("0.1s", "0.1"), ("1.5h", "5400"), ("0.1m", "6"), (" 30 ", "30")],
    )
    def test_seconds_are_exact(self, value: str, seconds: str) -> None:
        assert read_duration(value) == Decimal(seconds)

    @pytest.mark.parametrize("value", ["soon", "-5", ".5", "1e3", "5M"])
    def test_other_text_is_no_duration(self, value: str) -> None:
        with pytest.raises(ValueError, match="expected a number"):
            read_duration(value)

    @pytest.mark.parametrize(
        ("unit", "seconds"),
        [
            ("", "0.1234567890123456789012345678901234567"),
            ("s", "0.1234567890123456789012345678901234567"),
            ("m", "7.407407340740740734074074073"),
        ],
    )
    def test_only_converted_units_round(self, unit: str, seconds: str) -> None:
        assert str(read_duration("0.1234567890123456789012345678901234567" + unit)) == seconds

    @pytest.mark.parametrize("unit", ["", "s", "m", "h"])
    def test_overflow_is_a_failed_reading(self, unit: str) -> None:
        with pytest.raises(ValueError, match="too long"):
            read_duration("9" * 1_000_001 + unit)

    def test_an_amount_below_the_decimal_range_is_a_failed_reading(self) -> None:
        with pytest.raises(ValueError, match="too small"):
            read_duration("0." + "0" * 1_000_030 + "1")


class TestParsePositiveTimeout:
    def test_positive_duration_is_seconds(self) -> None:
        assert parse_positive_timeout("1.5m") == 90.0

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("0", "positive"),
            ("0h", "positive"),
            ("99999999999999999999", "too long"),
            ("9" * 400, "too long"),
            ("9" * 1_000_001, "too long"),
            ("soon", "expected a number"),
        ],
    )
    def test_zero_unrepresentable_or_malformed_raises(self, value: str, problem: str) -> None:
        """The message says which of the three ways the value is wrong."""
        with pytest.raises(ValueError, match=problem):
            parse_positive_timeout(value)


class TestPositiveTimeout:
    def test_seconds_become_the_wait(self) -> None:
        assert positive_timeout(Decimal("90.5")) == 90.5

    @pytest.mark.parametrize(
        ("seconds", "problem"),
        [("0", "positive"), ("-1", "positive"), ("1e-400", "positive"), ("1e400", "too long")],
    )
    def test_unusable_seconds_raise_naming_them(self, seconds: str, problem: str) -> None:
        with pytest.raises(ValueError, match=problem) as caught:
            positive_timeout(Decimal(seconds))
        assert Decimal(seconds) == Decimal(str(caught.value).split("'")[1])


# ---------------------------------------------------------------------------
# idle timeout
# ---------------------------------------------------------------------------


class TestIdleTimeout:
    def test_fast_command_completes_within_timeout(self) -> None:
        result = run_capture_result([sys.executable, "-c", "print('hello')"], idle_timeout=30)
        assert result.returncode == 0
        assert result.timed_out is False
        assert result.stdout.text().strip() == "hello"

    def test_idle_timeout_kills_silent_process(self) -> None:
        """A process that produces no output for the timeout period gets killed."""
        script = "import time\ntime.sleep(60)\n"  # Would hang forever
        start = time.monotonic()
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=0.5)
        elapsed = time.monotonic() - start
        assert result.timed_out is True
        # Should be killed quickly, not after 60 seconds
        assert elapsed < 5

    def test_process_that_keeps_producing_output_survives_timeout(self) -> None:
        """Output resets the idle window, so a run longer than the window survives."""
        script = (
            "import time, sys\n"
            "for i in range(12):\n"
            "    print(f'chunk {i}')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.25)\n"
        )
        # The run outlasts the window twice over, while each gap is a sixth of it.
        started = time.monotonic()
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=1.5)
        assert time.monotonic() - started > 1.5
        assert result.returncode == 0
        assert result.timed_out is False
        assert result.stdout.text() == "".join(f"chunk {i}\n" for i in range(12))

    def test_idle_timeout_kills_after_output_stops(self) -> None:
        """Process that outputs then goes silent should be killed after timeout."""
        script = "import time, sys\nprint('initial output')\nsys.stdout.flush()\ntime.sleep(60)\n"
        start = time.monotonic()
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=0.5)
        elapsed = time.monotonic() - start
        assert result.timed_out is True
        assert elapsed < 5


# ---------------------------------------------------------------------------
