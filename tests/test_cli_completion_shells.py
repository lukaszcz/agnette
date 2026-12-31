"""Tab completion in real shells, through the completion scripts users have installed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._package_helpers import install_directory
from tests._shell_completion_helpers import (
    OFFERING_AGM,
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
  @arg-named maybe: Option[path] = None,
) -> unit = ()
"""


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "work"
    directory.mkdir()
    return directory


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize("files", [_HOSTILE[:6], _HOSTILE[6:]], ids=["expansions", "operators"])
def test_a_hostile_file_name_is_completed_as_it_is(
    name: str, files: tuple[str, ...], tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    for file in files:
        (work / file).touch()

    with CompletionShell(name, tmp_path, work, env) as shell:
        for file in files:
            line = shell.tab(f"agm config cp {file[:2]}")
            assert shell.words(line) == ["agm", "config", "cp", file], line
        shell.tab("agm config cp p", tabs=2)
        listing = shell.output

    assert b"(eval)" not in listing
    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize(
    "typed", ['agm config cp "', "agm config cp '", "agm exec --trace-file="], ids=repr
)
def test_a_hostile_file_name_is_completed_after_a_quote_or_a_flag(
    name: str, typed: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    files = (*_HOSTILE[:4], "(draft) x", "What now?", "wow!", "it's'", 'q"')
    for file in files:
        (work / file).touch()
    flag = "--trace-file=" if typed.endswith("=") else ""
    if flag:
        # Unquoted, only a stem of plain characters can be typed.
        files = tuple(file for file in files if file[0].isalnum())

    with CompletionShell(name, tmp_path, work, env) as shell:
        for file in files:
            stem = file[:2] if typed[-1] not in file[:2] else file[:1]
            line = shell.tab(f"{typed}{stem}")
            assert shell.words(line)[-1] == f"{flag}{file}", line

    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize("opened", ["$'", "'", '"'], ids=repr)
def test_a_name_with_backslashes_stays_quoted_after_an_open_quote(
    name: str, opened: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    files = ("x\\'\";touch ran #", "x\\';touch ran #", "x\\nb")
    for index, file in enumerate(files):
        (work / f"d{index}").mkdir()
        (work / f"d{index}" / file).touch()

    with CompletionShell(name, tmp_path, work, env) as shell:
        for index, file in enumerate(files):
            line = shell.tab(f"agm config cp {opened}d{index}/x")
            assert shell.words(line)[-1] == f"d{index}/{file}", line

    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
def test_completion_continues_inside_a_completed_directory_of_any_name(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "d*?[1]").mkdir()
    (work / "d*?[1]" / "inner").touch()

    with CompletionShell(name, tmp_path, work, env) as shell:
        directory = shell.tab("agm config cp d").rstrip()
        line = shell.tab(f"{directory}in")

    assert shell.words(line)[-1] == "d*?[1]/inner", line


@pytest.mark.parametrize("name", SHELLS)
def test_attached_value_starting_with_dash_is_completed(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(
        'record Branch\ninstance Complete[Branch]\n  def completions(prefix) = ["-draft"]\n'
        "program def main(@arg-named branch: Branch) -> unit = ()\n",
        encoding="utf-8",
    )
    with CompletionShell(name, tmp_path, work, env) as shell:
        line = shell.tab("agm exec p.agl --branch=-dr")
        assert shell.words(line)[-1] == "--branch=-draft", line


@pytest.mark.parametrize("name", SHELLS)
def test_a_program_value_spelled_like_an_exec_option_is_completed_after_a_separator(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(
        'record Branch\ninstance Complete[Branch]\n  def completions(prefix) = ["--warning"]\n'
        "program def main(@arg-named branch: Branch) -> unit = ()\n",
        encoding="utf-8",
    )
    with CompletionShell(name, tmp_path, work, env) as shell:
        line = shell.tab("agm exec -- p.agl --branch --war")
        assert shell.words(line) == ["agm", "exec", "--", "p.agl", "--branch", "--warning"], line


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param("[]", id="empty"),
        pytest.param('["different"]', id="no-match"),
        pytest.param('raise Abort(message = "no")', id="failed"),
    ],
)
def test_an_empty_program_completer_does_not_offer_files(
    name: str, body: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(
        "record Token\ninstance Complete[Token]\n"
        f"  def completions(prefix) -> array[text] = {body}\n"
        "program def main(@arg-named token: Token) -> unit = ()\n"
    )
    (work / "unrelated").touch()
    with CompletionShell(name, tmp_path, work, env) as shell:
        for separator in (" ", "="):
            typed = f"agm exec p.agl --token{separator}unrel"
            assert shell.tab(typed) == typed


@pytest.mark.parametrize("name", SHELLS)
def test_a_program_slot_with_no_completer_can_still_offer_files(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text("program def main(@arg-named token: text) -> unit = ()\n")
    (work / "unrelated").touch()
    with CompletionShell(name, tmp_path, work, env) as shell:
        line = shell.tab("agm exec p.agl --token unrel")
        assert shell.words(line)[-1] == "unrelated"


@pytest.mark.parametrize("name", SHELLS)
def test_registered_positional_after_separator(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    package = work / "tools"
    (package / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (package / "package.toml").write_text(
        '[package]\nname = "tools"\nversion = "1.0.0"\n'
        '[commands]\npick = { program = "tools/pick::main" }\n'
    )
    (package / MODULE_TREE_DIRNAME / "pick.agl").write_text(
        'record Branch\ninstance Complete[Branch]\n  def completions(prefix) = ["-draft"]\n'
        "program def main(@arg-pos branch: Branch) -> unit = ()\n"
    )
    install_directory(package, home=Path(env["HOME"]), env=env)
    (work / "unrelated").touch()
    with CompletionShell(name, tmp_path, work, env) as shell:
        line = shell.tab("agm pick -- -dr")
        assert shell.words(line) == ["agm", "pick", "--", "-draft"], line
        assert shell.tab("agm pick -- unrel") == "agm pick -- unrel"


def test_fish_runs_a_program_completer_once_per_request(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    fish = shutil.which("fish")
    if fish is None:
        pytest.skip("no fish")
    script, env = shell_setup("fish", tmp_path / "shell-home", env)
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


@pytest.mark.parametrize("typed", ['agm exec "--sandbox=nat', 'agm exec "--sandbox=nat"'])
def test_zsh_completes_quoted_attached_option(
    typed: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    with CompletionShell("zsh", tmp_path, work, env) as shell:
        line = shell.tab(typed)
        assert shell.words(line) == ["agm", "exec", "--sandbox=native"], line


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize("typed", ["agm go ", "agm go '", 'agm go "'])
def test_empty_positional_candidate_is_inserted_as_an_argument(
    name: str, typed: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    with CompletionShell(
        name, tmp_path, work, {**env, **offering([("", "")])}, OFFERING_AGM
    ) as shell:
        line = shell.tab(typed)
        assert shell.words(line) == ["agm", "go", ""], line


def test_bash_empty_attached_value_does_not_complete_files(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    program = tmp_path / "p.agl"
    program.write_text(
        'record Token\ninstance Complete[Token]\n  def completions(prefix) = [""]\n'
        "program def main(@arg-named token: Token) -> unit = ()\n",
        encoding="utf-8",
    )
    (work / "unrelated").touch()
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab(f"agm exec {program} --token=")
        assert shell.words(line) == ["agm", "exec", str(program), "--token="]


def test_bash_completion_does_not_insert_partial_quoting(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    typed = "agm config cp "
    for file in ("report*one", "report?two"):
        (work / file).touch()
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab(f"{typed}rep")
        assert shell.words(line)[-1] == "report"
        line = shell.tab(f"{typed}report", tabs=2)
        assert shell.words(line)[-1] == "report"
        assert b"one" in shell.output and b"two" in shell.output
        line = shell.tab(f"{typed}report*")
        assert shell.words(line)[-1] == "report*one"


def test_bash_completion_preserves_at_in_filename(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "user@example").touch()
    (work / "userexample").touch()
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab("agm config cp user@ex")
        assert shell.words(line)[-1] == "user@example", line


def test_bash_completion_uses_cursor_not_end_of_line(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab("agm exec p.agl --trace-file é: --mode al", suffix=" --out other")
    assert line == "agm exec p.agl --trace-file é: --mode alp --out other"


def test_bash_completion_inside_attached_value(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab("agm exec p.agl --mode=al", suffix="pha")
    assert line == "agm exec p.agl --mode=alpha"


def test_bash_completion_inside_quoted_value(
    tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    with CompletionShell("bash", tmp_path, work, env) as shell:
        line = shell.tab('agm exec p.agl --mode "alph', suffix='"')
    assert line == 'agm exec p.agl --mode "alpha"'


@pytest.mark.parametrize("name", SHELLS)
def test_hostile_candidates_and_help_of_a_program_are_only_text(
    name: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    items = [
        ("v0\\$(touch ran)", "help \\$(touch ran) `touch ran` \"' : \\"),
        ("v1\nnext", "$(touch ran)\n; touch ran"),
        ("v2$'touch ran'", "[/unbalanced] (y)"),
    ]

    with CompletionShell(name, tmp_path, work, {**env, **offering(items)}, OFFERING_AGM) as shell:
        for value, _help in items:
            line = shell.tab(f"agm go {value[:2]}")
            assert shell.words(line) == ["agm", "go", value], line
        shell.tab("agm go v", tabs=2)
        listing = shell.output

    assert b"(eval)" not in listing
    assert not (work / "ran").exists()


@pytest.mark.parametrize("name", SHELLS)
@pytest.mark.parametrize(
    ("typed", "completed"),
    [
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
        ("agm exec p.agl --maybe=su", "agm exec p.agl --maybe=subdir/"),
        ("agm exec p.agl --maybe su", "agm exec p.agl --maybe subdir/ "),
        ("agm exec p.agl --maybe=subdir/in", "agm exec p.agl --maybe=subdir/inner/"),
        ("agm config cp ~/ho", "agm config cp ~/homedir/ "),
        ("agm config cp su", "agm config cp subdir/ "),
        ("agm config cp x", "agm config cp x:y=z "),
    ],
)
def test_completes_the_word_at_the_cursor(
    name: str, typed: str, completed: str, tmp_path: Path, work: Path, env: dict[str, str]
) -> None:
    (work / "p.agl").write_text(_PROGRAM, encoding="utf-8")
    (work / "x:y=z").touch()
    (work / "subdir" / "inner").mkdir(parents=True)
    (Path(env["HOME"]) / "homedir").mkdir()

    with CompletionShell(name, tmp_path, work, env) as shell:
        # Bash appends a blank to offered directories, unlike zsh's directory group.
        if name == "bash" and "=" in typed.rsplit(" ", 1)[-1] and completed.endswith("/"):
            completed += " "
        assert shell.tab(typed) == completed
