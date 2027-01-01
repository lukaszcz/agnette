"""Tests for the idle-timeout watchdog in process helpers."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from threading import TIMEOUT_MAX

import pytest

from agnette.core.parse import (
    parse_positive_timeout,
    positive_timeout,
    read_duration,
)
from agnette.core.process import run_capture_result
from tests._proc_helpers import process_alive, wait_until, wait_until_dead
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK

# ---------------------------------------------------------------------------
# durations
# ---------------------------------------------------------------------------


class TestReadDuration:
    @pytest.mark.parametrize(
        ("value", "seconds"),
        [
            ("30", "30"),
            ("30s", "30"),
            ("10m", "600"),
            ("2h", "7200"),
            ("0.1s", "0.1"),
            ("1.5h", "5400"),
            ("0.1m", "6"),
            ("  5m  ", "300"),
            (" 30 ", "30"),
            ("0", "0"),
            ("0h", "0"),
            ("-5", "-5"),
            ("+5", "5"),
            ("1e3", "1000"),
            ("+1.5E+3", "1500"),
            ("-2e-1", "-0.2"),
        ],
    )
    def test_seconds_are_exact(self, value: str, seconds: str) -> None:
        assert read_duration(value) == Decimal(seconds)

    @pytest.mark.parametrize(
        "value", ["soon", "", ".5", "5.", "1e", "+-5", "-5m", "+5s", "1e3s", "5M", "٣s"]
    )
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

    @pytest.mark.parametrize("value", ["1e1000001", "-1e1000001", "1e" + "9" * 30])
    def test_an_exponent_out_of_range_is_a_failed_reading(self, value: str) -> None:
        with pytest.raises(ValueError, match="too long"):
            read_duration(value)

    @pytest.mark.parametrize("value", ["1e-1000100", "-1e-1000100", "1e-" + "9" * 30])
    def test_an_exponent_below_the_range_is_a_failed_reading(self, value: str) -> None:
        with pytest.raises(ValueError, match="too small"):
            read_duration(value)

    @pytest.mark.parametrize("unit", ["", "s"])
    def test_an_amount_below_the_decimal_range_is_a_failed_reading(self, unit: str) -> None:
        with pytest.raises(ValueError, match="too small"):
            read_duration("0." + "0" * 1_000_030 + "1" + unit)


class TestParsePositiveTimeout:
    def test_positive_duration_is_seconds(self) -> None:
        assert parse_positive_timeout("1.5m") == 90.0

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("0", "positive"),
            ("0h", "positive"),
            ("-5", "positive"),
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
    @pytest.mark.parametrize("seconds", [90.5, 0.001])
    def test_seconds_become_the_wait(self, seconds: float) -> None:
        assert positive_timeout(Decimal(str(seconds))) == seconds

    def test_the_longest_wait_a_thread_can_take_is_accepted(self) -> None:
        assert positive_timeout(Decimal(TIMEOUT_MAX)) == TIMEOUT_MAX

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
        result = run_capture_result(
            [sys.executable, "-c", "print('hello')"], idle_timeout=DEADLOCK_TIMEOUT
        )
        assert result.returncode == 0
        assert result.timed_out is False
        assert result.stdout.text().strip() == "hello"

    @pytest.mark.parametrize("idle_timeout", [0, 0.2])
    def test_a_silent_child_is_killed(self, idle_timeout: float) -> None:
        script = f"import time; time.sleep({OUTLIVES_DEADLOCK})"
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=idle_timeout)
        assert result.timed_out is True
        assert result.elapsed >= idle_timeout

    def test_what_a_silent_child_started_is_killed_with_it(
        self, pass_time: Callable[[float], None]
    ) -> None:
        script = f"sleep {OUTLIVES_DEADLOCK} >/dev/null 2>&1 & echo $!; wait"
        result = run_capture_result(
            ["sh", "-c", script],
            stdout_callback=lambda _text: pass_time(DEADLOCK_TIMEOUT),
            idle_timeout=DEADLOCK_TIMEOUT,
        )
        assert result.timed_out is True
        wait_until_dead(int(result.stdout.text()))

    def test_process_that_keeps_producing_output_survives_timeout(
        self, tmp_path: Path, pass_time: Callable[[float], None]
    ) -> None:
        """Output resets the idle window, so a run longer than the window survives."""
        script = (
            "import pathlib, sys, time\n"
            "for name in 'abcd':\n"
            "    print(name, flush=True)\n"
            "    while not pathlib.Path(sys.argv[1], name).exists(): time.sleep(0.01)\n"
        )

        def acknowledge_late(text: str) -> None:
            pass_time(3 * DEADLOCK_TIMEOUT)
            (tmp_path / text.strip()).touch()

        result = run_capture_result(
            [sys.executable, "-c", script, str(tmp_path)],
            stdout_callback=acknowledge_late,
            idle_timeout=4 * DEADLOCK_TIMEOUT,
        )
        assert (result.returncode, result.timed_out) == (0, False)
        assert result.stdout.text() == "a\nb\nc\nd\n"

    def test_idle_timeout_kills_after_output_stops(
        self, pass_time: Callable[[float], None]
    ) -> None:
        """Process that outputs then goes silent should be killed after timeout."""
        script = f"import time; print('initial', flush=True); time.sleep({OUTLIVES_DEADLOCK})"
        result = run_capture_result(
            [sys.executable, "-c", script],
            stdout_callback=lambda _text: pass_time(DEADLOCK_TIMEOUT),
            idle_timeout=DEADLOCK_TIMEOUT,
        )
        assert result.timed_out is True
        assert result.stdout.data == b"initial\n"

    def test_idle_timeout_remains_active_after_output_streams_close(
        self, pass_time: Callable[[float], None]
    ) -> None:
        script = (
            "import os, time; os.write(1, str(os.getpid()).encode()); os.close(1); os.close(2); "
            f"time.sleep({OUTLIVES_DEADLOCK})"
        )
        threads = threading.active_count()

        def outlast_the_streams(_text: str) -> None:
            wait_until(lambda: threading.active_count() == threads, "both streams were read out")
            pass_time(DEADLOCK_TIMEOUT)

        result = run_capture_result(
            [sys.executable, "-c", script],
            stdout_callback=outlast_the_streams,
            idle_timeout=DEADLOCK_TIMEOUT,
        )
        assert result.timed_out is True
        assert not process_alive(int(result.stdout.text()))


# ---------------------------------------------------------------------------
