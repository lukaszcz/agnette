"""Package commands report an unreadable source path instead of crashing.

``agm pkg check``, ``agm pkg create``, and ``agm pkg install`` all take a
package directory from the user, so all three must survive a path the operating
system refuses to read. ``check`` also reads the store's activation state.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import agnette.agm.commands.pkg.check as check_command
import agnette.agm.commands.pkg.create as create_command
import agnette.agm.commands.pkg.install as install_command
from agnette.agm.cli_support.args import PkgCheckArgs, PkgCreateArgs, PkgInstallArgs
from agnette.config.context import ConfigContext
from agnette.packages.layout import MODULE_TREE_DIRNAME


def _unreadable_source(tmp_path: Path) -> Path:
    """Return a path no user can read, whatever privileges the test runner has.

    The final component exceeds the filesystem's name limit, so every access
    fails with an ``OSError`` — unlike a permission bit, which the root user
    would simply ignore.
    """
    return tmp_path / ("x" * 300)


def _use_temp_home(monkeypatch: pytest.MonkeyPatch, module: object, tmp_path: Path) -> None:
    """Point one package command's config context at a private temporary home."""
    monkeypatch.setattr(
        module,
        "current_config_context",
        lambda: ConfigContext(home=tmp_path / "home", proj_dir=None, cwd=tmp_path),
    )


def test_check_reports_an_unreadable_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_temp_home(monkeypatch, check_command, tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        check_command.run(PkgCheckArgs(directory=str(_unreadable_source(tmp_path))))

    assert exc_info.value.code == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_create_reports_an_unreadable_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_temp_home(monkeypatch, create_command, tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        create_command.run(PkgCreateArgs(directory=str(_unreadable_source(tmp_path)), output=None))

    assert exc_info.value.code == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_install_reports_an_unreadable_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_temp_home(monkeypatch, install_command, tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        install_command.run(
            PkgInstallArgs(source=str(_unreadable_source(tmp_path)), editable=False, shadow=False)
        )

    assert exc_info.value.code == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_check_reports_an_unreadable_activation_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Resolving the checked package's Python overlay reads the activation index."""
    home = tmp_path / "home"
    monkeypatch.setenv("AGM_HOME", str(home / ".agm"))
    _use_temp_home(monkeypatch, check_command, tmp_path)
    index = home / ".agm" / "packages" / "index.toml"
    index.parent.mkdir(parents=True)
    index.write_text("packages = 1\n", encoding="utf-8")
    root = tmp_path / "source"
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )

    with pytest.raises(SystemExit) as exc_info:
        check_command.run(PkgCheckArgs(directory=str(root)))

    assert exc_info.value.code == 1
    error = capsys.readouterr().err
    assert error.startswith("error: ")
    assert str(index) in error
