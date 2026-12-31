"""What a completion run prints for each shell, whatever shells are installed."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import typer
from typer.main import get_command

from agnette.agm import cli
from agnette.agm.cli_dispatch import RegisteredCommandGroup
from agnette.agm.shell_completion import powershell_quote, register, zsh_quote
from tests._shell_completion_helpers import offering, offering_main

_HOSTILE = ("a$(x)", "a\\$(x)", "a`x`", "a 'b\" \\", "a*?[x](y);&|<>", "a:b=c", "a\x1b[1m!")

type Complete = Callable[..., str]


@pytest.fixture
def complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Complete:
    """Return a runner of one completion request in an empty directory and home."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def run(
        shell: str,
        variables: dict[str, str],
        main: Callable[[], None] = cli.main,
        status: int = 0,
    ) -> str:
        # Click names the program after ``argv`` only when ``__main__`` belongs to no package,
        # which it does under ``python -m pytest`` but not in an xdist worker.
        monkeypatch.setattr(sys.modules["__main__"], "__package__", None)
        monkeypatch.setattr(sys, "argv", ["agm"])
        for name, value in {"_AGM_COMPLETE": f"complete_{shell}", **variables}.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(SystemExit) as exit_info:
            main()
        assert exit_info.value.code == status
        return capsys.readouterr().out.removesuffix("\n")

    return run


def _option_main() -> None:
    register()
    app = typer.Typer(cls=RegisteredCommandGroup)

    @app.callback()
    def root() -> None:
        pass

    @app.command()
    def run(
        mode: str = typer.Option("", "--mode", "-m", autocompletion=lambda: ["blue", "-xyz"]),
        word: str = typer.Argument("", autocompletion=lambda: ["-x=on", "--foo=bar"]),
    ) -> None:
        pass

    get_command(app).main(prog_name="agm")


