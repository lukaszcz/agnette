"""``agm exec`` parameters only a ``parse`` reads, and ``json`` aliases with their own."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import agnette.agm.commands.exec as exec_command
from tests._agl_helpers import write_file_program
from tests._exec_helpers import exec_args_no_trace, write_home_config

Run = Callable[..., str]

#: ``Pattern``, a record without a data form that only the companion builds.
_PATTERN = """\
@opaque
record Pattern
  source: text

extern def compile(source: text) -> Pattern

instance Parse[Pattern]
  def parse(source, origin) = compile(source)

def shown(pattern: Option[Pattern]) -> text =
  case pattern of
    | Some(value) => value.source
    | None => "no pattern"

"""

_COMPANION = """\
from agl import Pattern


def compile(source):
    if source.startswith("("):
        raise ValueError("unbalanced")
    return Pattern(source=source)
"""


@pytest.fixture()
def run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    """Execute a program file of the given source and return what it prints."""
    (tmp_path / "prog.py").write_text(_COMPANION)

    def execute(source: str, *tokens: str) -> str:
        agl_file = tmp_path / "prog.agl"
        write_file_program(agl_file, source)
        exec_command.run(exec_args_no_trace(agl_file, argument_tokens=list(tokens)))
        return capsys.readouterr().out

    return execute


def _refusal(run: Run, capsys: pytest.CaptureFixture[str], source: str, *tokens: str) -> str:
    """Run *source*, which must fail before it prints, and return the error output."""
    with pytest.raises(SystemExit) as exc_info:
        run(source, *tokens)

    captured = capsys.readouterr()
    assert exc_info.value.code == 1
    assert captured.out == ""
    return captured.err


class TestTextOnlyParameters:
    def test_arguments_and_environment_values_are_parsed(
        self, run: Run, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATTERN", "e+")
        source = _PATTERN + (
            '@param @opt-env("PATTERN") let extra: Option[Pattern] = None\n'
            "program def main(first: Pattern, @arg-named second: Pattern,\n"
            "                 third: Option[Pattern] = None) =\n"
            "  print(first.source)\n"
            "  print(second.source)\n"
            "  print(shown(third))\n"
            "  print(shown(extra))\n"
        )

        assert run(source, "a+", "--second=b+", "--third", "c+") == "a+\nb+\nc+\ne+\n"

    def test_omitted_negated_and_default_options_are_not_parsed(self, run: Run) -> None:
        source = _PATTERN + (
            "program def main(one: Option[Pattern] = None,\n"
            '                 two: Option[Pattern] = Some(compile("set")),\n'
            "                 three: Optional[Pattern] = None) =\n"
            "  print(shown(one))\n"
            "  print(shown(two))\n"
            "  print(case three of\n"
            "    | Some(value) => value.source\n"
            '    | None => "none"\n'
            '    | Default => "default")\n'
        )

        out = run(source, "--no-two", "--three", "default")

        assert out == "no pattern\nno pattern\ndefault\n"
        assert run(source, "--no-three") == "no pattern\nset\nnone\n"

    def test_config_strings_are_parsed(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_home_config(
            tmp_path,
            monkeypatch,
            '[prog.main]\nfirst = "f+"\nsecond = "s+"\nthird = "default"\n',
        )
        source = _PATTERN + (
            "program def main(first: Pattern, second: Option[Pattern],\n"
            "                 third: Optional[Pattern]) =\n"
            "  print(first.source)\n"
            "  print(shown(second))\n"
            '  print(case third of | Default => "default" | _ => "other")\n'
        )

        assert run(source) == "f+\ns+\ndefault\n"

    @pytest.mark.parametrize("value", ["5", "true", '["a"]', '{ source = "a" }'])
    @pytest.mark.parametrize("type_name", ["Pattern", "Option[Pattern]"])
    def test_a_config_value_that_is_no_string_is_refused(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        type_name: str,
        value: str,
    ) -> None:
        write_home_config(tmp_path, monkeypatch, f"[prog.main]\nwanted = {value}\n")
        source = _PATTERN + f'program def main(wanted: {type_name}) = print("started")\n'

        error = _refusal(run, capsys, source)

        assert "wanted" in error
        assert "expected text" in error

    def test_a_failed_parse_gives_its_reason(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = _PATTERN + "program def main(@arg-named wanted: Pattern) = print(wanted.source)\n"

        error = _refusal(run, capsys, source, "--wanted=(")

        assert "--wanted" in error
        assert "unbalanced" in error

    def test_an_alias_of_an_optional_reads_the_whole_text_itself(self, run: Run) -> None:
        source = _PATTERN + (
            "type Wanted = Option[Pattern]\n"
            "instance Parse[Wanted]\n"
            "  def parse(source, origin) =\n"
            '    if source == "-" => None else => Some(compile(source))\n'
            "program def main(@arg-named wanted: Wanted) = print(shown(wanted))\n"
        )

        assert run(source, "--wanted=-") == "no pattern\n"
        assert run(source, "--wanted=w+") == "w+\n"
        assert run(source, "--no-wanted") == "no pattern\n"


@pytest.mark.parametrize(
    "type_name",
    ["array[Pattern]", "Option[array[Pattern]]", "Option[Option[Pattern]]", "Unread", "unit"],
)
def test_a_type_neither_decodable_nor_parsed_is_rejected(
    run: Run, capsys: pytest.CaptureFixture[str], type_name: str
) -> None:
    source = _PATTERN + (
        "record Unread\n  run: int -> int\n"
        f'program def main(wanted: {type_name}) = print("started")\n'
    )

    error = _refusal(run, capsys, source, "x")

    assert type_name in error
    assert "Parse" in error
    assert "Decodable" in error


#: ``Words``, a ``json`` alias reading a space-separated list; other text is left to JSON.
_WORDS = """\
type Words = json

