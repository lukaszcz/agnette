"""``agm exec`` reading parameters with a program's own ``Parse``."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import agnette.agl.host_interpreter as host_interpreter
import agnette.agm.commands.exec as exec_command
from tests._agl_helpers import write_file_program
from tests._exec_helpers import ORIGIN_TAG, exec_args_no_trace, write_home_config
from tests.conftest import FakeAgentTransport

Run = Callable[..., str]


@pytest.fixture()
def run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    """Execute a program file of the given source and return what it prints."""

    def execute(source: str, *tokens: str) -> str:
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, source)
        exec_command.run(exec_args_no_trace(agl_file, argument_tokens=list(tokens)))
        return capsys.readouterr().out

    return execute


class TestCommandLineAndEnvironment:
    def test_options_positionals_and_short_options_are_read_as_arguments(self, run: Run) -> None:
        source = ORIGIN_TAG + (
            'program def main(first: Tag, @arg-named @opt-short("s") second: Tag,\n'
            "                 third: Option[Tag] = None, fourth: Optional[Tag] = Default) =\n"
            "  print(first.text)\n"
            "  print(second.text)\n"
            "  print(show-tag(third))\n"
            "  print(case fourth of\n"
            "    | Some(value) => value.text\n"
            '    | _ => "other")\n'
        )

        out = run(source, "a", "-s", "b", "--third", "c", "--fourth", "d")

        assert out == "argument a\nargument b\nargument c\nargument d\n"

    def test_an_omitted_or_negated_option_is_not_read(self, run: Run) -> None:
        source = ORIGIN_TAG + (
            'program def main(one: Option[Tag] = None, two: Tag = Tag("default"),\n'
            '                 three: Option[Tag] = Some(Tag("set"))) =\n'
            "  print(show-tag(one))\n"
            "  print(two.text)\n"
            "  print(show-tag(three))\n"
        )

        assert run(source, "--no-three") == "no tag\ndefault\nno tag\n"

    def test_an_environment_value_is_read_as_one(
        self, run: Run, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TAG", "e")
        monkeypatch.setenv("MORE", "m")
        source = ORIGIN_TAG + (
            '@param @opt-env("MORE") let more: Option[Tag] = None\n'
            'program def main(@opt-env("TAG") tag: Tag) =\n'
            "  print(tag.text)\n"
            "  print(show-tag(more))\n"
        )

        assert run(source) == "environment e\nenvironment m\n"


class TestConfigFiles:
    def test_a_config_value_is_read_with_the_directory_of_its_file(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = write_home_config(tmp_path, monkeypatch, '[prog.main]\nfar = "f"\nnear = "far"\n')
        (tmp_path / ".agm").mkdir()
        (tmp_path / ".agm" / "config.toml").write_text('[prog.main]\nnear = "n"\n')
        source = ORIGIN_TAG + (
            "program def main(far: Tag, near: Option[Tag]) =\n"
            "  print(far.text)\n"
            "  print(show-tag(near))\n"
        )

        out = run(source)

        assert out == f"config f in {home / '.agm'}\nconfig n in {tmp_path / '.agm'}\n"


def test_a_type_whose_instance_context_fails_is_refused_before_anything_runs(
    run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    source = (
        "trait Marked[T]\n  def mark(self) -> text\n"
        "record Box[T]\n  value: T\n"
        'instance[T]{Marked[T]} Parse[Box[T]]\n  def parse(source, origin) = raise Abort("no")\n'
        'program def main(box: Box[int]) = print("started")\n'
    )

    with pytest.raises(SystemExit) as exc_info:
        run(source, "x")

    captured = capsys.readouterr()
    assert exc_info.value.code == 1
    assert captured.out == ""
    assert "Marked" in captured.err


class TestParametersOnlyAParseReads:
    def test_they_remain_options_of_the_program(self, run: Run, tmp_path: Path) -> None:
        (tmp_path / "lib.agl").write_text(
            '@param let unit-name: text = "declared"\n'
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            '  def parse(source, origin) = Tag("%{source} %{unit-name}")\n'
        )
        source = (
            "import lib::*\n"
            "@param let bound: Option[Tag] = None\n"
            "def helper(@param extra: Option[Tag] = None) -> text =\n"
            "  case extra of\n"
            "    | Some(value) => value.text\n"
            '    | None => "no extra"\n'
            "program def main() = print(helper())\n"
        )

        assert run(source, "--unit-name", "u", "--extra", "e") == "e declared\n"

    def test_a_parameter_of_a_binding_is_read_and_kept(self, run: Run) -> None:
        source = ORIGIN_TAG + (
            "@param let bound: Option[Tag] = None\nprogram def main() = print(show-tag(bound))\n"
        )

        assert run(source, "--bound", "b") == "argument b\n"


class TestFallbackAndFailure:
    _PICKY = """\
