"""``agm exec`` reading parameters with a program's own ``Parse``."""

from __future__ import annotations

import io
import signal
from collections.abc import Callable
from contextlib import redirect_stderr
from pathlib import Path

import pytest

import agnette.agl.host_interpreter as host_interpreter
import agnette.agm.commands.exec as exec_command
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.program_host import ArgumentPreflightFailure
from tests._agl_helpers import (
    agl_roots,
    host_values,
    preflight_arguments,
    prepare_inline_code,
    write_file_program,
)
from tests._exec_helpers import ORIGIN_TAG, exec_args_no_trace, write_home_config
from tests.agl.isolated_runner import run_callable
from tests.conftest import FakeAgentTransport

Run = Callable[..., str]


def _execute(workdir: Path, *, tokens: list[str]) -> str:
    """Run ``prog.agl``; return what it writes to standard error."""
    errors = io.StringIO()
    with redirect_stderr(errors):
        exec_command.run(exec_args_no_trace(workdir / "prog.agl", argument_tokens=tokens))
    return errors.getvalue()


@pytest.fixture()
def run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    """Execute a program file of the given source and return what it prints."""

    def execute(source: str, *tokens: str, program: str | None = None) -> str:
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, source)
        args = exec_args_no_trace(agl_file, argument_tokens=list(tokens), program=program)
        exec_command.run(args)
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


