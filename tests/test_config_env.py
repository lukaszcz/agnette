"""Tests for ``agm config env`` shell output."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agm.commands.config.env import shell_env_delta
from agnette.core.env import source_env_files


def test_shell_env_delta_exports_changed_values_with_shell_quoting() -> None:
    statements = shell_env_delta(
        before={"UNCHANGED": "same", "CHANGED": "old"},
        after={"UNCHANGED": "same", "CHANGED": "new value", "ADDED": "quote'value"},
    )

    assert statements == [
        "export ADDED='quote'\"'\"'value'",
        "export CHANGED='new value'",
    ]


def test_shell_env_delta_unsets_removed_values() -> None:
    statements = shell_env_delta(
        before={"REMOVED": "1", "UNCHANGED": "same"},
        after={"UNCHANGED": "same"},
    )

    assert statements == ["unset REMOVED"]


def test_shell_env_delta_skips_unset_for_unsafe_removed_name() -> None:
    statements = shell_env_delta(
        before={"BAD-NAME": "old", "GOOD": "keep"},
        after={"GOOD": "keep"},
    )

    assert statements == []


def test_shell_env_delta_skips_names_that_shell_cannot_assign() -> None:
    statements = shell_env_delta(
        before={"BAD-NAME": "old"},
        after={"BAD-NAME": "new", "ALSO.BAD": "1", "GOOD_NAME": "ok"},
    )

    assert statements == ["export GOOD_NAME=ok"]


def test_shell_env_delta_skips_special_shell_parameters() -> None:
    statements = shell_env_delta(
        before={
            "_": "old-last-arg",
            "PWD": "/old",
            "OLDPWD": "/previous",
            "SHLVL": "1",
            "UID": "1000",
            "REMOVED": "1",
        },
        after={
            "_": "new-last-arg",
            "PWD": "/new",
            "OLDPWD": "/old",
            "SHLVL": "2",
            "UID": "1001",
            "ADDED": "1",
        },
    )

    assert statements == [
        "unset REMOVED",
        "export ADDED=1",
    ]


class TestSourceEnvFiles:
    def test_exits_on_nonzero_returncode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failing file is named even when it printed nothing itself."""
        env_file = tmp_path / "bad.sh"
        env_file.write_text("exit 42\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            source_env_files([env_file])
        assert exc_info.value.code == 42
        err = capsys.readouterr().err
        assert err.startswith("error: ")
        assert "bad.sh" in err
        assert "42" in err

    def test_bash_diagnostics_precede_the_error_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("echo from-the-script >&2\nfalse\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            source_env_files([env_file], env={})
        lines = capsys.readouterr().err.splitlines()
        assert lines[0] == "from-the-script"
        assert lines[-1].startswith("error: cannot source")

    def test_a_failing_files_output_is_a_diagnostic_on_stderr(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("echo printed-out\nfalse\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            source_env_files([env_file], env={})
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.splitlines()[0] == "printed-out"

    def test_an_absent_bash_is_reported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("export A=1\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            source_env_files([env_file], env={"PATH": str(tmp_path)})
        assert exc_info.value.code == 1
        assert "bash is not installed" in capsys.readouterr().err

    def test_ignores_stdout_from_sourced_files(self, tmp_path: Path) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text(
            f'printf "%s\\n" "{tmp_path}"\nexport VALUE=from-env\n',
            encoding="utf-8",
        )

        result = source_env_files([env_file], env={})

        assert result["VALUE"] == "from-env"
        assert all(str(tmp_path) not in key for key in result)