@pytest.mark.parametrize("argument", ["--memory", "--memory=1"])
def test_options_after_separator_are_positional(
    complete: Complete, tmp_path: Path, argument: str
) -> None:
    (tmp_path / "positional-file").touch()
    line = f"agm run -- {argument} pos"
    assert "positional-file" in complete("zsh", _zsh(line))
    variables = {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"}
    assert complete("fish", variables) == "positional-file"
    assert complete("bash", _bash("agm", "run", "--", argument, "pos")) == "positional-file"


def _zsh(line: str) -> dict[str, str]:
    return {"_TYPER_COMPLETE_ARGS": line}


def _bash(*words: str, cword: int | None = None) -> dict[str, str]:
    return {
        "COMP_WORDS": "\n".join(words),
        "COMP_CWORD": str(len(words) - 1 if cword is None else cword),
    }


_ZSH_WORD = re.compile(r"\$'((?:[^\\' \t\r\n]|\\.)*)'")


def _zsh_arrays(output: str) -> list[list[str]]:
    """Decode the candidate arrays of a zsh completion, which hold quoted words only."""
    arrays = []
    for body in re.findall(r"ws\d=\(((?:\$'(?:[^\\']|\\.)*'| )*)\);", output):
        words = _ZSH_WORD.findall(body)
        assert " ".join(f"$'{word}'" for word in words) == body
        arrays.append([_zsh_decode(word) for word in words])
    return arrays


def _zsh_decode(word: str) -> str:
    return re.sub(
        r"\\(?:x([0-9a-f]{2})|(.))",
        lambda m: chr(int(m[1], 16)) if m[1] else m[2],
        word,
    )


def _described(spec: str) -> tuple[str, str]:
    """Split a ``_describe`` entry into its value and help, as compdescribe does."""
    match = re.match(r"((?:[^\\:]|\\.)*)(?::(.*))?", spec, re.DOTALL)
    assert match is not None
    return re.sub(r"\\(.)", r"\1", match[1]), match[2] or ""


def test_zsh_receives_every_candidate_and_help_as_a_quoted_word(complete: Complete) -> None:
    items = [(value, f"help {value}\nmore") for value in (*_HOSTILE, "a\nb", "a\tb")]

    output = complete("zsh", {**_zsh("agm go a"), **offering(items)}, offering_main)

    [specs] = _zsh_arrays(output)
    described = [_described(spec) for spec in specs]
    assert [value for value, _help in described] == [value for value, _help in items]
    assert all(text.isprintable() and text.startswith("help ") for _value, text in described)


def test_zsh_offers_empty_candidate_instead_of_falling_back_to_files(complete: Complete) -> None:
    output = complete("zsh", {**_zsh("agm go "), **offering([("", "empty value")])}, offering_main)

    assert "_files" not in output
    assert "empty\\x20value" in output
    assert "compadd" in output


def test_zsh_quoting_leaves_nothing_for_the_shell_to_rewrite() -> None:
    text = "".join(map(chr, range(1, 128))) + "é $(x)"

    quoted = zsh_quote(text)

    match = _ZSH_WORD.fullmatch(quoted)
    assert match is not None
    assert _zsh_decode(match[1]) == text


@pytest.mark.parametrize(
    ("line", "offered"),
    [
        ("agm config cp ", "a b"),
        ("agm config cp a\\ ", "a b"),
        ("agm config cp 'a ", "a b"),
        ("agm ", "config"),
    ],
)
def test_an_escaped_or_quoted_blank_does_not_end_the_word(
    complete: Complete, tmp_path: Path, line: str, offered: str
) -> None:
    (tmp_path / "a b").touch()

    output = complete("zsh", _zsh(line))

    assert offered in [_described(spec)[0] for specs in _zsh_arrays(output) for spec in specs]


def test_zsh_keeps_what_precedes_an_attached_or_home_value(
    complete: Complete, tmp_path: Path
) -> None:
    home = Path.home()
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir()
    (tmp_path / "data.txt").touch()

    attached = complete("zsh", _zsh("agm exec --trace-file=data"))
    tilde = complete("zsh", _zsh("agm exec --trace-file=~/lo"))

    # The directory is offered apart, to take no blank.
    assert sorted(_zsh_arrays(attached)) == [["data.txt"], ["data/"]]
    assert "compset -P '[^=]#=' && _describe" in attached
    assert _zsh_arrays(tilde) == [["logs/"]]
    assert "compset -P '\\~/'" in tilde


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("agm exec --max-call-depth ", "_files"),
        ("agm exec --max-call-depth=", "compset -P '[^=]#=' && _files"),
        # Only an option takes an attached value.
        ("agm help --no-such=", "compset -P '[^=]#=' && _files"),
    ],
)
def test_zsh_completes_files_when_nothing_is_offered(
    complete: Complete, line: str, expected: str
) -> None:
    assert complete("zsh", _zsh(line)) == expected


_BASH_INERT = re.compile(
    r"\$'(?P<ansi>(?:[^'\\]|\\.)*)'"
    r"|'(?P<single>[^']*)'"
    r'|"(?P<double>[^"$`\\!]*)"'
    r"|(?P<bare>[A-Za-z0-9_./:=@%+,~-]|[^\x00-\x7f])"
)
_BASH_ANSI = {"n": "\n", "e": "\x1b"}


def _bash_value(line: str) -> str:
    """Return the value of *line*, which may only hold quoted and inert plain text."""
    value = ""
    position = 0
    while position < len(line):
        match = _BASH_INERT.match(line, position)
        assert match is not None, f"live text at {position} of {line!r}"
        position = match.end()
        if match["ansi"] is not None:
            value += re.sub(
                r"\\(?:x([0-9a-f]{2})|(.))",
                lambda m: chr(int(m[1], 16)) if m[1] else _BASH_ANSI[m[2]],
                match["ansi"],
            )
        else:
            value += match[match.lastgroup or "bare"]
    return value


_AWKWARD = (
    *_HOSTILE,
    "p$(touch ran)",
    "(draft) x",
    "What now?",
    "wow!",
    "*",
    "'a b",
    "it's'",
    'q"',
    "a\nb",
    "a\\",
    "[a]+(b)",
    "~a",
    "$'x'",
    "x\\'\";touch ran #",
    "x\\';touch ran #",
    "x\\nb",
)


