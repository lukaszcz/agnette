"""Tests for tmux session options: the pane count and the environment pinned per session."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from agnette.agm.tmux.session import create_tmux_session, validate_pane_count
from agnette.core import dry_run


class TestValidatePaneCount:
    def test_none_returns_default_four(self) -> None:
        assert validate_pane_count(["tmux", "open"], None) == 4

    @pytest.mark.parametrize("count", [1, 2, 4, 10])
    def test_positive_counts_are_accepted(self, count: int) -> None:
        assert validate_pane_count(["tmux", "open"], str(count)) == count

    @pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", "", " 4", "4a"])
    def test_non_positive_or_non_digit_counts_are_usage_errors(
        self, raw: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            validate_pane_count(["tmux", "open"], raw)
        assert exc_info.value.code == 1
        assert capsys.readouterr().err

    def test_command_path_is_passed_through_to_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            validate_pane_count(["tmux", "layout"], "bad")
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "'bad'" in err
        assert "agm tmux layout" in err


class TestSessionEnvironment:
    """Only variables a shell may assign, and not terminal or session ones, are pinned."""

    @pytest.mark.parametrize(
        ("name", "pinned"),
        [
            ("MY_CUSTOM", True),
            ("PATH", True),
            ("TMUXSOMETHING", True),
            ("SSHKEY", True),
            ("TMUX_PANE", False),
            ("TERM_PROGRAM", False),
            ("SSH_AUTH_SOCK", False),
            ("DBUS_SESSION_BUS_ADDRESS", False),
            ("XDG_RUNTIME_DIR", False),
            ("TMUX", False),
            ("1VAR", False),
            ("MY-VAR", False),
        ],
    )
    def test_variable_is_pinned_only_when_safe_and_not_session_scoped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, pinned: bool
    ) -> None:
        dry_run.set_enabled(True)

        create_tmux_session(
            detach=True,
            pane_count="1",
            session_name="s",
            cwd=tmp_path,
            env={name: "value with spaces", "KEEP": "1"},
        )

        new_session = shlex.split(capsys.readouterr().out.splitlines()[0])
        pins = [new_session[i + 1] for i, arg in enumerate(new_session) if arg == "-e"]
        assert pins == ([f"{name}=value with spaces"] if pinned else []) + ["KEEP=1"]