exception Plain extends Exception

instance Parse[Words]
  def parse(source, origin) =
    if source.starts-with("w:") => source.replace("w:", "").split(" ") as json
    else => raise Plain(message = "no prefix")

program def main(@arg-named words: Words) = print(words as text)

"""


class TestJsonAlias:
    @pytest.mark.parametrize(
        ("configured", "printed"),
        [
            ('"w:a b"', '["a", "b"]'),
            ('"plain text"', '"plain text"'),
            ('"[1]"', '"[1]"'),
            ("[1]", "[1]"),
        ],
    )
    def test_a_config_string_is_parsed_as_written_or_kept(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        configured: str,
        printed: str,
    ) -> None:
        write_home_config(tmp_path, monkeypatch, f"[prog.main]\nwords = {configured}\n")
        source = _WORDS.replace("print(words as text)", "print(render(words, pretty = false))")

        assert run(source) == f"{printed}\n"

    def test_an_argument_is_parsed_or_read_as_json(self, run: Run) -> None:
        source = _WORDS.replace("print(words as text)", "print(render(words, pretty = false))")

        assert run(source, "--words=w:a b") == '["a", "b"]\n'
        assert run(source, "--words=[1, 2]") == "[1, 2]\n"

    def test_an_option_of_it_reads_its_value(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\nwords = "w:c d"\n')
        source = _WORDS.replace(
            "words: Words) = print(words as text)",
            "words: Option[Words]) = print(render(words, pretty = false))",
        )

        assert run(source) == 'Option::Some(value = ["c", "d"])\n'
        assert run(source, "--words=w:e") == 'Option::Some(value = ["e"])\n'

    def test_a_refused_effect_names_the_configured_string(
        self,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\nwords = "asked"\n')
        source = _WORDS.replace('raise Plain(message = "no prefix")', "ask(source) as json")

        error = _refusal(run, capsys, source)

        assert "words" in error
        assert '"asked"' in error

    def test_a_config_string_of_a_plain_json_parameter_is_the_value(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\none = "[1]"\ntwo = "x"\n')
        source = (
            "program def main(one: json, two: Option[json]) =\n"
            "  print(render(one, pretty = false))\n"
            "  print(render(two, pretty = false))\n"
        )

        assert run(source) == '"[1]"\nOption::Some(value = "x")\n'


#: ``Matcher``, a type without a data form, with its own ``parse``.
_MATCHER = """\
record Matcher
  test: int -> int
  source: text

