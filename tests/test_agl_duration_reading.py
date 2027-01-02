"""Reading a ``duration`` from text: its notation, and every place a host supplies one."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

import agnette.agm.commands.exec as exec_command
from agnette.agl.semantics.values import ArrayValue, BoolValue, DecimalValue, TextValue
from tests._agl_helpers import eval_ok, repl_session, write_file_program
from tests._exec_helpers import exec_args_no_trace, write_home_config
from tests.test_cli_registered_commands import invoke

Run = Callable[..., str]


def test_parse_reads_the_seconds_exactly() -> None:
    session = repl_session()
    seconds = {
        "30": "30",
        "30s": "30",
        "30m": "1800",
        "2h": "7200",
        "0.1s": "0.1",
        "1.5h": "5400",
        " 5m ": "300",
        "0h": "0",
        "-5": "-5",
        "1e3": "1000",
        "+5": "5",
        "+1e3": "1000",
    }
    parses = ", ".join(f'parse("{source}")' for source in seconds)

    value = eval_ok(session, f"let durations: array[duration] = [{parses}]\ndurations").value

    assert isinstance(value, ArrayValue)
    assert all(isinstance(element, DecimalValue) for element in value.elements)
    assert dict(zip(seconds, value.elements, strict=True)) == {
        source: DecimalValue(Decimal(number)) for source, number in seconds.items()
    }


def test_other_text_is_no_duration() -> None:
    session = repl_session()
    eval_ok(
        session,
        "def refused(source: text) -> text =\n"
        "  case try-parse::[duration](source) of\n"
        '    | Ok(_) => "read"\n'
        "    | Err(error) => error.target-type",
    )

    for source in ("soon", "", ".5", "5d", "30 m", "-5m", "m"):
        assert eval_ok(session, f'refused("{source}")').value == TextValue("duration"), source


def test_reading_back_what_is_shown_gives_the_duration() -> None:
    session = repl_session()
    eval_ok(session, "import std/time::{second, minute, hour}")
    eval_ok(
        session,
        "let samples: array[duration] = [0, second, minute, hour, 1.5 * hour, 0.1, -5,\n"
        "  0.0000000000000000001, 100000000000000000000000000000000000000.5]",
    )

    eval_ok(session, "def reads-back(t: duration) -> bool = parse::[duration](show(t)) == t")

    assert eval_ok(session, "samples.map(reads-back).all(fn(x) => x)").value == BoolValue(True)


def test_generic_code_reads_a_duration_by_its_notation() -> None:
    session = repl_session()
    eval_ok(session, "def load-any[T]{Parse[T]}(s: text) -> T = parse(s)")

    value = eval_ok(session, 'load-any::[duration]("30m") + load-any::[duration]("30s")').value

    assert value == DecimalValue(Decimal(1830))


@pytest.fixture()
def run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    """Execute a program file of the given source and return what it prints."""

    def execute(source: str, *tokens: str) -> str:
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, source)
        exec_command.run(exec_args_no_trace(agl_file, argument_tokens=list(tokens)))
        return capsys.readouterr().out

    return execute


_WAIT = "program def main(wait: duration, @arg-named limit: Option[duration] = None) =\n"
_PRINT_WAIT = _WAIT + "  print(wait)\n  print(limit)\n"


def test_the_command_line_takes_the_notation(run: Run) -> None:
    out = run(_PRINT_WAIT, "30m", "--limit", "1.5h")

    assert out == "1800\nOption::Some(value = 5400)\n"


def test_an_environment_variable_takes_the_notation(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WAIT", "2m")

    assert run('program def main(@opt-env("WAIT") wait: duration) = print(wait)\n') == "120\n"


@pytest.mark.parametrize(("configured", "shown"), [('"30m"', "1800"), ("60", "60"), ("0.5", "0.5")])
def test_a_config_file_takes_the_notation_or_seconds(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str, shown: str
) -> None:
    write_home_config(tmp_path, monkeypatch, f"[prog.main]\nwait = {configured}\n")

    assert run("program def main(wait: duration) = print(wait)\n") == f"{shown}\n"


@pytest.mark.parametrize(
    "text", ["soon", "9" * 1_000_001 + "h", "9" * 1_000_001], ids=["word", "hours", "seconds"]
)
def test_the_command_line_rejects_what_is_no_duration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    agl_file = tmp_path / "prog.agl"
    write_file_program(agl_file, _PRINT_WAIT)

    with pytest.raises(SystemExit) as exit_info:
        exec_command.run(exec_args_no_trace(agl_file, argument_tokens=[text]))

    assert exit_info.value.code == 1
    assert capsys.readouterr().out == ""


def test_a_path_and_a_duration_are_configured_together(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = write_home_config(tmp_path, monkeypatch, '[prog.main]\nlog = "~/x"\nwait = "30m"\n')
    source = "program def main(log: path, wait: duration) =\n  print(log)\n  print(wait)\n"

    assert run(source) == f"{home}/x\n1800\n"


def test_an_alias_of_duration_takes_the_notation(run: Run) -> None:
    source = (
        "type wait = duration\n"
        "program def main(pause: wait) =\n"
        '  let more: wait = parse("2m")\n'
        "  print(pause)\n"
        "  print(more)\n"
    )

    assert run(source, "1.5h") == "5400\n120\n"


def test_help_names_the_notation_in_the_placeholder(tmp_path: Path) -> None:
    agl_file = tmp_path / "prog.agl"
    write_file_program(agl_file, _PRINT_WAIT)

    result = invoke(CliRunner(), ["exec", str(agl_file), "--help"])

    assert "--limit DURATION" in result.output


def test_the_http_timeout_option_takes_the_notation(run: Run) -> None:
    source = "import std/http\nprogram def main() = print(http::timeout)\n"

    assert run(source, "--http-timeout", "2m") == "Option::Some(value = 120)\n"


def test_a_configured_http_timeout_takes_the_notation(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_home_config(tmp_path, monkeypatch, '[exec]\n"std.http.http-timeout" = "30s"\n')
    source = "import std/http\nprogram def main() = print(http::timeout)\n"

    assert run(source) == "Option::Some(value = 30)\n"