record Point
  x: int

exception Refused extends Exception

instance Parse[Point]
  def parse(source, origin) =
    if source == "origin" => Point(0) else => raise Refused(message = "not the origin")

program def main(@arg-named point: Point) = print(point.x)
"""

    def test_a_raising_parse_falls_back_to_the_derived_reading(self, run: Run) -> None:
        assert run(self._PICKY, "--point=origin") == "0\n"
        assert run(self._PICKY, "--point=Point(3)") == "3\n"

    def test_a_text_neither_reads_is_refused_with_both_reasons(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            run(self._PICKY, "--point=nowhere")

        error = capsys.readouterr().err
        assert exc_info.value.code == 1
        assert "--point" in error
        assert "not the origin" in error
        assert "nowhere" in error

    def test_a_refused_config_value_names_its_parameter(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\npoint = "nowhere"\n')

        with pytest.raises(SystemExit) as exc_info:
            run(self._PICKY)

        error = capsys.readouterr().err
        assert exc_info.value.code == 1
        assert "point" in error
        assert "not the origin" in error


class TestWhatAParseMayDo:
    def test_an_agent_call_is_refused_naming_the_parameter(
        self, run: Run, capsys: pytest.CaptureFixture[str], fake_agent_transport: FakeAgentTransport
    ) -> None:
        source = (
            "record Tag\n  text: text\n"
            'instance Parse[Tag]\n  def parse(source, origin) = Tag(ask("hi"))\n'
            "program def main(@arg-named wanted: Tag) = print(wanted.text)\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            run(source, "--wanted=x")

        captured = capsys.readouterr()
        assert exc_info.value.code == 1
        assert captured.out == ""
        assert "wanted" in captured.err
        assert fake_agent_transport.calls == []

    def test_it_runs_the_shell_and_prints(self, run: Run) -> None:
        source = (
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            '    print("reading")\n'
            '    let real: text = exec "printf real"\n'
            "    Tag(real)\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        assert run(source, "x") == "reading\nreal\n"

    def test_it_sees_declared_defaults_and_engine_settings(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_home_config(tmp_path, monkeypatch, "[exec]\nstrict-json = true\n")
        source = (
            "import std/config\n"
            '@param let unit-name: text = "declared"\n'
            "var calls: int = 0\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            "    calls := calls + 1\n"
            '    Tag("%{source} %{unit-name} %{config::strict-json} %{calls}")\n'
            "program def main(one: Tag, two: Tag) =\n"
            "  print(one.text)\n"
            "  print(two.text)\n"
            "  print(unit-name)\n"
            "  print(calls)\n"
        )

        out = run(source, "a", "b", "--unit-name", "supplied")

        assert out == "a declared true 1\nb declared true 2\nsupplied\n0\n"

    def test_an_environment_the_program_cannot_hold_stops_the_reading(
        self, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("UNHELD", "\udcff")
        source = (
            "record Tag\n  text: text\n"
            'instance Parse[Tag]\n  def parse(source, origin) = Tag("read")\n'
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            run(source, "x")

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "UNHELD" in captured.err

    def test_it_calls_a_companion_function(self, run: Run, tmp_path: Path) -> None:
        (tmp_path / "prog.py").write_text("def shout(text):\n    return text.upper()\n")
        source = (
            "extern def shout(value: text) -> text\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n  def parse(source, origin) = Tag(shout(source))\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        assert run(source, "loud") == "LOUD\n"

    def test_a_companion_that_fails_to_import_stops_the_reading(
        self, run: Run, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "prog.py").write_text('raise ImportError("unavailable")\n')
        source = (
            "extern def shout(value: text) -> text\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n  def parse(source, origin) = Tag(shout(source))\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            run(source, "loud")

        assert exc_info.value.code == 1
        assert "prog.py" in capsys.readouterr().err


def test_a_program_without_its_own_parse_needs_no_interpreter_for_its_parameters(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no program code is needed")

    monkeypatch.setattr(host_interpreter, "host_interpreter", refuse)
    source = "record Point\n  x: int\nprogram def main(point: Point) = print(point.x)\n"

    assert run(source, "Point(1)") == "1\n"
