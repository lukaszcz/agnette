"""How ``path`` text is read: from a host, from a configuration file and by a program."""

from __future__ import annotations

import json
import os
import pwd
from pathlib import Path

import pytest

from agnette.agm.cli_support.exec_args import ExecArgs
from agnette.agm.commands import exec_program
from tests._exec_helpers import exec_args_no_trace, exec_file_args, write_home_config

_PARAMETER = """\
program def main(
  @opt-env("P_ENV") @opt-short("z") p: {type}{default}
) -> unit =
  print(render(p, pretty = false))
"""


_POSITIONAL = """\
program def main(p: {type}) -> unit =
  print(render(p, pretty = false))
"""


def _write(tmp_path: Path, source: str) -> Path:
    program = tmp_path / "prog.agl"
    program.write_text(source, encoding="utf-8")
    return program


def _printed(capsys: pytest.CaptureFixture[str], tmp_path: Path, source: str, *tokens: str) -> str:
    exec_program.run(exec_args_no_trace(_write(tmp_path, source), argument_tokens=list(tokens)))
    return capsys.readouterr().out


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str = "") -> Path:
    monkeypatch.delenv("P_ENV", raising=False)
    return write_home_config(tmp_path, monkeypatch, config)


@pytest.mark.parametrize(
    ("type_", "default", "shown"),
    [("path", ' = "none"', '"{}"'), ("Option[path]", " = None", 'Option::Some(value = "{}")')],
)
@pytest.mark.parametrize("source", ["option", "joined", "short", "environment"])
def test_a_supplied_path_expands_the_home_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    type_: str,
    default: str,
    shown: str,
) -> None:
    home = _home(tmp_path, monkeypatch)
    tokens = {
        "option": ["--p", "~/x"],
        "joined": ["--p=~/x"],
        "short": ["-z", "~/x"],
        "environment": [],
    }[source]
    if source == "environment":
        monkeypatch.setenv("P_ENV", "~/x")

    printed = _printed(
        capsys,
        tmp_path,
        _PARAMETER.format(type=type_, default=default),
        *tokens,
    )

    assert printed == shown.format(home / "x") + "\n"


def test_a_positional_path_expands_only_the_home_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subtests: pytest.Subtests,
) -> None:
    _home(tmp_path, monkeypatch)
    for written, read in (
        ("~/x", "home/x"),
        ("a/../b", None),
    ):
        with subtests.test(written=written, read=read):
            printed = _printed(capsys, tmp_path, _POSITIONAL.format(type="path"), written)

            assert printed == f'"{written if read is None else tmp_path / read}"\n'


def test_a_named_users_home_is_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _home(tmp_path, monkeypatch)
    user = pwd.getpwuid(os.getuid())

    printed = _printed(capsys, tmp_path, _POSITIONAL.format(type="path"), f"~{user.pw_name}/x")

    assert printed == f'"{Path(user.pw_dir) / "x"}"\n'


@pytest.mark.parametrize(
    ("type_", "default", "shown"),
    [("path", ' = "none"', '"{}"'), ("Option[path]", " = None", 'Option::Some(value = "{}")')],
)
@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("~/x", "home/x"),
        ("data.txt", "home/.agm/data.txt"),
        ("missing.txt", "missing.txt"),
        ("", None),
        ("  ", None),
    ],
)
def test_a_configured_path_belongs_to_its_config_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    written: str,
    read: str | None,
    type_: str,
    default: str,
    shown: str,
) -> None:
    home = _home(tmp_path, monkeypatch, f'[prog.main]\np = "{written}"\n')
    (home / ".agm" / "data.txt").write_text("")

    printed = _printed(capsys, tmp_path, _PARAMETER.format(type=type_, default=default))

    assert printed == shown.format(written if read is None else tmp_path / read) + "\n"


@pytest.mark.parametrize("type_", ["path", "Option[path]"])
def test_configured_path_rejects_nul(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], type_: str
) -> None:
    _home(tmp_path, monkeypatch, '[prog.main]\np = "bad\\u0000path"\n')
    with pytest.raises(SystemExit) as exc:
        _printed(capsys, tmp_path, _PARAMETER.format(type=type_, default=""))
    assert exc.value.code != 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("type_", ["path", "Option[path]"])