@pytest.mark.parametrize("quote", ["", '"', "'", "$'"])
def test_bash_receives_text_that_stays_quoted_without_its_backslashes(
    complete: Complete, quote: str
) -> None:
    items = [(value, "") for value in _AWKWARD]
    mark = quote[-1:]

    output = complete("bash", {**_bash("agm", "go", quote), **offering(items)}, offering_main)

    words = output.split("\n")
    assert len(words) == len(items)
    for word, (value, _help) in zip(words, items, strict=True):
        # Nothing the glob bash applies to the word could match another name with.
        assert not set("*?[") & set(word)
        # Readline drops an open quote the word repeats, and closes one it does not end with.
        opening = quote[:-1] if mark and word.startswith(mark) else quote
        closing = "" if mark and word.endswith(mark) else mark
        line = f"{opening}{word}{closing}"
        assert _bash_value(line) == value
        # Bash 5.0 may match the word as a pattern and drop its backslashes.
        _bash_value(line.replace("\\", ""))


@pytest.mark.parametrize(
    ("text", "quote", "expected"),
    [
        ("a b~é", "", "a' 'b'~'é"),
        ("*?[\n\x1b'", "", "$'\\x2a'$'\\x3f'$'\\x5b'$'\\n'$'\\e'\"'\""),
        ('a "$`\\!(', '"', 'a "\'"\'""\'$\'""\'`\'""\'\\\'""\'!\'""\'(\'""'),
        ("a'b $*", "'", "a'\"'\"'b $'$'\\x2a'''"),
        ("(x)", '"', '""\'(\'"x)'),
        ('x"', '"', 'x"\'"\'""'),
        ("a\\b", "'", "a''\\''b"),
        ("a\\b", "$'", "a''\\''b"),
    ],
)
def test_bash_quoting_follows_the_open_quote(
    complete: Complete, text: str, quote: str, expected: str
) -> None:
    variables = {**_bash("agm", "go", quote), **offering([(text, "")])}

    assert complete("bash", variables, offering_main) == expected


@pytest.mark.parametrize(
    ("typed", "directory"),
    [
        ("d$'\\x2a'/", "d*"),
        ("$'\\e\\x74'/", "\x1bt"),
        ('a"\'"b/', "a'b"),
        ("'a\\'/", "a\\"),
        ('"a\\"$b"/', 'a"$b'),
        ('"a"\\ b/', "a b"),
        ("$'a\\\\/", "a\\"),
        ("a\\ b/", "a b"),
        ("a\\ b/\\", "a b"),
    ],
)
@pytest.mark.parametrize("with_line", [False, True])
def test_bash_words_are_read_as_bash_reads_them(
    complete: Complete, tmp_path: Path, typed: str, directory: str, with_line: bool
) -> None:
    (tmp_path / directory).mkdir()
    (tmp_path / directory / "f").touch()
    variables = _bash("agm", "config", "cp", typed)
    if with_line:
        line = f"agm config cp {typed}"
        variables.update(COMP_LINE=line, COMP_POINT=str(len(line.encode())))

    output = complete("bash", variables)

    assert output.endswith("f")


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        (_bash("agm", "exec", "--trace-file", "=", "x"), "x\\:y".replace("\\", "")),
        (_bash("agm", "exec", "--trace-file", "="), "x:y"),
        (_bash("agm", "exec", "--trace-file", "=", "x", ":"), "y"),
        (_bash("agm", "exec", "--trace-file", "=", "x", ":", "y"), "y"),
        (_bash("agm", "exec", "--trace-file", "x", ":"), "y"),
        # A ``COMP_WORDBREAKS`` without ``:`` leaves the word whole.
        (_bash("agm", "exec", "--trace-file", "x:"), "x:y"),
        (_bash("agm", "exec", "--trace-file", '"x:'), "x:y"),
        (_bash("agm", "exec", "--trace-file", ""), "x:y"),
        (_bash("agm", "exec", "--trace-file", "=", '"'), "x:y"),
        (_bash("agm", "exec", "--trace-file", 'x":'), ":y"),
        # An earlier attached value, and a cursor before later words.
        (_bash("agm", "exec", "--max-call-depth", "=", "3", "--trace-file", "x"), "x:y"),
        (_bash("agm", "exec", "--trace-file", "x", "tail", cword=3), "x:y"),
        # Quoting within the word.
        (_bash("agm", "exec", "--trace-file", "x\\:"), "x:y"),
        (_bash("agm", "exec", "--trace-file", '"x":'), "x:y"),
    ],
)
def test_bash_offers_what_replaces_the_word_it_split(
    complete: Complete, tmp_path: Path, variables: dict[str, str], expected: str
) -> None:
    (tmp_path / "x:y").touch()

    assert complete("bash", variables) == expected