instance Parse[Matcher]
  def parse(source, origin) = Matcher(test = fn(n) => n, source = source)

"""


class TestDeclarationOrder:
    """A parameter's type is judged with every instance of the program known."""

    @pytest.mark.parametrize(
        "source",
        [
            "program def main(@arg-named wanted: Matcher) -> unit = print(wanted.source)\n",
            "def shown(@param wanted: Option[Matcher] = None) -> text =\n"
            '  case wanted of | Some(value) => value.source | None => ""\n'
            "program def main() -> unit = print(shown())\n",
            "program def main(@arg-named wanted: Option[Matcher]) -> unit =\n"
            '  print(case wanted of | Some(value) => value.source | None => "")\n',
        ],
    )
    def test_an_instance_of_the_same_module_is_seen(self, run: Run, source: str) -> None:
        assert run(_MATCHER + source, "--wanted=w") == "w\n"

    def test_instances_of_an_import_cycle_are_seen(self, run: Run, tmp_path: Path) -> None:
        for name, other in (("a", "b"), ("b", "a")):
            (tmp_path / f"{name}.agl").write_text(
                f"import {other}\n"
                f"record Matcher-{name}\n  test: int -> int\n  source: text\n"
                f"instance Parse[Matcher-{name}]\n"
                f"  def parse(source, origin) = Matcher-{name}(test = fn(n) => n, "
                "source = source)\n"
                f"def shown-{name}(@param of-{name}: Option[{other}::Matcher-{other}] = None)"
                " -> text =\n"
                f'  case of-{name} of | Some(value) => value.source | None => ""\n'
            )
        source = (
            "import a\nimport b\n"
            "program def main() -> unit =\n  print(a::shown-a())\n  print(b::shown-b())\n"
        )

        assert run(source, "--of-a=x", "--of-b=y") == "x\ny\n"


def test_a_type_without_a_finite_schema_is_read_by_its_parse(run: Run) -> None:
    source = (
        "record Nest[T]\n  value: T\n  next: Option[Nest[array[T]]]\n"
        "type Numbers = Nest[int]\n"
        "instance Parse[Numbers]\n"
        "  def parse(source, origin) = Nest(value = parse::[int](source), next = None)\n"
        "program def main(one: Numbers, two: Option[Numbers]) -> unit =\n"
        "  print(one.value)\n"
        "  print(case two of | Some(value) => value.value | None => 0)\n"
    )

    assert run(source, "1", "--two=2") == "1\n2\n"


#: Aliases of ``Option`` types whose ``parse`` reads only ``-``.
_MAYBE = """\
exception Plain extends Exception

type MaybeInt = Option[int]
type MaybeJson = Option[json]

instance Parse[MaybeInt]
  def parse(source, origin) =
    if source == "-" => Some(0) else => raise Plain(message = "not a dash")

instance Parse[MaybeJson]
  def parse(source, origin) =
    if source == "-" => Some(0 as json) else => raise Plain(message = "not a dash")

program def main(@arg-named mi: MaybeInt = None, @arg-named mj: MaybeJson = None) -> unit =
  print(render(mi, pretty = false))
  print(render(mj, pretty = false))

"""


class TestAliasOfAnOption:
    def test_text_of_the_value_type_stays_valid(
        self, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_home_config(tmp_path, monkeypatch, '[prog.main]\nmj = "plain"\n')

        assert run(_MAYBE, "--mi=5") == 'Option::Some(value = 5)\nOption::Some(value = "plain")\n'
        assert run(_MAYBE, "--mi=-", "--mj=[1]") == (
            "Option::Some(value = 0)\nOption::Some(value = [1])\n"
        )

    def test_text_neither_reads_gives_both_reasons(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = _refusal(run, capsys, _MAYBE, "--mi=None")

        assert "not a dash" in error
        assert "'None'" in error or '"None"' in error
        assert "integer" in error or "int" in error

    def test_a_refused_effect_is_not_replaced(
        self, run: Run, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = _MAYBE.replace(
            'raise Plain(message = "not a dash")', "Some(parse::[int](ask(source)))", 1
        )

        error = _refusal(run, capsys, source, "--mi=5")

        assert "blocked" in error
