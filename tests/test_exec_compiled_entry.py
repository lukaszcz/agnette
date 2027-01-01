"""Repeated ``agm exec`` runs of one file: a kept compilation is served only while it holds."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

from agnette.agl.entry_compilation import compile_entry
from agnette.agl.ir.validate import validate_ir
from agnette.agl.modules.roots import assemble_roots
from agnette.agm import cli
from agnette.stdlib_locator import shipped_stdlib_root
from tests._agl_helpers import agl_roots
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


def test_a_module_replaced_by_a_link_to_an_equal_file_takes_effect(
    tree: Callable[[dict[str, str]], Path],
) -> None:
    helper = 'def note() -> path = resource("note.txt")\n'
    root = tree(
        {
            "main.agl": "import helper\n\nprogram def main() -> unit = print helper::note()\n",
            "helper.agl": helper,
            "note.txt": "note",
            "elsewhere/helper.agl": helper,
            "elsewhere/note.txt": "note",
        }
    ).resolve()
    for _ in range(2):
        assert _output("main.agl") == f"{root / 'note.txt'}\n"

    (root / "helper.agl").unlink()
    (root / "helper.agl").symlink_to(root / "elsewhere" / "helper.agl")

    for _ in range(2):
        assert _output("main.agl") == f"{root / 'elsewhere' / 'note.txt'}\n"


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
        source = entry.read_text(encoding="utf-8")
        return len(compile_entry(source, entry_path=entry, roots=roots).diagnostics)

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


_REACHING = """\
import std/text

trait Loud[T]
  def loud(x: T) -> text
  def twice(x: T) -> text = loud(x) ++ loud(x)

record Cat
  name: text = "Tom"

instance Loud[Cat]
  def loud(x: Cat) -> text = shout(x.name)

def shout(t: text) -> text = t ++ "!"

def unused(t: text) -> text = only-from-unused(t)

def only-from-unused(t: text) -> text = t

def apply(f: text -> text, t: text) -> text = f(t)

def suffix(t: text, end: text = ending()) -> text = t ++ end

def ending() -> text = "?"

program def main() -> unit =
  print twice(Cat())
  print apply(shout, "a")
  print suffix("b")
"""


def test_a_compiled_entry_holds_just_the_functions_its_programs_reach(tmp_path: Path) -> None:
    path = tmp_path / "main.agl"
    path.write_text(_REACHING, encoding="utf-8")
    roots = agl_roots(tmp_path)

    entry = compile_entry(_REACHING, entry_path=path, roots=roots)

    assert not entry.diagnostics
    assert entry.linked is not None
    program = entry.linked.executable
    validate_ir(program)
    names = {
        program.symbols[each.function_symbol].public_name for each in program.functions.values()
    }
    assert {"main", "shout", "suffix", "ending"} <= names
    assert not {"unused", "only-from-unused"} & names
    for _ in range(2):
        assert _output(str(path)) == "Tom!Tom!\na!\nb?\n"