def test_configured_path_rejects_non_unicode_canonical_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], type_: str
) -> None:
    home = _home(tmp_path, monkeypatch, '[prog.main]\np = "here"\n')
    target = home / ".agm" / os.fsdecode(b"invalid-\xff")
    target.write_text("config")
    (home / ".agm" / "here").symlink_to(target.name)
    (tmp_path / "here").write_text("cwd")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _printed(capsys, tmp_path, _PARAMETER.format(type=type_, default=""))

    assert exc.value.code != 0


_SETTING = "import std/config\nprogram def main() -> unit = print(config::trace-file)\n"


@pytest.mark.parametrize("source", ["command line", "config"])
def test_a_trace_file_expands_the_home_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    supplied = source == "command line"
    home = _home(tmp_path, monkeypatch, "" if supplied else '[exec]\ntrace-file = "~/t.jsonl"\n')

    exec_program.run(
        exec_file_args(_write(tmp_path, _SETTING), trace_file="~/t.jsonl" if supplied else None)
    )

    assert capsys.readouterr().out == f'Option::Some(value = "{home / "t.jsonl"}")\n'
    assert (home / "t.jsonl").read_text() != ""


def test_a_blank_configured_trace_file_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _home(tmp_path, monkeypatch, '[exec]\ntrace-file = ""\n')

    assert _printed(capsys, tmp_path, _SETTING) == "Option::None\n"


def test_a_program_reads_a_path_from_the_origin_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(tmp_path, monkeypatch)
    app = tmp_path / "app"
    (app / "logs").mkdir(parents=True)
    source = f"""\
import std/value::ParseOrigin

def read(text: text, origin: ParseOrigin) -> unit =
  print(parse::[path](text, origin))

program def main() -> unit =
  print(parse::[path]("~/x"))
  read("~/x", ParseOrigin::Argument)
  read("~/x", ParseOrigin::Environment)
  read("logs", ParseOrigin::Config("{app}"))
  read("other", ParseOrigin::Config("{app}"))
  read("", ParseOrigin::Config("{app}"))
  let typed: path = parse("~/y")
  print(typed.show())
  print("%{{typed}}")
"""

    assert _printed(capsys, tmp_path, source) == "".join(
        f"{line}\n"
        for line in ("~/x", home / "x", home / "x", app / "logs", tmp_path / "other", "")
        + ("~/y", "~/y")
    )


@pytest.mark.parametrize(
    ("target", "source"),
    [("path", r'"bad\u0000path"'), ("array[path]", r"'[\"bad\u0000path\"]'")],
)
def test_parse_reports_a_configured_path_failure_as_a_parse_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    source: str,
) -> None:
    _home(tmp_path, monkeypatch)
    code = f"""\
import std/value::ParseOrigin

program def main() -> unit =
  try
    let _ = parse::[{target}]({source}, ParseOrigin::Config("."))
  catch ValueParseError =>
    print("caught")
"""

    assert _printed(capsys, tmp_path, code) == "caught\n"


def test_a_path_reads_what_it_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _home(tmp_path, monkeypatch)
    source = """\
def round-trips(value: path) -> bool = parse::[path](show(value)) == value

program def main() -> unit =
  for value in ["", " ", "a b", "~/x", "/a/../b", "\\"quoted\\"", "null", "[1]"] do
    print(round-trips(value))
  done
"""

    assert _printed(capsys, tmp_path, source) == "true\n" * 8


def test_without_the_standard_library_a_configured_path_is_plain_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(tmp_path, monkeypatch, '[prog.main]\np = "~/x"\n')
    program = _write(tmp_path, "program def main(p: path) -> unit =\n  let _ = p\n  ()\n")
    (home / ".agm" / "t.jsonl").write_text("")

    exec_program.run(
        ExecArgs(file=str(program), argument_tokens=["--trace-file=~/t.jsonl"], no_stdlib=True)
    )

    assert capsys.readouterr().out == ""
    records = [json.loads(line) for line in (home / "t.jsonl").read_text().splitlines()]
    (start,) = (record for record in records if record["kind"] == "run_start")
    assert start["arguments"]["p"] == "~/x"


@pytest.mark.parametrize(
    ("type_", "shown"), [("Dir", '"{}"'), ("Option[Dir]", 'Option::Some(value = "{}")')]
)
def test_an_alias_of_path_is_read_as_a_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    type_: str,
    shown: str,
) -> None:
    home = _home(tmp_path, monkeypatch)
    source = "type Dir = path\n\n" + _PARAMETER.format(type=type_, default="")

    printed = _printed(capsys, tmp_path, source, "--p", "~/x")

    assert printed == shown.format(home / "x") + "\n"
