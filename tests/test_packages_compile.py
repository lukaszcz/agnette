"""Packages compile when they are installed, archived, or checked."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.cli as cli
from agnette.packages.archive import write_archive
from tests._package_helpers import write_tree

_TYPE_ERROR = 'program def main() -> unit = ()\ndef count() -> int = "text"\n'
_INEXHAUSTIVE = "def pick(flag: bool) -> int =\n  case flag of\n    | true => 1\n"
# Moving `return` into the member's closure is refused only when the call is lowered.
_DEFERRED_RETURN = """\
trait Input[A]
  def read(x: A) -> int
trait Run[A]
  def run{Input[A]}(x: A) -> int
def passthrough[A]{given: Input[A]}() -> Input[A] = given
def read-with[A]{Input[A]}(x: A) -> int = read(x)
def fallback() -> Run[int] = Run(run = fn(x) => 40)
def build(skip: bool) -> Run[int] =
  Run::[int](run = read-with::{if skip => return fallback() else => passthrough::[int]()})
"""

_FAILURES = pytest.mark.parametrize(
    ("source", "location"),
    [
        pytest.param(_TYPE_ERROR, "main.agl:2:", id="type"),
        pytest.param(_INEXHAUSTIVE, "main.agl:2:", id="match"),
        pytest.param(_DEFERRED_RETURN, "main.agl:9:", id="lowering"),
    ],
)


def _package(root: Path, name: str, source: str, dependencies: str = "") -> Path:
    """Write package *name* at *root*, with its one module and dependency table, and return it."""
    write_tree(
        root,
        {
            "package.toml": f'[package]\nname = "{name}"\nversion = "1.0.0"\n'
            f"\n[dependencies]\n{dependencies}",
            "src/main.agl": source,
        },
    )
    return root


def _pkg(*args: str) -> Result:
    return CliRunner().invoke(get_command(cli.app), ["pkg", *args])


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The package store of an empty home, which every command here uses."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home" / ".agm" / "packages"


def _assert_nothing_installed(store: Path) -> None:
    """Neither an activation nor a package tree, complete or staged, was left in *store*."""
    assert _pkg("list").stdout == ""
    assert not list(store.rglob("*.agl"))
    assert not list(store.rglob("package.toml"))


@_FAILURES
@pytest.mark.parametrize("form", ["directory", "editable", "archive", "dry-run", "dry-run archive"])
def test_install_refuses_a_package_that_does_not_compile(
    tmp_path: Path, installed: Path, source: str, location: str, form: str
) -> None:
    root = _package(tmp_path / "broken", "alpha", source)
    archive = tmp_path / "alpha.agmpkg"
    write_archive(root, archive)
    arguments = {
        "directory": [str(root)],
        "editable": ["--editable", str(root)],
        "archive": [str(archive)],
        "dry-run": ["--dry-run", str(root)],
        "dry-run archive": ["--dry-run", str(archive)],
    }[form]

    result = _pkg("install", *arguments)

    assert result.exit_code == 1
    assert location in result.stderr
    _assert_nothing_installed(installed)


@_FAILURES
def test_install_refuses_a_dependency_that_does_not_compile(
    tmp_path: Path, installed: Path, source: str, location: str
) -> None:
    _package(tmp_path / "dependency", "bravo", source)
    root = _package(
        tmp_path / "root",
        "alpha",
        "program def main() -> unit = ()\n",
        'bravo = { version = "1", path = "../dependency" }\n',
    )

    result = _pkg("install", str(root))

    assert result.exit_code == 1
    assert location in result.stderr
    _assert_nothing_installed(installed)


@_FAILURES
def test_failed_reinstall_keeps_the_installed_package(
    tmp_path: Path, installed: Path, source: str, location: str
) -> None:
    root = _package(
        tmp_path / "alpha", "alpha", '@command("greet")\nprogram def main() -> unit = print("hi")\n'
    )
    assert _pkg("install", str(root)).exit_code == 0
    (root / "src" / "main.agl").write_text(source, encoding="utf-8")

    result = _pkg("install", "--reinstall", str(root))

    assert result.exit_code == 1
    assert location in result.stderr
    assert CliRunner().invoke(get_command(cli.app), ["greet"]).stdout == "hi\n"


@_FAILURES
def test_create_refuses_a_package_that_does_not_compile(
    tmp_path: Path, installed: Path, source: str, location: str
) -> None:
    root = _package(tmp_path / "broken", "alpha", source)
    archive = tmp_path / "alpha.agmpkg"

    result = _pkg("create", "-o", str(archive), str(root))

    assert result.exit_code == 1
    assert location in result.stderr
    assert not archive.exists()


@_FAILURES
def test_check_refuses_a_package_without_tests_that_does_not_compile(
    tmp_path: Path, installed: Path, source: str, location: str
) -> None:
    result = _pkg("check", str(_package(tmp_path / "broken", "alpha", source)))

    assert result.exit_code == 1
    assert location in result.stderr


def test_a_denied_warning_does_not_fail_an_install(tmp_path: Path, installed: Path) -> None:
    write_tree(tmp_path / "home", {".agm/config.toml": '[warnings]\ntab-indentation = "deny"\n'})
    root = _package(
        tmp_path / "warned",
        "alpha",
        "def count() -> int =\n\t1\n",
    )

    result = _pkg("install", str(root))

    assert result.exit_code == 0, result.stderr
    assert "alpha 1.0.0" in _pkg("list").stdout


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_archive_with_resources_installs(tmp_path: Path, installed: Path, dry_run: bool) -> None:
    root = _package(
        tmp_path / "alpha",
        "alpha",
        'def data() -> path = resource("data/table.txt")\n'
        'def directory() -> path = resource("data")\ndef base() -> path = resource-dir()\n',
    )
    write_tree(root, {"data/table.txt": "rows"})
    archive = tmp_path / "alpha.agmpkg"
    assert _pkg("create", "-o", str(archive), str(root)).exit_code == 0

    result = _pkg("install", *(["--dry-run"] if dry_run else []), str(archive))

    assert result.exit_code == 0, result.stderr
