"""Tests for the pure command normalization of agnette.agm.commands.run."""

from __future__ import annotations

from agnette.agm.commands.run import normalize_run_command


class TestNormalizeRunCommand:
    """Tests for normalize_run_command."""

    def test_strips_leading_double_dash(self) -> None:
        assert normalize_run_command(["--", "echo", "hi"]) == ["echo", "hi"]

    def test_leaves_command_unchanged_without_leading_double_dash(self) -> None:
        assert normalize_run_command(["echo", "hi"]) == ["echo", "hi"]

    def test_empty_list_returns_empty(self) -> None:
        assert normalize_run_command([]) == []

    def test_only_double_dash_returns_empty(self) -> None:
        assert normalize_run_command(["--"]) == []

    def test_double_dash_not_at_start_is_left_alone(self) -> None:
        assert normalize_run_command(["echo", "--", "arg"]) == ["echo", "--", "arg"]

    def test_multiple_double_dashes_strips_only_first(self) -> None:
        assert normalize_run_command(["--", "--", "echo"]) == ["--", "echo"]