@pytest.mark.parametrize(
    ("line", "words", "expected"),
    [
        ("agm  config cp a", ("agm", "config", "cp", "a"), "a' 'b"),
        ("agm config cp 'a", ("agm", "config", "cp", "'a"), "a b"),
        ("agm config cp 'a ", ("agm", "config", "cp", "'a "), "a b"),
        ("agm config cp ", ("agm", "config", "cp", ""), "a' 'b"),
        ("agm config cp a\\ b", ("agm", "config", "cp", "a\\ b"), "a' 'b"),
    ],
)
def test_bash_uses_command_line_word_boundaries(
    complete: Complete, tmp_path: Path, line: str, words: tuple[str, ...], expected: str
) -> None:
    (tmp_path / "a b").touch()
    variables = {**_bash(*words), "COMP_LINE": line, "COMP_POINT": str(len(line.encode()))}

    assert complete("bash", variables) == expected


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (("--mode", "x", ":", "--mode", "blu"), "blue"),
        (("--mode", "=", "-x"), "-xyz"),
    ],
)
def test_bash_fallback_after_a_break(
    complete: Complete, words: tuple[str, ...], expected: str
) -> None:
    assert complete("bash", _bash("agm", "run", *words), _option_main) == expected


def test_bash_replaces_at_word_break(complete: Complete, tmp_path: Path) -> None:
    (tmp_path / "a@branch").touch()
    assert complete("bash", _bash("agm", "config", "cp", "a", "@", "br")) == "@branch"


def test_bash_distinguishes_an_unavailable_instance_from_no_completer(
    complete: Complete, tmp_path: Path
) -> None:
    # The program is checked, but lowering the instance cannot read the resource.
    (tmp_path / "p.agl").write_text(
        'let prompt = resource("missing.md")\n'
        "record Token\ninstance Complete[Token]\n"
        "  def completions(prefix) = [prompt]\n"
        "program def main(@arg-named token: Token, @arg-named plain: text) -> unit = ()\n"
    )

    assert complete("bash", _bash("agm", "exec", "p.agl", "--token", ""), status=3) == ""
    assert complete("bash", _bash("agm", "exec", "p.agl", "--plain", "")) == ""


def test_bash_multiple_escaped_matches_do_not_share_a_partial_escape(complete: Complete) -> None:
    variables = {**_bash("agm", "go", "a"), **offering([("a*", ""), ("a?", "")])}
    answers = complete("bash", variables, offering_main).splitlines()
    assert len(answers) == 2
    assert [_bash_value(answer) for answer in answers] == ["a*", "a?"]
    assert os.path.commonprefix(answers) == "a"


def test_bash_completion_with_cursor_inside_current_word(complete: Complete) -> None:
    line = "agm run --mode bl"
    variables = {
        **_bash("agm", "run", "--mode", "blue"),
        "COMP_LINE": line + "ue",
        "COMP_POINT": str(len(line)),
    }
    assert complete("bash", variables, _option_main) == "blue"

    line = "agm run --mode=b"
    variables = {
        **_bash("agm", "run", "--mode", "=", "blue-extra"),
        "COMP_LINE": line + "lue-extra",
        "COMP_POINT": str(len(line)),
    }
    assert complete("bash", variables, _option_main) == "blue"

    # Readline keeps an already-matching suffix to the right of the cursor.
    variables.update(_bash("agm", "run", "--mode", "=", "blue"), COMP_LINE=line + "lue")
    assert complete("bash", variables, _option_main) == "b"


def test_bash_completion_uses_byte_cursor_before_later_arguments(
    complete: Complete, tmp_path: Path
) -> None:
    (tmp_path / "éclair").touch()
    before = "agm config cp é"
    variables = {
        **_bash("agm", "config", "cp", "é", "later", cword=3),
        "COMP_LINE": before + " later",
        "COMP_POINT": str(len(before.encode())),
    }

    assert complete("bash", variables) == "éclair"


