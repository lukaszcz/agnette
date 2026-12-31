"""Repeated ``agm exec`` runs of one file: a kept compilation is served only while it holds."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

from agnette.agl.entry_compilation import compile_entry_file
from agnette.agl.modules.roots import RootSet, assemble_roots
from agnette.agm import cli
from agnette.stdlib_locator import shipped_stdlib_root
from tests._package_helpers import package_info, write_tree


def _exec(*argv: str) -> Result:
    return CliRunner().invoke(get_command(cli.app), ["exec", *argv], prog_name="agm")


def _output(*argv: str) -> str:
    result = _exec(*argv)
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.fixture()
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, str]], Path]:
    """A writer of files below the current directory, which it returns."""
    monkeypatch.chdir(tmp_path)

    def write(files: dict[str, str]) -> Path:
        write_tree(tmp_path, files)
        return tmp_path

    return write


_GREETER = {
    "main.agl": "import helper\n\nprogram def main() -> unit = print helper::greeting\n",
    "helper.agl": 'let greeting: text = "hello"\n',
}


def test_every_program_of_a_file_runs_repeatedly(tree: Callable[[dict[str, str]], Path]) -> None:
    tree(
        {
            "main.agl": "program def one(count: int = 1) -> unit = print count\n\n"
            'program def two() -> unit = print "two"\n'
        }
    )

    for _ in range(2):
        assert _output("main.agl", "-p", "one", "--count", "3") == "3\n"
        assert _output("main.agl", "-p", "two") == "two\n"


@pytest.mark.parametrize("edited", ["main.agl", "helper.agl"])
def test_an_edited_module_takes_effect(tree: Callable[[dict[str, str]], Path], edited: str) -> None:
    root = tree(_GREETER)
    assert _output("main.agl") == "hello\n"

    text = _GREETER[edited]
    replaced = text.replace("helper::greeting", '"bye"').replace('"hello"', '"bye"')
    (root / edited).write_text(replaced, encoding="utf-8")

    assert _output("main.agl") == "bye\n"


def test_a_removed_module_is_reported(tree: Callable[[dict[str, str]], Path]) -> None:
    root = tree(_GREETER)
    assert _output("main.agl") == "hello\n"

    (root / "helper.agl").unlink()

    assert _exec("main.agl").exit_code == 1


def test_a_new_file_that_makes_an_import_ambiguous_is_reported(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    tree({**_GREETER, "other/unrelated.agl": "let x: int = 1\n"})
    assert _output("-I", "other", "main.agl") == "hello\n"

    tree({"other/helper.agl": _GREETER["helper.agl"]})

    assert _exec("-I", "other", "main.agl").exit_code == 1
    assert _output("main.agl") == "hello\n"


def test_a_new_module_of_an_imported_directory_is_compiled(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    tree(
        {
            "main.agl": "import parts/*\n\nprogram def main() -> unit = print parts/a::name\n",
            "parts/a.agl": 'let name: text = "a"\n',
        }
    )
    assert _output("main.agl") == "a\n"
    assert _output("main.agl") == "a\n"

    tree({"parts/b.agl": 'let name: int = "b"\n'})

    assert _exec("main.agl").exit_code == 1


def test_a_companion_is_read_on_every_run(tree: Callable[[dict[str, str]], Path]) -> None:
    root = tree(
        {
            "main.agl": "extern def answer() -> int\n\n"
            "program def main() -> unit = print answer()\n",
            "main.py": "def answer():\n    return 1\n",
        }
    )
    assert _output("main.agl") == "1\n"

    tree({"main.py": "def answer():\n    return 20\n"})
    assert _output("main.agl") == "20\n"

    (root / "main.py").unlink()
    assert _exec("main.agl").exit_code == 1


def test_a_removed_resource_is_reported(tree: Callable[[dict[str, str]], Path]) -> None:
    root = tree(
        {
            "main.agl": 'program def main() -> unit = print resource("note.txt")\n',
            "note.txt": "note",
        }
    )
    for _ in range(2):
        assert _output("main.agl") == f"{(root / 'note.txt').resolve()}\n"

    (root / "note.txt").unlink()

    for _ in range(2):
        assert _exec("main.agl").exit_code == 1


def test_a_dependency_dropped_from_the_manifest_is_reported(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    manifest = '[package]\nname = "app"\nversion = "1.0.0"\n'
    root = tree(
        {
            "app/package.toml": manifest + '\n[dependencies]\ntools = "1.0"\n',
            "app/src/main.agl": "import tools/text\n\n"
            "program def main() -> unit = print tools/text::name\n",
            "tools/package.toml": '[package]\nname = "tools"\nversion = "1.0.0"\n',
            "tools/src/text.agl": 'let name: text = "tools"\n',
        }
    )
    entry = root / "app" / "src" / "main.agl"

    def errors() -> int:
        roots = assemble_roots(
            invocation_root=None,
            stdlib_root=shipped_stdlib_root(),
            lib_root=None,
            configured=(),
            cli=(),
            cwd=root,
            package_roots=(package_info(root / "app"), package_info(root / "tools")),
        )
        return len(compile_entry_file(entry, roots))

    assert errors() == 0
    assert errors() == 0

    tree({"app/package.toml": manifest})

    assert errors() == 1


def test_warnings_are_repeated_and_follow_the_policy(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    tree({"main.agl": "program def main() -> unit =\n\tprint 1\n"})

    first = _exec("main.agl")
    second = _exec("main.agl")

    assert "tab-indentation" in first.stderr
    assert (first.exit_code, first.stderr) == (second.exit_code, second.stderr) == (0, first.stderr)
    for _ in range(2):
        assert _exec("--warning", "tab-indentation=deny", "main.agl").exit_code == 1
        assert _exec("--warning", "tab-indentation=allow", "main.agl").stderr == ""


def test_a_program_without_the_standard_library_runs_repeatedly(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    tree({"main.agl": "program def main() -> unit = ()\n"})

    for _ in range(2):
        assert _output("--no-stdlib", "main.agl") == ""


def test_an_entry_compiled_ahead_of_its_first_run(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    root = tree({"good.agl": _GREETER["main.agl"], "bad.agl": 'let x: int = "text"\n', **_GREETER})
    roots = RootSet(
        roots=frozenset({root.resolve()}), stdlib_roots=frozenset({shipped_stdlib_root().resolve()})
    )

    assert compile_entry_file(root / "good.agl", roots) == ()
    assert compile_entry_file(root / "bad.agl", roots) != ()
    assert _output("good.agl") == "hello\n"
