"""``std/config::timeout`` and ``exec``'s ``timeout`` as durations."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

import agnette.agm.commands.exec as exec_command
from agnette.core.parse import duration_candidates
from tests._agl_helpers import write_file_program
from tests._exec_helpers import exec_args_no_trace, write_home_config
from tests.test_cli_completion import _completion_values
from tests.test_cli_registered_commands import invoke

_PRINT_TIMEOUT = "import std/config\nprint std/config::timeout\n"


def _exit_code(tmp_path: Path, source: str, **engine: str) -> int | str | None:
    agl_file = tmp_path / "prog.agl"
    write_file_program(agl_file, source)
    with pytest.raises(SystemExit) as exc_info:
        exec_command.run(exec_args_no_trace(agl_file, **engine))
    return exc_info.value.code


class TestConfiguredDuration:
    @pytest.mark.parametrize(
        ("configured", "shown"),
        [
            ("60", "Option::Some(value = 60)"),
            ('"60"', "Option::Some(value = 60)"),
            ('"10m"', "Option::Some(value = 600)"),
            ('"1.5h"', "Option::Some(value = 5400)"),
            ("0.5", "Option::Some(value = 0.5)"),
            ("0", "Option::None"),
            ("-3", "Option::None"),
            ('""', "Option::None"),
            ("true", "Option::None"),
            ("[1]", "Option::None"),
        ],
    )
    def test_config_reads_as_seconds_or_none(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        configured: str,
        shown: str,
    ) -> None:
        write_home_config(tmp_path, monkeypatch, f"[exec]\ntimeout = {configured}\n")
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, _PRINT_TIMEOUT)

        exec_command.run(exec_args_no_trace(agl_file))

        assert capsys.readouterr().out == f"{shown}\n"

    @pytest.mark.parametrize("configured", ['"0"', '"soon"', '"99999999999999999999"'])
    def test_config_rejects_unusable_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str
    ) -> None:
        write_home_config(tmp_path, monkeypatch, f"[exec]\ntimeout = {configured}\n")

        assert _exit_code(tmp_path, _PRINT_TIMEOUT) == 1

    def test_a_rejection_quotes_the_configured_text(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[exec]\ntimeout = "99999999999h"\n')

        assert _exit_code(tmp_path, _PRINT_TIMEOUT) == 1
        assert repr("99999999999h") in capsys.readouterr().err


class TestCommandLineDuration:
    @pytest.mark.parametrize(
        ("flag", "seconds"),
        [("10m", "600"), ("2", "2"), ("1.5s", "1.5"), ("1e3", "1000")],
    )
    def test_reads_as_seconds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str, seconds: str
    ) -> None:
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, _PRINT_TIMEOUT)

        exec_command.run(exec_args_no_trace(agl_file, timeout=flag))

        assert capsys.readouterr().out == f"Option::Some(value = {seconds})\n"

    @pytest.mark.parametrize(
        ("flag", "problem"),
        [
            ("0h", "positive"),
            ("-5", "positive"),
            ("soon", "expected a number"),
            ("", "expected a number"),
            ("99999999999999999999", "too long"),
        ],
    )
    def test_unusable_text_is_rejected_naming_the_problem(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        flag: str,
        problem: str,
    ) -> None:
        write_home_config(tmp_path, monkeypatch, "")
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, _PRINT_TIMEOUT)

        result = invoke(CliRunner(), ["exec", "--no-trace", f"--timeout={flag}", str(agl_file)])

        assert result.exit_code == 1, result.output
        assert problem in result.output

    @pytest.mark.parametrize("flag", ["0m", "0.0s", "99999999999h", "1e400", "-5"])
    def test_a_rejection_quotes_the_text_as_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
    ) -> None:
        write_home_config(tmp_path, monkeypatch, "")
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, _PRINT_TIMEOUT)

        result = invoke(CliRunner(), ["exec", "--no-trace", f"--timeout={flag}", str(agl_file)])

        assert repr(flag) in result.output


class TestProgramDuration:
    def test_config_attribute_takes_seconds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "prog.agl"
        write_file_program(
            agl_file,
            "import std/config\n\n@config(config::timeout = Some(1800))\n"
            "program def main() -> unit = print(config::timeout)\n",
        )

        exec_command.run(exec_args_no_trace(agl_file))

        assert capsys.readouterr().out == "Option::Some(value = 1800)\n"

    def test_exec_takes_duration_arithmetic(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "prog.agl"
        write_file_program(
            agl_file,
            "import std/time::minute\n"
            'let r = shell("printf ok", timeout = Some(30 * minute))\nprint r.stdout\n',
        )

        exec_command.run(exec_args_no_trace(agl_file))

        assert capsys.readouterr().out == "ok\n"

    @pytest.mark.parametrize(
        "statement",
        ['std/config::timeout := Some("1s")\n', 'let _ = exec("true", timeout = Some("1s"))\n'],
    )
    def test_text_is_no_timeout(self, tmp_path: Path, statement: str) -> None:
        assert _exit_code(tmp_path, f"import std/config\n{statement}") == 1

    @pytest.mark.parametrize("seconds", ["0.0", "0.0 - 1", "1" + "0" * 400 + ".0"])
    @pytest.mark.parametrize(
        "statement",
        [
            "std/config::timeout := Some({})\n",
            'let _ = exec("true", timeout = Some({}))\n',
        ],
    )
    def test_unusable_seconds_raise_at_run_time(
        self, tmp_path: Path, seconds: str, statement: str
    ) -> None:
        source = f"import std/config\n{statement.format(seconds)}"

        assert _exit_code(tmp_path, source) == 2


class TestDurationCompletion:
    @pytest.mark.parametrize(
        ("incomplete", "candidates"),
        [
            ("5", ["5s", "5m", "5h"]),
            ("1.5", ["1.5s", "1.5m", "1.5h"]),
            ("5m", ["5m"]),
            ("", []),
            ("1.", []),
            ("5x", []),
            (" 5", []),
            ("soon", []),
        ],
    )
    def test_units_follow_a_number(self, incomplete: str, candidates: list[str]) -> None:
        assert duration_candidates(incomplete) == candidates

    @pytest.mark.parametrize("command", ["exec", "repl"])
    def test_the_timeout_setting_completes_units(self, command: str) -> None:
        assert _completion_values([command, "--timeout"], "5") == ["5s", "5m", "5h"]