class TestAliasesWithTheirOwnParse:
    _ISSUE = """\
type issue = text
type ticket = issue

instance Parse[issue]
  def parse(source, origin) =
    if source == "none" => raise Abort(message = "no issue") else =>
      "issue-" ++ source.without-prefix("#")

program def main(first: issue, second: ticket, third: Option[issue] = None,
                 @arg-named plain: text = "#0") =
  print(first)
  print(second)
  print(case third of
    | Some(value) => value
    | None => "no third")
  print(plain)
"""

    def test_parameters_of_the_alias_and_of_its_aliases_are_read_by_it(self, run: Run) -> None:
        out = run(self._ISSUE, "#12", "#13", "--third", "#14", "--plain", "#15")

        assert out == "issue-12\nissue-13\nissue-14\n#15\n"

    def test_a_text_its_parse_raises_on_stays_as_written(self, run: Run) -> None:
        assert run(self._ISSUE, "none", "#1") == "none\nissue-1\nno third\n#0\n"

    def test_an_alias_of_an_option_reads_the_whole_text(self, run: Run) -> None:
        source = (
            "type limit = Option[int]\n"
            "instance Parse[limit]\n"
            "  def parse(source, origin) =\n"
            '    if source == "off" => None else => Some(parse::[int](source) * 2)\n'
            "program def main(@arg-named cap: limit = Some(1)) = print(cap)\n"
        )

        assert run(source, "--cap", "off") == run(source, "--no-cap")
        assert "8" in run(source, "--cap", "4")

    def test_a_bool_aliass_flag_stays_a_flag(
        self, run: Run, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = (
            "type quiet = bool\n"
            "instance Parse[quiet]\n"
            '  def parse(source, origin) = source == "shh"\n'
            'program def main(@opt-env("QUIET") hush: quiet = false) = print(hush)\n'
        )

        assert run(source, "--hush") == "true\n"
        monkeypatch.setenv("QUIET", "true")
        assert run(source) == "true\n"


def test_a_parse_reads_a_duration_setting_as_its_seconds(run: Run) -> None:
    source = (
        "import std/config\n"
        "record Tag\n  text: text\n"
        "instance Parse[Tag]\n"
        '  def parse(source, origin) = Tag("%{config::timeout}")\n'
        "program def main(tag: Tag) = print(tag.text)\n"
    )

    assert "120" in run(source, "x", "--timeout", "2m")


class TestConfigFiles:
    def test_numeric_path_does_not_import_companion(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_home_config(tmp_path, monkeypatch, "[prog.main]\nfile = 42\n")
        (tmp_path / "prog.py").write_text('raise ImportError("unexpected companion")\n')
        source = (
            "extern def unused(value: text) -> text\nprogram def main(file: path) = print(file)\n"
        )
        with pytest.raises(SystemExit):
            run(source)
        errors = capsys.readouterr().err
        assert "file" in errors
        assert "unexpected companion" not in errors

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
        "instance[T]{Marked[T]} Parse[Box[T]]\n"
        '  def parse(source, origin) = raise Abort(message = "no")\n'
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

    def test_a_bindings_parse_alone_keeps_an_option(self, run: Run, tmp_path: Path) -> None:
        (tmp_path / "lib.agl").write_text(
            '@param let unit-name: text = "declared"\n'
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            '  def parse(source, origin) = Tag("%{source} %{unit-name}")\n'
        )
        source = (
            "import lib::*\n"
            '@param let bound: Tag = Tag("unset")\n'
            "program def main() = print(bound.text)\n"
        )

        assert run(source, "--bound", "b", "--unit-name", "u") == "b declared\n"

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

    def test_only_a_command_line_failure_prints_the_usage(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit):
            run(self._PICKY, "--point=nowhere")
        from_command_line = capsys.readouterr().err
        write_home_config(tmp_path, monkeypatch, '[prog.main]\npoint = "nowhere"\n')
        with pytest.raises(SystemExit):
            run(self._PICKY)
        from_config = capsys.readouterr().err

        assert "Usage" in from_command_line
        assert "Usage" not in from_config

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


class TestFailedBeforehand:
    _NOISY = """\
record Tag
  text: text

instance Parse[Tag]
  def parse(source, origin) =
    print("reading")
    Tag(source)

program def main(tag: Tag, other: int = 0, @arg-named need: text) = ()
"""

    def test_no_parse_runs_once_the_invocation_is_refused(
        self, run: Run, capsys: pytest.CaptureFixture[str], subtests: pytest.Subtests
    ) -> None:
        for tokens, named in (
            (["x"], "need"),
            (["x", "--need=n", "--nope"], "--nope"),
            (["x", "1", "2", "--need=n"], "positional"),
            (["x", "--need=n", "--timeout=never"], "timeout"),
            (["x", "1", "--need=n", "--other=2"], "other"),
        ):
            with subtests.test(tokens=tokens, named=named):
                with pytest.raises(SystemExit):
                    run(self._NOISY, *tokens)

                captured = capsys.readouterr()
                assert "reading" not in captured.out
                assert named in captured.err

    def test_no_parse_runs_once_a_config_attribute_is_refused(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = "import std/config\n\n" + self._NOISY.replace(
            "program def", "@config(config::timeout = Some(0))\nprogram def"
        )

        with pytest.raises(SystemExit):
            run(source, "x", "--need=n")

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "timeout" in captured.err

    def test_no_parse_runs_once_a_host_names_a_positional_only_argument(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        prepared = prepare_inline_code(
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            '    print("reading")\n'
            "    Tag(source)\n"
            "program def main(@arg-pos first: int = 0, @arg-named tag: Tag) = ()\n",
            roots=agl_roots(),
        )
        discovery = driver.discover_programs(prepared)
        [program] = discovery.programs

        outcome = preflight_arguments(
            driver,
            prepared,
            program,
            param_values=host_values(
                {program.param_key("first"): 1, program.param_key("tag"): "x"}
            ),
        )

        assert isinstance(outcome, ArgumentPreflightFailure)
        assert capsys.readouterr().out == ""

    def test_values_read_without_a_parse_are_still_reported(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            run(self._NOISY, "x", "many")

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "many" in captured.err
        assert "need" in captured.err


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

        assert out == "a declared true 1\nb declared true 1\nsupplied\n0\n"

    def test_nested_readers_have_independent_module_state(self, run: Run) -> None:
        source = (
            "var calls = 0\n"
            "record Tag\n  number: int\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            "    calls := calls + 1\n"
            "    Tag(calls)\n"
            "program def main(one: Tag, two: Tag, nested: array[Tag]) =\n"
            "  print(one.number)\n"
            "  print(two.number)\n"
            "  print(nested.map(.number))\n"
        )

        assert run(source, "a", "b", '["a", "b"]') == "1\n1\n[1, 1]\n"

    @pytest.mark.parametrize("config", [False, True], ids=["argument", "config"])
    def test_fallback_nested_readers_are_isolated(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: bool
    ) -> None:
        source = (
            "var calls = 0\n"
            "record Tag\n  number: int\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            "    calls := calls + 1\n"
            "    Tag(calls)\n"
            "record Box\n  tags: array[Tag]\n"
            "instance Parse[Box]\n"
            '  def parse(source, origin) = raise Abort(message = "fallback")\n'
            "program def main(boxes: array[Box]) =\n"
            "  print(boxes.map(.tags).map(fn(xs) => xs.map(.number)))\n"
        )
        if config:
            write_home_config(
                tmp_path, monkeypatch, '[prog.main]\nboxes = ["{\\"tags\\": [\\"a\\", \\"b\\"]}"]\n'
            )
            tokens: list[str] = []
        else:
            tokens = ['["{\\"tags\\": [\\"a\\", \\"b\\"]}"]']
        assert run(source, *tokens) == "[[1, 1]]\n"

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

    def test_a_forked_child_it_never_waits_for_is_only_warned_about(self, tmp_path: Path) -> None:
        source = (
            "import std/ps\n"
            "record Tag\n  text: text\n"
            'def bad() -> int = raise Abort(message = "boom")\n'
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            "    let _ = ps::fork(bad)\n"
            "    Tag(source)\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )
        write_file_program(tmp_path / "prog.agl", source)

        # Forking needs a process without other threads.
        run = run_callable(_execute, tmp_path, {"tokens": ["x"]})

        assert run.stdout == "x\n"
        assert "warning" in run.value

    def test_debug_keeps_the_temporary_paths_it_makes(self, run: Run) -> None:
        source = (
            "import std/fs\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            '  def parse(source, origin) = Tag("%{fs::temp-dir()}")\n'
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        kept = Path(run(source, "x", "--debug").strip())
        removed = Path(run(source, "x").strip())

        assert kept.is_dir()
        assert not removed.exists()
        kept.rmdir()

    def test_a_companion_is_imported_once_for_the_reading_and_the_run(
        self, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / "prog.py").write_text(
            "from pathlib import Path\n\n"
            'with (Path(__file__).parent / "imports").open("a") as log:\n'
            '    log.write("imported\\n")\n\n\n'
            "def shout(value):\n    return value.upper()\n"
        )
        source = (
            "extern def shout(value: text) -> text\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n  def parse(source, origin) = Tag(shout(source))\n"
            "program def main(tag: Tag) = print(shout(tag.text))\n"
        )

        assert run(source, "x") == "X\n"
        assert (tmp_path / "imports").read_text() == "imported\n"

    def test_a_termination_signal_unwinds_through_its_cleanup(
        self, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / "prog.py").write_text(
            "import signal\nfrom pathlib import Path\n\nfrom agl import runtime\n\n\n"
            "def terminate(value):\n"
            '    marker = Path(__file__).parent / "closed"\n'
            '    runtime.state("marker", lambda: marker, close=Path.touch)\n'
            "    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:\n"
            "        signal.raise_signal(signal.SIGTERM)\n"
            "    return value\n"
        )
        source = (
            "extern def terminate(value: text) -> text\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n  def parse(source, origin) = Tag(terminate(source))\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            run(source, "x")

        assert exc_info.value.code == 128 + signal.SIGTERM
        assert (tmp_path / "closed").exists()

    def test_it_calls_a_companion_function(self, run: Run, tmp_path: Path) -> None:
        (tmp_path / "prog.py").write_text("def shout(text):\n    return text.upper()\n")
        source = (
            "extern def shout(value: text) -> text\n"
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n  def parse(source, origin) = Tag(shout(source))\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        assert run(source, "loud") == "LOUD\n"

    def test_an_undecodable_environment_is_refused_before_it_runs(
        self, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("LEGACY", "a\udc80b")
        source = (
            "record Tag\n  text: text\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            '    print("reading")\n'
            "    Tag(source)\n"
            "program def main(tag: Tag) = print(tag.text)\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            run(source, "x")

        assert exc_info.value.code == 1
        assert capsys.readouterr().out == ""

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


class TestNestedNotations:
    """Components with their own ``Parse`` inside a parameter's value."""

    _SOURCE = """\
import std/value::ParseOrigin

record Secs
  total: int
  from: text

instance Show[Secs]
  def show(self) = "%{self.total}s %{self.from}"

instance Parse[Secs]
  def parse(source, origin) =
    let from = case origin of
      | ParseOrigin::Argument => "argument"
      | ParseOrigin::Config(_) => "config"
      | _ => "other"
    if source.ends-with("s") => Secs(parse::[int](source.replace("s", "")), from)
    else => raise Abort(message = "no unit")

record Job
  waits: array[Secs]

"""

    def test_text_of_any_structure_is_read_with_the_components_parse(self, run: Run) -> None:
        source = self._SOURCE + (
            "program def main(@arg-named job: Job, @arg-named list: array[Secs],\n"
            "                 @arg-named one: Option[array[Secs]] = None,\n"
            "                 @arg-named table: dict[Secs, Secs] = {}) =\n"
            "  print(job)\n"
            "  print(list)\n"
            "  print(one)\n"
            "  print(table)\n"
        )

        out = run(
            source,
            "--job",
            '{"waits": ["1s"]}',
            "--list",
            '["2s"]',
            "--one",
            '["3s"]',
            "--table",
            '{"4s": "5s"}',
        )

        assert out.splitlines() == [
            'Job(waits = ["1s argument"])',
            '["2s argument"]',
            'Option::Some(value = ["3s argument"])',
            '{"4s argument": "5s argument"}',
        ]

    def test_strings_of_native_config_data_are_read_with_their_components_parse(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
    ) -> None:
        source = self._SOURCE + (
            "type Waits = Option[array[Secs]]\n"
            "instance Parse[Waits]\n"
            "  def parse(source, origin) = None\n"
            "type Count = int\n"
            "instance Parse[Count]\n"
            "  def parse(source, origin) =\n"
            '    if source != "dozen" => raise Abort(message = "no count")\n'
            "    12\n"
        )
        for name, type_ in {
            "job": "Job",
            "list": "array[Secs]",
            "one": "Option[array[Secs]]",
            "table": "dict[Secs, Secs]",
            "whole": "Option[Job]",
            "deep": "array[array[Secs]]",
            "same": "Waits",
            "counts": "array[Count]",
        }.items():
            source += f"program def {name}({name}: {type_}) = print({name})\n"
        config_file = write_home_config(tmp_path, monkeypatch, "") / ".agm" / "config.toml"
        for config, printed in (
            ('job = { waits = ["1s"] }', 'Job(waits = ["1s config"])'),
            ('job = { waits = "[\\"1s\\"]" }', 'Job(waits = ["1s config"])'),
            ('list = ["2s", { total = 3, from = "f" }]', '["2s config", "3s f"]'),
            ('one = ["3s"]', 'Option::Some(value = ["3s config"])'),
            ('table = { "4s" = "5s" }', '{"4s config": "5s config"}'),
            ('table = [{ key = "4s", value = "5s" }]', '{"4s config": "5s config"}'),
            ('whole = { waits = ["6s"] }', 'Option::Some(value = Job(waits = ["6s config"]))'),
            ('deep = [["7s"], []]', '[["7s config"], []]'),
            ('same = ["8s"]', 'Option::Some(value = ["8s config"])'),
            # What the component's own reading refuses is read as its type is.
            ('counts = ["7", "dozen", 1]', "[7, 12, 1]"),
        ):
            with subtests.test(config=config):
                name = config.partition(" ")[0]
                config_file.write_text(f"[prog.{name}]\n{config}\n")
                assert run(source, program=name) == printed + "\n"

    def test_text_refused_as_a_whole_option_reads_components_with_their_parse(
        self, run: Run
    ) -> None:
        source = self._SOURCE + (
            "type Waits = Option[array[Secs]]\n"
            "instance Parse[Waits]\n"
            '  def parse(source, origin) = raise Abort(message = "not whole")\n'
            "program def main(@arg-named same: Waits) = print(same)\n"
        )

        out = run(source, "--same", '["9s"]')

        assert out == 'Option::Some(value = ["9s argument"])\n'

    def test_whole_option_refusal_reads_payload_token_first(
        self, run: Run, subtests: pytest.Subtests
    ) -> None:
        source = (
            "type Tag = text\n"
            "type Tags = Option[Tag]\n"
            "instance Parse[Tag]\n"
            "  def parse(source, origin) =\n"
            '    if source == "refused" => raise Abort(message = "not payload")\n'
            '    else => "tag-" ++ source\n'
            "instance Parse[Tags]\n"
            '  def parse(source, origin) = raise Abort(message = "not whole")\n'
            "program def main(@arg-named value: Tags) = print(value)\n"
        )
        for token, expected in (
            ("hello", "tag-hello"),
            ('"hello"', 'tag-\\"hello\\"'),
            ("refused", "refused"),
        ):
            with subtests.test(token=token):
                assert run(source, "--value", token) == f'Option::Some(value = "{expected}")\n'

    def test_refused_payload_does_not_read_nested_slots_twice(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = (
            "record Tag\n  number: int\n"
            "record Item\n  tags: array[Tag]\n"
            "type Items = Option[Item]\n"
            "instance Parse[Tag]\n"
            '  def parse(source, origin) =\n    print("reading")\n'
            '    raise Abort(message = "bad")\n'
            "instance Parse[Item]\n"
            '  def parse(source, origin) = raise Abort(message = "not item")\n'
            "instance Parse[Items]\n"
            '  def parse(source, origin) = raise Abort(message = "not option")\n'
            "program def main(@arg-named item: Items) = print(item)\n"
        )

        with pytest.raises(SystemExit):
            run(source, "--item", '{"tags": ["x"]}')
        assert capsys.readouterr().out == "reading\n"

    def test_whole_option_refusal_reads_payload_without_json_form(self, run: Run) -> None:
        source = (
            "record Step\n  apply: (int) -> int\n"
            "type Steps = Option[Step]\n"
            "instance Parse[Step]\n  def parse(source, origin) = Step(fn(x) => x + 1)\n"
            "instance Parse[Steps]\n"
            '  def parse(source, origin) = raise Abort(message = "not whole")\n'
            "program def main(@arg-named step: Steps) =\n"
            "  case step of\n"
            "    | Some(value) => print(value.apply(2))\n"
            "    | None => print(0)\n"
        )

        assert run(source, "--step", "anything") == "3\n"

    def test_schema_less_option_uses_whole_reading_before_payload(self, run: Run) -> None:
        source = (
            "record Step\n  apply: (int) -> int\n"
            "type Steps = Option[Step]\n"
            "instance Parse[Step]\n  def parse(source, origin) = Step(fn(x) => x + 1)\n"
            "instance Parse[Steps]\n  def parse(source, origin) = Some(Step(fn(x) => x + 10))\n"
            "program def main(@arg-named step: Steps) =\n"
            "  case step of\n"
            "    | Some(value) => print(value.apply(2))\n"
            "    | None => print(0)\n"
        )

        assert run(source, "--step", "anything") == "12\n"
        assert run(source, "--no-step") == "0\n"

    def test_schema_less_option_reports_payload_refusal(self, run: Run) -> None:
        source = (
            "record Step\n  apply: (int) -> int\n"
            "type Steps = Option[Step]\n"
            'instance Parse[Step]\n  def parse(source, origin) = raise Abort(message = "payload")\n'
            'instance Parse[Steps]\n  def parse(source, origin) = raise Abort(message = "whole")\n'
            "program def main(@arg-named step: Steps) = ()\n"
        )

        with pytest.raises(SystemExit):
            run(source, "--step", "anything")

    def test_schema_less_option_without_payload_parser_reports_refusal(self, run: Run) -> None:
        source = (
            "record Step\n  apply: (int) -> int\n"
            "type Steps = Option[Step]\n"
            'instance Parse[Steps]\n  def parse(source, origin) = raise Abort(message = "whole")\n'
            "program def main(@arg-named step: Steps) = ()\n"
        )

        with pytest.raises(SystemExit):
            run(source, "--step", "anything")

    def test_whole_option_and_payload_refusal_fall_back_to_payload_structure(
        self, run: Run
    ) -> None:
        source = (
            "record Item\n"
            "  value: int\n"
            "type Items = Option[Item]\n"
            "instance Parse[Item]\n"
            '  def parse(source, origin) = raise Abort(message = "not item")\n'
            "instance Parse[Items]\n"
            '  def parse(source, origin) = raise Abort(message = "not option")\n'
            "program def main(@arg-named item: Items) = print(item)\n"
        )

        assert run(source, "--item", "Item(value = 7)") == "Option::Some(value = Item(value = 7))\n"

    def test_a_string_of_native_data_its_component_refuses_is_reported(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\nwaits = ["x"]\n')
        source = self._SOURCE + "program def main(waits: array[Secs]) = print(waits)\n"

        with pytest.raises(SystemExit) as exc_info:
            run(source)

        assert exc_info.value.code == 1
        assert "no unit" in capsys.readouterr().err


def test_a_parameter_of_a_type_growing_through_an_alias_argument_is_read(run: Run) -> None:
    source = (
        "type Id[T] = T\n"
        "record Grow[T]\n  inner: array[Grow[Id[T]]]\n  s: int\n"
        "program def main(p: Grow[int]) = print(p.inner[0].s)\n"
    )

    assert run(source, '{"inner": [{"inner": [], "s": 2}], "s": 1}') == "2\n"


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "record Unrelated\n  n: int\ninstance Parse[Unrelated]\n"
        "  def parse(source, origin) = Unrelated(1)\n",
    ],
    ids=["alone", "beside_a_parse"],
)
def test_a_string_of_a_component_with_only_its_own_show_is_read(run: Run, extra: str) -> None:
    source = (
        "type cents = int\n"
        'instance Show[cents]\n  def show(self) = "%{self as int}c"\n'
        + extra
        + "program def main(@arg-named p: array[cents]) = print(p)\n"
    )

    assert run(source, "--p", '["5"]') == '["5c"]\n'


_SECS = (
    "record Secs\n  total: int\n"
    "instance Parse[Secs]\n"
    '  def parse(source, origin) = Secs(parse::[int](source.replace("s", "")))\n'
)


def test_nested_readers_read_environment_values(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WAITS", '["1s", "2s"]')
    source = _SECS + (
        'program def main(@opt-env("WAITS") waits: array[Secs]) =\n  print(waits.map(.total))\n'
    )

    assert run(source) == "[1, 2]\n"


def test_structured_configuration_of_a_type_only_its_parse_reads_is_refused(
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_home_config(tmp_path, monkeypatch, "[prog.main]\nstep = [1]\n")
    source = (
        "record Step\n  apply: (int) -> int\n"
        "instance Parse[Step]\n  def parse(source, origin) = Step(fn(x) => x)\n"
        "program def main(step: Step) = print(step.apply(1))\n"
    )

    with pytest.raises(SystemExit):
        run(source)

    assert "step" in capsys.readouterr().err


def test_a_refused_invocation_reads_no_structured_value_by_the_programs_parse(
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_home_config(tmp_path, monkeypatch, '[prog.main]\nwaits = ["x"]\n')
    source = _SECS + "program def main(waits: array[Secs], other: int) = print(waits)\n"

    with pytest.raises(SystemExit):
        run(source)

    error = capsys.readouterr().err
    assert "other" in error
    assert "could not parse" not in error


def test_nested_readers_of_a_parameter_receive_what_their_bodies_need(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
) -> None:
    source = (
        "record Secs\n  total: int\n"
        'instance Show[Secs]\n  def show(self) = "%{self.total}s"\n'
        "instance Parse[Secs]\n"
        '  def parse(source, origin) = Secs(parse::[int](source.replace("s", "")))\n'
        "record Probe[T]\n  value: T\n  note: text\n"
        "instance[T]{Parse[T]} Parse[Probe[T]]\n"
        "  def parse(source, origin) =\n"
        "    let value = parse::[T](source)\n"
        "    let ints = [1] as? array[T]\n"
        '    Probe(value, "%{show(value)} %{completions::[T]("t")} %{ints}")\n'
        "program def main(values: array[Probe[Secs]]) = print(values)\n"
    )
    config_file = write_home_config(tmp_path, monkeypatch, "") / ".agm" / "config.toml"
    for config, tokens in (
        ("", ['["5s"]']),
        ('[prog.main]\nvalues = ["5s"]\n', []),
    ):
        with subtests.test(config=config, tokens=tokens):
            config_file.write_text(config)

            out = run(source, *tokens)

            assert out == '[Probe(value = "5s", note = "5s [] Option::None")]\n'


def test_a_parameter_with_a_component_whose_instance_does_not_apply_is_refused(
    run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    source = (
        "trait Marked[T]\n  def mark(self) -> text\n"
        "record Box[T]\n  value: T\n"
        "instance[T]{Marked[T]} Parse[Box[T]]\n"
        '  def parse(source, origin) = raise Abort(message = "no")\n'
        "record Holder\n  box: Box[int]\n"
        'program def main(holder: array[Holder]) = print("started")\n'
    )

    with pytest.raises(SystemExit) as exc_info:
        run(source, "x")

    captured = capsys.readouterr()
    assert exc_info.value.code == 1
    assert captured.out == ""
    assert "Marked" in captured.err
    assert "$[].box" in captured.err


def test_nested_durations_are_read_from_config_and_command_line(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
) -> None:
    source = (
        "record Waits\n  waits: array[duration]\n\n"
        "program def many(@arg-named p: array[duration]) = print(p)\n"
        "program def waits(@arg-named p: Waits) = print(p)\n"
        "program def table(@arg-named p: dict[duration, int]) = print(p)\n"
    )
    config_file = write_home_config(tmp_path, monkeypatch, "") / ".agm" / "config.toml"
    for program, config, tokens, printed in (
        ("many", 'p = ["5m", "1h"]', [], "[300, 3600]"),
        ("many", "", ["--p", '["5m", "1h"]'], "[300, 3600]"),
        ("waits", 'p = { waits = ["5m"] }', [], "Waits(waits = [300])"),
        ("waits", "", ["--p", 'Waits(waits = ["5m"])'], "Waits(waits = [300])"),
        ("table", 'p = { "5m" = 1 }', [], "{300: 1}"),
        ("table", "", ["--p", '{"5m": 1}'], "{300: 1}"),
    ):
        with subtests.test(program=program, config=config, tokens=tokens):
            config_file.write_text(f"[prog.{program}]\n{config}\n")
            assert run(source, *tokens, program=program) == printed + "\n"


def test_nested_path_uses_invocation_directory_after_sibling_changes_directory(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_home_config(tmp_path, monkeypatch, '[prog.main]\np = { first = "x", file = "missing" }\n')
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "prog.py").write_text(
        f"import os\ndef move(value):\n    os.chdir({str(other)!r})\n    return value\n"
    )
    source = (
        "extern def move(value: text) -> text\n"
        "type Tag = text\n"
        "instance Parse[Tag]\n  def parse(source, origin) = move(source)\n"
        "record Files\n  first: Tag\n  file: path\n"
        "program def main(@arg-named p: Files) = print(p.file)\n"
    )
    assert run(source) == f"{tmp_path / 'missing'}\n"


def test_nested_paths_are_resolved_like_top_level_paths(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
) -> None:
    home = write_home_config(tmp_path, monkeypatch, "")
    (home / ".agm" / "data.txt").write_text("")
    source = "record Files\n  all: array[path]\n\n" + "".join(
        f"program def {name}(@arg-named p: {type_}) = print(render(p, pretty = false))\n"
        for name, type_ in {
            "many": "array[path]",
            "values": "dict[text, path]",
            "keys": "dict[path, int]",
            "files": "Files",
        }.items()
    )
    config_file = home / ".agm" / "config.toml"
    for program, config, tokens, printed in (
        (
            "many",
            'p = ["~/x", "data.txt", "missing"]',
            [],
            '["{home}/x", "{config}/data.txt", "{cwd}/missing"]',
        ),
        ("many", "", ["--p", '["~/x", "data.txt"]'], '["{home}/x", "data.txt"]'),
        ("values", 'p = { a = "data.txt" }', [], '{{"a": "{config}/data.txt"}}'),
        ("keys", 'p = { "data.txt" = 1 }', [], '{{"{config}/data.txt": 1}}'),
        ("files", 'p = { all = ["data.txt"] }', [], 'Files(all = ["{config}/data.txt"])'),
    ):
        with subtests.test(program=program, config=config, tokens=tokens):
            config_file.write_text(f"[prog.{program}]\n{config}\n")
            out = run(source, *tokens, program=program)
            assert out == printed.format(home=home, config=home / ".agm", cwd=tmp_path) + "\n"


def test_a_nested_json_alias_reads_strings_in_its_own_notation(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
) -> None:
    source = (
        "type Tags = json\n\n"
        "instance Parse[Tags]\n"
        "  def parse(source, origin) =\n"
        '    if source == "refused" or source == "7" => raise Abort(message = "not this")\n'
        '    else => ["own", source]\n\n'
        "type Whole = Option[Tags]\n"
        "instance Parse[Whole]\n"
        '  def parse(source, origin) = raise Abort(message = "not whole")\n'
    ) + "".join(
        f"program def {name}(@arg-named p: {type_}) = print(render(p, pretty = false))\n"
        for name, type_ in {
            "many": "array[Tags]",
            "table": "dict[text, Tags]",
            "whole": "Whole",
        }.items()
    )
    config_file = write_home_config(tmp_path, monkeypatch, "") / ".agm" / "config.toml"
    for program, config, tokens, printed in (
        ("many", 'p = ["a b"]', [], '[["own", "a b"]]'),
        ("table", 'p = { k = "a b" }', [], '{"k": ["own", "a b"]}'),
        ("many", "", ["--p", '["a b"]'], '[["own", "a b"]]'),
        ("many", 'p = [["kept"]]', [], '[["kept"]]'),
        ("many", 'p = ["refused"]', [], '["refused"]'),
        ("many", 'p = ["7"]', [], '["7"]'),
        ("whole", 'p = "7"', [], 'Option::Some(value = "7")'),
    ):
        with subtests.test(program=program, config=config, tokens=tokens):
            config_file.write_text(f"[prog.{program}]\n{config}\n")
            assert run(source, *tokens, program=program) == printed + "\n"


def test_nested_durations_are_read_by_parse_and_a_parse_bound(run: Run) -> None:
    source = (
        "record Job\n  waits: array[duration]\n  by: dict[duration, int]\n\n"
        "def load-any[T]{Parse[T]}(source: text) -> T = parse(source)\n\n"
        "program def main() =\n"
        '  let waits = "[\\"5m\\", \\"1h\\"]"\n'
        "  print(parse::[array[duration]](waits))\n"
        "  print(load-any::[array[duration]](waits))\n"
        '  print(load-any::[Job]("{\\"waits\\": [\\"5m\\"], \\"by\\": {\\"1h\\": 1}}"))\n'
    )

    assert run(source) == "[300, 3600]\n[300, 3600]\nJob(waits = [300], by = {3600: 1})\n"


# The derived reading of ``Flag`` takes no "yes", so only its own ``Parse`` reads it.
_FLAG = """\
type Flag = bool

instance Parse[Flag]
  def parse(source: text, origin) = source == "yes"

record Box
  flag: Flag

"""


@pytest.mark.parametrize(
    ("signature", "config", "tokens"),
    [
        ("@arg-named p: Flag", 'p = "yes"', []),
        ("@arg-named p: Box", 'p = { flag = "yes" }', []),
        ("@arg-pos p: Flag", "", ["yes"]),
    ],
    ids=["config string", "nested config string", "positional-only token"],
)
def test_a_bool_alias_s_own_parse_reads_where_no_flag_is_given(
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signature: str,
    config: str,
    tokens: list[str],
) -> None:
    write_home_config(tmp_path, monkeypatch, f"[prog.main]\n{config}\n")
    source = _FLAG + f"program def main({signature}) = print(p)\n"

    assert "true" in run(source, *tokens)
