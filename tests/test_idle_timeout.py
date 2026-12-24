"""Tests for the idle-timeout watchdog in process helpers."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.core.parse import parse_positive_timeout, parse_timeout
from agnette.core.process import run_capture_result
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK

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
            ("soon", "expected a number"),
        ],
    )
    def test_zero_unrepresentable_or_malformed_raises(self, value: str, problem: str) -> None:
        """The message says which of the three ways the value is wrong."""
        with pytest.raises(ValueError, match=problem):
            parse_positive_timeout(value)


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

    def test_idle_timeout_remains_active_after_output_streams_close(self) -> None:
        script = f"import os, time; os.close(1); os.close(2); time.sleep({OUTLIVES_DEADLOCK})"
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=0.2)
        assert result.timed_out is True


# ---------------------------------------------------------------------------