def test_bash_offers_attached_directories_and_leaves_a_home_prefix_bare(
    complete: Complete, tmp_path: Path
) -> None:
    (Path.home() / "logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir()

    assert complete("bash", _bash("agm", "config", "cp", "~/lo")) == "~/logs/"
    assert complete("bash", _bash("agm", "exec", "--trace-file", "=", "~/lo")) == "~/logs/"
    assert complete("bash", _bash("agm", "exec", "--trace-file", "=", "da")) == "data/"
    assert complete("bash", _bash("agm", "exec", "--trace-file", "da")) == "data/"
    assert complete("bash", _bash("agm", "exec", "--trace-file", "=", '"da')) == "data/"
    # Bash replaces the whole word here, so its own completion would not apply.
    for word in ('"--trace-file=da', "--trace-file=da"):
        assert complete("bash", _bash("agm", "exec", word)).endswith("data/")


def test_short_option_equals_does_not_offer_invalid_value(complete: Complete) -> None:
    variables = {**_zsh("agm run -m=blu"), "_TYPER_COMPLETE_FISH_ACTION": "get-args"}
    assert complete("fish", variables, _option_main) == ""


@pytest.mark.parametrize(
    ("line", "expected"),
    [("agm run --mode -x", "-xyz"), ("agm run -- -x=", "-x=on")],
)
def test_dash_prefixed_values_are_completed(complete: Complete, line: str, expected: str) -> None:
    variables = {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"}
    assert complete("fish", variables, _option_main) == expected
    assert [
        _described(spec)[0]
        for group in _zsh_arrays(complete("zsh", _zsh(line), _option_main))
        for spec in group
    ] == [expected]


@pytest.mark.parametrize("host_options", ["", "--no-stdlib "])
def test_option_completion_reads_program_once(
    complete: Complete, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_options: str
) -> None:
    from agnette.core import fs

    program = tmp_path / "program.agl"
    program.write_text("program def main(@arg-named mode: text) -> unit = ()\n")
    read_text = fs.read_text
    reads = 0

    def counted(path: Path) -> str:
        nonlocal reads
        if path == program:
            reads += 1
        return read_text(path)

    monkeypatch.setattr(fs, "read_text", counted)
    output = complete("zsh", _zsh(f"agm exec {host_options}{program} --mo"))
    assert "--mode" in output
    assert reads == 1


def test_exec_file_separator_stops_host_options_but_not_program_options(
    complete: Complete, tmp_path: Path
) -> None:
    program = tmp_path / "p.agl"
    program.write_text(
        "enum Mode\n  | alpha\nprogram def main(@arg-named mode: Mode) -> unit = ()\n"
    )

    def fish(tail: str) -> str:
        return complete(
            "fish",
            {**_zsh(f"agm exec -- {program} {tail}"), "_TYPER_COMPLETE_FISH_ACTION": "get-args"},
        )

    assert fish("--warning=tab-indentation=al") == ""
    assert "--warning" not in fish("--war")
    assert fish("--mode=al") == "--mode=alpha"
    assert (
        complete(
            "fish",
            {
                **_zsh(f"agm exec {program} --warning=tab-indentation=al"),
                "_TYPER_COMPLETE_FISH_ACTION": "get-args",
            },
        )
        == "--warning=tab-indentation=allow"
    )


@pytest.mark.parametrize(
    ("typed", "expected"), [("-- ", "alpha"), ("-- alpha ", "beta"), ("alpha -- ", "beta")]
)
def test_a_program_separator_does_not_shift_the_positional_slot(
    complete: Complete, tmp_path: Path, typed: str, expected: str
) -> None:
    program = tmp_path / "p.agl"
    program.write_text(
        "enum First\n  | alpha\n\nenum Second\n  | beta\n\n"
        "program def main(first: First, second: Second) -> unit = ()\n"
    )

    line = f"agm exec {program} {typed}"
    answer = complete("fish", {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"})

    assert answer == expected


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("", ["alpha", "gamma"]),
        ("--first gamma ", ["beta"]),
        ("-f gamma ", ["beta"]),
        ("gamma ", ["beta"]),
        ("--other gamma ", ["alpha", "gamma"]),
    ],
)
def test_a_parameter_given_by_name_leaves_its_positional_slot_to_the_next(
    complete: Complete, tmp_path: Path, typed: str, expected: list[str]
) -> None:
    program = tmp_path / "p.agl"
    program.write_text(
        "enum First\n  | alpha\n  | gamma\n\nenum Second\n  | beta\n\n"
        "program def main(\n"
        '  @arg-std @opt-short("f") first: First = First::alpha,\n'
        "  second: Second,\n"
        "  @arg-named other: First = First::alpha,\n"
        ") -> unit = ()\n"
    )

    line = f"agm exec {program} {typed}"
    answer = complete("fish", {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"})

    assert answer.splitlines() == expected


def test_flags_offered_after_the_file_omit_positional_only_parameters(
    complete: Complete, tmp_path: Path
) -> None:
    program = tmp_path / "p.agl"
    program.write_text(
        "program def main(region: text, @arg-named regime: text) -> unit = ()\n", encoding="utf-8"
    )

    line = f"agm exec {program} --reg"
    answer = complete("fish", {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"})

    assert [entry.split("\t")[0] for entry in answer.splitlines()] == ["--regime"]


def test_double_dash_preserves_positional_value_with_equals(complete: Complete) -> None:
    line = "agm run -- --foo=ba"
    variables = {**_zsh(line), "_TYPER_COMPLETE_FISH_ACTION": "get-args"}
    assert complete("fish", variables, _option_main) == "--foo=bar"
    assert [
        _described(spec)[0]
        for group in _zsh_arrays(complete("zsh", _zsh(line), _option_main))
        for spec in group
    ] == ["--foo=bar"]
    assert complete("bash", _bash("agm", "run", "--", "--foo", "=", "ba"), _option_main) == "bar"


@pytest.mark.parametrize("action", ["get-args", "get-args-if-any"])
def test_fish_receives_one_line_per_candidate(complete: Complete, action: str) -> None:
    items = [("v$(x) y", "two\nlines\t(x)"), ("v2", ""), ("v\nsplit", ""), ("v\tsplit", "")]
    variables = {**_zsh("agm go v"), **offering(items)}

    listed = complete("fish", {**variables, "_TYPER_COMPLETE_FISH_ACTION": action}, offering_main)

    assert listed == "v$(x) y\ttwo lines (x)\nv2"


@pytest.mark.parametrize(
    ("action", "items", "status"),
    [
        ("get-args-if-any", [], 1),
        ("is-args", [], 1),
        ("is-args", [("value", "")], 0),
        ("", [], 0),
    ],
)
def test_fish_reports_when_to_fall_back_to_files(
    complete: Complete, action: str, items: list[tuple[str, str]], status: int
) -> None:
    variables = {**_zsh("agm go v"), **offering(items), "_TYPER_COMPLETE_FISH_ACTION": action}
    assert complete("fish", variables, offering_main, status=status) == ""


def test_fish_offers_an_attached_value_with_its_flag(complete: Complete) -> None:
    variables = {**_zsh("agm exec --sandbox=nat"), "_TYPER_COMPLETE_FISH_ACTION": "get-args"}

    assert complete("fish", variables) == "--sandbox=native"


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_powershell_receives_quoted_candidates(complete: Complete, shell: str) -> None:
    items = [("v$(x)", "a ::: b"), ("v'’", " \n\t"), ("v:::w", ""), ("v\nw", "")]
    variables = {
        "_TYPER_COMPLETE_ARGS": "agm go 'v",
        "_TYPER_COMPLETE_WORD_TO_COMPLETE": "'v",
        **offering(items),
    }

    output = complete(shell, variables, offering_main)

    assert output == "'v$(x)':::a :: b\n'v''’’'::: "


@pytest.mark.parametrize(
    ("text", "expected"),
    [("--x=a/b.c", "--x=a/b.c"), ("a:", "'a:'"), ("@a", "'@a'"), ("a b", "'a b'")],
)
def test_powershell_quoting(text: str, expected: str) -> None:
    assert powershell_quote(text) == expected
