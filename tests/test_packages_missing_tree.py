"""A selected package whose store tree is gone can be uninstalled or installed again.

Deleting a selected version's directory from the store must not strand the
selection: uninstall drops it with a warning, an install of that package
re-creates the tree, and anything else that needs the tree names both remedies.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from semver import Version
from typer.main import get_command

import agnette.agm.cli as cli
from agnette.packages.activation import load_activation_index, missing_tree_error
from agnette.packages.archive import write_archive
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.record import verify_record
from agnette.packages.store import global_store, project_store
from tests._package_helpers import install_directory


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)


def _invoke(argv: list[str]) -> Result:
    return CliRunner().invoke(get_command(cli.app), argv, prog_name="agm", catch_exceptions=False)


def _source(tmp_path: Path, name: str) -> Path:
    root = tmp_path / "sources" / name
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (root / "package.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "1.0.0"\n\n'
        f'[commands]\n{name}-run = {{ program = "{name}/main::main" }}\n',
        encoding="utf-8",
    )
    return root


def _tree(tmp_path: Path, name: str) -> Path:
    return tmp_path / "home" / ".agm" / "packages" / name / "1.0.0"


def _selected(tmp_path: Path) -> dict[str, str]:
    index = load_activation_index(global_store(home=tmp_path / "home"))
    return {name: str(active.version) for name, active in index.packages.items()}


def _installed_then_deleted(tmp_path: Path) -> Path:
    """Install alpha 1.0.0, delete its store tree, and return its source."""
    source = _source(tmp_path, "alpha")
    install_directory(source, home=tmp_path / "home", env={})
    shutil.rmtree(_tree(tmp_path, "alpha"))
    return source


@pytest.mark.parametrize("target", ["alpha", "alpha@1.0.0"])
def test_uninstall_drops_the_selection_with_a_warning(tmp_path: Path, target: str) -> None:
    _installed_then_deleted(tmp_path)
    provenance = tmp_path / "home" / ".agm" / "packages" / "alpha" / ".provenance" / "1.0.0.toml"
    assert provenance.is_file()

    result = _invoke(["pkg", "uninstall", target])

    assert result.exit_code == 0
    assert result.stderr.startswith("warning: ")
    assert _selected(tmp_path) == {}
    assert not provenance.exists()
    assert _invoke(["pkg", "list"]).exit_code == 0


def test_dry_run_uninstall_warns_and_keeps_the_selection(tmp_path: Path) -> None:
    _installed_then_deleted(tmp_path)

    result = _invoke(["pkg", "uninstall", "--dry-run", "alpha"])

    assert result.exit_code == 0
    assert result.stderr.startswith("warning: ")
    assert _selected(tmp_path) == {"alpha": "1.0.0"}


def test_uninstall_still_refuses_a_present_tree_that_fails_its_record(tmp_path: Path) -> None:
    install_directory(_source(tmp_path, "alpha"), home=tmp_path / "home", env={})
    (_tree(tmp_path, "alpha") / MODULE_TREE_DIRNAME / "extra.agl").write_text(
        "()\n", encoding="utf-8"
    )

    result = _invoke(["pkg", "uninstall", "alpha"])

    assert result.exit_code == 1
    assert not result.stderr.startswith("warning: ")


@pytest.mark.parametrize("reinstall", [False, True], ids=["install", "reinstall"])
@pytest.mark.parametrize("from_archive", [False, True], ids=["directory", "archive"])
def test_install_recreates_the_missing_tree(
    tmp_path: Path, reinstall: bool, from_archive: bool
) -> None:
    source = _installed_then_deleted(tmp_path)
    if from_archive:
        archive = tmp_path / "alpha.agmpkg"
        write_archive(source, archive)
        source = archive

    result = _invoke(["pkg", "install", *(["--reinstall"] if reinstall else []), str(source)])

    assert result.exit_code == 0, result.stderr
    verify_record(_tree(tmp_path, "alpha"))
    assert _selected(tmp_path) == {"alpha": "1.0.0"}
    index = load_activation_index(global_store(home=tmp_path / "home"))
    assert index.commands["alpha-run"].package == "alpha"
    assert _invoke(["pkg", "list"]).exit_code == 0


@pytest.mark.parametrize("argv", [["pkg", "install"], ["pkg", "sync"], ["pkg", "list"]])
def test_other_operations_name_both_remedies(tmp_path: Path, argv: list[str]) -> None:
    _installed_then_deleted(tmp_path)
    if argv == ["pkg", "install"]:
        argv = [*argv, str(_source(tmp_path, "bravo"))]

    result = _invoke(argv)

    assert result.exit_code == 1
    assert "agm pkg install" in result.stderr
    assert "agm pkg uninstall alpha" in result.stderr
    assert not _tree(tmp_path, "bravo").exists()
    assert _selected(tmp_path) == {"alpha": "1.0.0"}


def test_a_project_selection_names_the_project_remedies(tmp_path: Path) -> None:
    message = str(missing_tree_error(project_store(tmp_path), "alpha", Version.parse("1.0.0")))

    assert "agm pkg install --project" in message
    assert "agm pkg uninstall --project alpha" in message


def test_a_linked_store_tree_is_not_taken_for_a_missing_one(tmp_path: Path) -> None:
    install_directory(_source(tmp_path, "alpha"), home=tmp_path / "home", env={})
    tree = _tree(tmp_path, "alpha")
    moved = tmp_path / "moved"
    tree.rename(moved)
    tree.symlink_to(moved, target_is_directory=True)

    result = _invoke(["pkg", "install", str(_source(tmp_path, "bravo"))])

    assert result.exit_code == 1
    assert "agm pkg uninstall alpha" not in result.stderr
    assert _selected(tmp_path) == {"alpha": "1.0.0"}
