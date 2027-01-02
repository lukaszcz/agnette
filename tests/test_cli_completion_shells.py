"""Tab completion in real shells, through the completion scripts users have installed."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._agm_zygote import serving
from tests._package_helpers import install_directory
from tests._shell_completion_helpers import (
    SHELLS,
    CompletionShell,
    offering,
    shell_setup,
)
from tests._timeouts import DEADLOCK_TIMEOUT

# Every command substitution here would create ``ran`` in the completion directory.
_HOSTILE = (
    "p0$(touch ran)",
    "p1\\$(touch ran)",
    "p2`touch ran`",
    "p3 two  spaces\tand a tab",
    "p4'single\"double",
    "p5\\",
    "p6*?[x](y)",
    "p7;touch ran;",
    "p8:colon=equals",
    "p9 !bang",
    "pa\x1b[1mescape",
    'pc "$x" {1,2} ~ # & | < > ^ %',
)

_PROGRAM = """\
enum Mode
  | alpha
  | alps

program def main(
  @arg-named mode: Mode = Mode::alpha,
  @arg-named out: path = "o",
) -> unit = ()
"""


@pytest.fixture(scope="module")
def agm(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """An ``agm`` run by processes that have imported AgM, sparing each Tab press a cold start."""
    prefix = tmp_path_factory.mktemp("agm")
    (prefix / "bin").mkdir()
    executable = prefix / "bin" / "agm"
    with serving(executable, prefix / "zygote-stderr.txt"):
        yield executable


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "work"
    directory.mkdir()
    return directory


@pytest.mark.parametrize("name", SHELLS)
def test_a_hostile_file_name_is_completed_as_it_is(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    for file in _HOSTILE:
        (work / file).touch()
    (work / "d*?[1]").mkdir()
    (work / "d*?[1]" / "inner").touch()

    with CompletionShell(name, tmp_path, work, env, agm) as shell:
        directory = shell.tab("agm config cp d").rstrip()
        line = shell.tab(f"{directory}in")
        assert shell.words(line)[-1] == "d*?[1]/inner", line
        for file in _HOSTILE:
            line = shell.tab(f"agm config cp {file[:2]}")
            assert shell.words(line) == ["agm", "config", "cp", file], line
        shell.tab("agm config cp p", tabs=2)
        listing = shell.output

    assert b"(eval)" not in listing
    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
def test_a_hostile_file_name_is_completed_after_a_quote_or_a_flag(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    files = (*_HOSTILE[:4], "(draft) x", "What now?", "wow!", "it's'", 'q"')
    for file in files:
        (work / file).touch()

    with CompletionShell(name, tmp_path, work, env, agm) as shell:
        for typed in ('agm config cp "', "agm config cp '", "agm exec --trace-file="):
            flag = "--trace-file=" if typed.endswith("=") else ""
            for file in files:
                # Unquoted, only a stem of plain characters can be typed.
                if flag and not file[0].isalnum():
                    continue
                stem = file[:2] if typed[-1] not in file[:2] else file[:1]
                line = shell.tab(f"{typed}{stem}")
                assert shell.words(line)[-1] == f"{flag}{file}", line

    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
def test_a_name_with_backslashes_stays_quoted_after_an_open_quote(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    files = ("x\\'\";touch ran #", "x\\';touch ran #", "x\\nb")
    for index, file in enumerate(files):
        (work / f"d{index}").mkdir()
        (work / f"d{index}" / file).touch()

    with CompletionShell(name, tmp_path, work, env, agm) as shell:
        for opened in ("$'", "'", '"'):
            for index, file in enumerate(files):
                line = shell.tab(f"agm config cp {opened}d{index}/x")
                assert shell.words(line)[-1] == f"d{index}/{file}", line

    assert not (work / "ran").exists()


def _completing(body: str, slot: str = "arg-named") -> str:
    """A program whose ``--token`` is completed by a ``completions`` with *body*."""
    return (
        "record Token\ninstance Complete[Token]\n"
        f"  def completions(prefix) -> array[text] = {body}\n"
        f"program def main(@{slot} token: Token) -> unit = ()\n"
    )


@pytest.mark.parametrize("name", SHELLS)
def test_what_a_program_completer_offers_is_all_that_is_offered(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    programs = {
        "dash": _completing('["-draft", "--warning"]'),
        "empty": _completing("[]"),
        "no-match": _completing('["different"]'),
        "blank": _completing('[""]'),
        "failed": _completing('raise Abort(message = "no")'),
        "uncompleted": "program def main(@arg-named token: text) -> unit = ()\n",
    }
    for program, source in programs.items():
        (work / f"{program}.agl").write_text(source, encoding="utf-8")
    package = work / "tools"
    (package / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (package / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n'
        '[commands]\npick = { program = "tools/pick::main" }\n'
    )
    (package / MODULE_TREE_DIRNAME / "pick.agl").write_text(_completing('["-draft"]', "arg-pos"))
    install_directory(package, home=Path(env["HOME"]), env=env)
    (work / "unrelated").touch()
    completed = {
        "agm exec dash.agl --token=-dr": "agm exec dash.agl --token=-draft",
        # After ``--``, a value spelled like an option of ``agm exec`` is the program's.
        "agm exec -- dash.agl --token --war": "agm exec -- dash.agl --token --warning",
        "agm pick -- -dr": "agm pick -- -draft",
        "agm exec uncompleted.agl --token unrel": "agm exec uncompleted.agl --token unrelated",
    }
    if name == "bash":
        completed["agm exec blank.agl --token="] = "agm exec blank.agl --token="
    nothing = [
        "agm pick -- unrel",
        *(
            f"agm exec {program}.agl --token{separator}unrel"
            for program in ("empty", "no-match", "failed")
            for separator in (" ", "=")
        ),
    ]

    with CompletionShell(name, tmp_path, work, env, agm) as shell:
        lines = {typed: shell.tab(typed) for typed in (*completed, *nothing)}
        words = {typed: shell.words(lines[typed]) for typed in completed}

    assert words == {typed: line.split() for typed, line in completed.items()}
    assert {typed: lines[typed] for typed in nothing} == {typed: typed for typed in nothing}


def test_fish_runs_a_program_completer_once_per_request(
    tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    fish = shutil.which("fish")
    if fish is None:
        pytest.skip("no fish")
    script, env = shell_setup("fish", tmp_path / "shell-home", env, agm)
    (work / "p.agl").write_text(
        "record Token\ninstance Complete[Token]\n"
        "  def completions(prefix) =\n"
        '    let _: unit = exec("echo run >> calls")\n'
        '    ["sample value"]\n'
        "program def main(@arg-named token: Token, @arg-named plain: text) -> unit = ()\n"
    )
    (work / "sample-file").touch()
    result = subprocess.run(
        [
            fish,
            "--no-config",
            "-c",
            'source "$argv[1]"; for line in $argv[2..-1]; complete --do-complete="$line"; end',
            str(script),
            "agm exec p.agl --token sam",
            "agm exec p.agl --plain sam",
            "agm exec p.agl --token sam",
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=DEADLOCK_TIMEOUT,
        check=True,
    )
    assert result.stdout.splitlines() == ["sample value", "sample-file", "sample value"]
    assert (work / "calls").read_text().splitlines() == ["run", "run"]


def test_zsh_completes_quoted_attached_option(
    tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    with CompletionShell("zsh", tmp_path, work, env, agm) as shell:
        for typed in ('agm exec "--sandbox=nat', 'agm exec "--sandbox=nat"'):
            line = shell.tab(typed)
            assert shell.words(line) == ["agm", "exec", "--sandbox=native"], line


@pytest.mark.parametrize("name", SHELLS)
def test_empty_positional_candidate_is_inserted_as_an_argument(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    offered = {**env, **offering([("", "")])}
    with CompletionShell(name, tmp_path, work, offered, agm) as shell:
        for typed in ("agm go ", "agm go '", 'agm go "'):
            line = shell.tab(typed)
            assert shell.words(line) == ["agm", "go", ""], line


def test_bash_completion_does_not_insert_partial_quoting(
    tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    typed = "agm config cp "
    for file in ("report*one", "report?two", "user@example", "userexample"):
        (work / file).touch()
    with CompletionShell("bash", tmp_path, work, env, agm) as shell:
        line = shell.tab(f"{typed}rep")
        assert shell.words(line)[-1] == "report"
        line = shell.tab(f"{typed}report", tabs=2)
        assert shell.words(line)[-1] == "report"
        assert b"one" in shell.output and b"two" in shell.output
        line = shell.tab(f"{typed}report*")
        assert shell.words(line)[-1] == "report*one"
        line = shell.tab(f"{typed}user@ex")
        assert shell.words(line)[-1] == "user@example", line


def test_bash_completes_at_the_cursor(
    tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    expected = {
        ("agm exec p.agl --trace-file é: --mode al", " --out other"): (
            "agm exec p.agl --trace-file é: --mode alp --out other"
        ),
        ("agm exec p.agl --mode=al", "pha"): "agm exec p.agl --mode=alpha",
        ('agm exec p.agl --mode "alph', '"'): 'agm exec p.agl --mode "alpha"',
    }

    with CompletionShell("bash", tmp_path, work, env, agm) as shell:
        lines = {(typed, suffix): shell.tab(typed, suffix=suffix) for typed, suffix in expected}

    assert lines == expected


@pytest.mark.parametrize("name", SHELLS)
def test_hostile_candidates_and_help_of_a_program_are_only_text(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    items = [
        ("v0\\$(touch ran)", "help \\$(touch ran) `touch ran` \"' : \\"),
        ("v1\nnext", "$(touch ran)\n; touch ran"),
        ("v2$'touch ran'", "[/unbalanced] (y)"),
    ]

    with CompletionShell(name, tmp_path, work, {**env, **offering(items)}, agm) as shell:
        for value, _help in items:
            line = shell.tab(f"agm go {value[:2]}")
            assert shell.words(line) == ["agm", "go", value], line
        shell.tab("agm go v", tabs=2)
        listing = shell.output

    assert b"(eval)" not in listing
    assert not (work / "ran").exists()


_COMPLETED = (
    ("agm exec p.agl --mode al", "agm exec p.agl --mode alp"),
    ("agm exec -- p.agl --mode al", "agm exec -- p.agl --mode alp"),
    ("agm exec -- p.agl --mode=al", "agm exec -- p.agl --mode=alp"),
    ("agm exec p.agl --mode=al", "agm exec p.agl --mode=alp"),
    ("agm exec p.agl --mode=", "agm exec p.agl --mode=alp"),
    ('agm exec p.agl --mode "al', 'agm exec p.agl --mode "alp'),
    ("agm exec --sandbox=nat", "agm exec --sandbox=native "),
    ("agm exec p.agl --trace-file=x:", "agm exec p.agl --trace-file=x:y=z "),
    ("agm exec p.agl --trace-file=x:y=", "agm exec p.agl --trace-file=x:y=z "),
    ("agm exec p.agl --trace-file x:", "agm exec p.agl --trace-file x:y=z "),
    ("agm exec p.agl --trace-file x: --mode al", "agm exec p.agl --trace-file x: --mode alp"),
    (
        "agm  exec p.agl --trace-file 'é:'  --mode al",
        "agm  exec p.agl --trace-file 'é:'  --mode alp",
    ),
    ("agm exec --warning=tab-indentation=al", "agm exec --warning=tab-indentation=allow "),
    (
        "agm -- exec p.agl --warning=tab-indentation=al",
        "agm -- exec p.agl --warning=tab-indentation=allow ",
    ),
    ("agm exec p.agl --out=su", "agm exec p.agl --out=subdir/"),
    ("agm exec p.agl --out=~/ho", "agm exec p.agl --out=~/homedir/"),
    ("agm exec p.agl --out su", "agm exec p.agl --out subdir/ "),
    ("agm exec p.agl --out=subdir/in", "agm exec p.agl --out=subdir/inner/"),
    ("agm config cp ~/ho", "agm config cp ~/homedir/ "),
    ("agm config cp su", "agm config cp subdir/ "),
    ("agm config cp x", "agm config cp x:y=z "),
)


@pytest.mark.parametrize("name", SHELLS)
def test_completes_the_word_at_the_cursor(
    name: str, tmp_path: Path, work: Path, env: dict[str, str], agm: Path
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    (work / "x:y=z").touch()
    (work / "subdir" / "inner").mkdir(parents=True)
    (Path(env["HOME"]) / "homedir").mkdir()

    with CompletionShell(name, tmp_path, work, env, agm) as shell:
        for typed, completed in _COMPLETED:
            # Bash appends a blank to offered directories, unlike zsh's directory group.
            if name == "bash" and "=" in typed.rsplit(" ", 1)[-1] and completed.endswith("/"):
                completed += " "
            assert shell.tab(typed) == completed
