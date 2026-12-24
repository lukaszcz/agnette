"""Syncing active packages' Python requirements into AgM's interpreter environment."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import semver

from agnette.core import dry_run, process
from agnette.packages.activation import load_activation_index, resolve_indexed_packages
from agnette.packages.archive import write_archive
from agnette.packages.errors import PackageInstallError
from agnette.packages.install import (
    install_archive_with_plan,
    install_directory_with_plan,
    sync_active_python_dependencies,
    uninstall_package,
)
from agnette.packages.python_deps import python_dependencies, sync_python_dependencies
from agnette.packages.store import (
    StoreLayers,
    global_store,
    installed_packages,
    project_store,
)
from tests._package_helpers import (
    InstalledPackageSnapshot,
    PythonInstaller,
    global_layers,
    install_archive,
    install_directory,
    replace_rollback_payload,
    write_python_package,
    write_rollback_package,
)

# ``packaging`` is an AgM runtime dependency, so it is always installed; the
# ``agm-test-absent-*`` distributions never are.
_PRESENT = "packaging>=1"
_ABSENT_A = "agm-test-absent-a>=1"
_ABSENT_B = "agm-test-absent-b"
_SHARED = "agm-test-absent-shared>=2"


def test_required_dependencies_are_the_union_over_store_and_editable_packages(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "zulu", "zulu", _ABSENT_A, _SHARED), home=home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _SHARED, _ABSENT_B),
        home=home,
        env={},
        editable=True,
    )

    index = load_activation_index(global_store(home=home, env={}))

    assert python_dependencies(
        resolve_indexed_packages(global_store(home=home, env={}), index)
    ) == (
        _SHARED,
        _ABSENT_B,
        _ABSENT_A,
    )


def test_an_unsatisfied_requirement_installs_the_whole_union_jointly(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _PRESENT, _ABSENT_A),
        home=python_installer.home,
        env={},
    )

    assert python_installer.specs == [[_PRESENT, _ABSENT_A]]


def test_opposing_requirements_reach_the_installer_together(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _PRESENT), home=home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "bravo", "bravo", "packaging<1"), home=home, env={}
    )

    assert python_installer.specs == [[_PRESENT, "packaging<1"]]


def test_install_syncs_every_active_package_requirement(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), home=home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "bravo", "bravo", _ABSENT_B),
        home=home,
        env={},
        editable=True,
    )

    assert python_installer.specs == [[_ABSENT_A], [_ABSENT_A, _ABSENT_B]]


def test_install_without_unsatisfied_requirements_runs_no_installer(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha"), home=python_installer.home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "bravo", "bravo", _PRESENT),
        home=python_installer.home,
        env={},
    )

    assert python_installer.runs == []


def test_install_syncs_before_publishing_the_activation(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), home=home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "bravo", "bravo", _ABSENT_B), home=home, env={}
    )

    assert python_installer.active_during_run == [set(), {"alpha"}]
    assert set(load_activation_index(global_store(home=home, env={})).packages) == {
        "alpha",
        "bravo",
    }


@pytest.mark.parametrize("editable", [False, True])
def test_failed_python_install_rolls_the_store_back(
    tmp_path: Path, python_installer: PythonInstaller, editable: bool
) -> None:
    home = python_installer.home
    install_directory(write_python_package(tmp_path / "alpha", "alpha"), home=home, env={})
    before_index = load_activation_index(global_store(home=home, env={}))
    before_store = installed_packages(global_store(home=home, env={}))
    python_installer.returncode = 1

    with pytest.raises(PackageInstallError):
        install_directory(
            write_python_package(tmp_path / "bravo", "bravo", _ABSENT_B),
            home=home,
            env={},
            editable=editable,
        )

    assert python_installer.specs == [[_ABSENT_B]]
    assert load_activation_index(global_store(home=home, env={})) == before_index
    assert installed_packages(global_store(home=home, env={})) == before_store
    assert not global_store(home=home, env={}).package_path("bravo", semver.Version(1)).exists()


@pytest.mark.parametrize("archive_source", [False, True], ids=["directory", "archive"])
def test_failed_external_python_installer_restores_a_replaced_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_source: bool
) -> None:
    home = tmp_path / "home"
    source = write_rollback_package(tmp_path / "alpha", _PRESENT)
    installed = install_directory(source, home=home, env={})
    previous = InstalledPackageSnapshot.capture(installed, home=home)
    manifest = source / "package.toml"
    manifest.write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\ndescription = "replacement"\n'
        f'\n[python]\ndependencies = ["{_PRESENT}", "{_ABSENT_B}"]\n'
        '\n[commands]\nreplacement = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    replace_rollback_payload(source)
    if archive_source:
        archive = tmp_path / "replacement.agmpkg"
        write_archive(source, archive)

    # Execute a failing installer binary, never the real environment's installer.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installer = bin_dir / "uv"
    log = tmp_path / "installer.json"
    installer.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\nfrom pathlib import Path\n"
        f"root = Path({str(installed.root)!r})\n"
        "observed = {'args': sys.argv[1:], "
        "'manifest': (root / 'package.toml').read_text(), "
        "'resource': (root / 'payload.txt').read_text(), "
        f"'index': Path({str(previous.index_path)!r}).read_text()}}\n"
        f"Path({str(log)!r}).write_text(json.dumps(observed))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    installer.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(PackageInstallError):
        if archive_source:
            install_archive_with_plan(global_layers(home, {}), archive, reinstall=True)
        else:
            install_directory_with_plan(global_layers(home, {}), source, reinstall=True)

    observed = json.loads(log.read_text(encoding="utf-8"))
    assert observed["args"] == ["pip", "install", "--python", sys.executable, _PRESENT, _ABSENT_B]
    assert _ABSENT_B in observed["manifest"]
    assert "replacement" in observed["manifest"]
    assert observed["resource"] == "replacement resource"
    assert observed["index"].encode() == previous.index_bytes
    monkeypatch.chdir(tmp_path)
    previous.assert_restored()


def test_interrupted_python_install_rolls_the_store_back(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(write_python_package(tmp_path / "alpha", "alpha"), home=home, env={})
    before_index = load_activation_index(global_store(home=home, env={}))
    python_installer.interrupt = True

    with pytest.raises(KeyboardInterrupt):
        install_directory(
            write_python_package(tmp_path / "bravo", "bravo", _ABSENT_B), home=home, env={}
        )

    assert load_activation_index(global_store(home=home, env={})) == before_index
    assert not global_store(home=home, env={}).package_path("bravo", semver.Version(1)).exists()


def test_unstartable_installer_fails_the_install(
    tmp_path: Path, python_installer: PythonInstaller, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unstartable(cmd: list[str], **_kwargs: object) -> int:
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(process, "run_foreground", unstartable)

    with pytest.raises(PackageInstallError):
        install_directory(
            write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A),
            home=python_installer.home,
            env={},
        )

    assert load_activation_index(global_store(home=python_installer.home, env={})).packages == {}


def test_dry_run_install_reports_the_requirements_without_installing(
    tmp_path: Path, python_installer: PythonInstaller, capsys: pytest.CaptureFixture[str]
) -> None:
    source = write_python_package(tmp_path / "alpha", "alpha", _PRESENT, _ABSENT_A)
    dry_run.set_enabled(True)

    install_directory(source, home=python_installer.home, env={})

    out = capsys.readouterr().out
    assert _ABSENT_A in out
    assert _PRESENT in out
    assert python_installer.runs == []
    assert not (python_installer.home / ".agm").exists()


def test_dry_run_archive_install_reports_the_requirements_without_installing(
    tmp_path: Path, python_installer: PythonInstaller, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = tmp_path / "alpha.agmpkg"
    write_archive(write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), archive)
    capsys.readouterr()
    dry_run.set_enabled(True)

    install_archive(archive, home=python_installer.home, env={})

    assert _ABSENT_A in capsys.readouterr().out
    assert python_installer.runs == []
    assert not (python_installer.home / ".agm").exists()


def test_archive_install_syncs_the_archived_requirements(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    archive = tmp_path / "alpha.agmpkg"
    write_archive(write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), archive)

    install_archive(archive, home=python_installer.home, env={})

    assert python_installer.specs == [[_ABSENT_A]]
    assert (
        "alpha" in load_activation_index(global_store(home=python_installer.home, env={})).packages
    )


def test_failed_python_install_rolls_an_archive_install_back(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    archive = tmp_path / "alpha.agmpkg"
    write_archive(write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), archive)
    python_installer.returncode = 1

    with pytest.raises(PackageInstallError):
        install_archive(archive, home=python_installer.home, env={})

    assert load_activation_index(global_store(home=python_installer.home, env={})).packages == {}
    assert (
        not global_store(home=python_installer.home, env={})
        .package_path("alpha", semver.Version(1))
        .exists()
    )


def test_uninstall_leaves_python_packages_alone(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A), home=home, env={}
    )
    python_installer.runs.clear()

    uninstall_package(global_layers(home, {}), "alpha")

    assert python_installer.runs == []


def test_sync_installs_the_whole_union_and_reports_the_unsatisfied(
    python_installer: PythonInstaller,
) -> None:
    assert sync_python_dependencies((_PRESENT, _ABSENT_A)) == (_ABSENT_A,)
    assert python_installer.specs == [[_PRESENT, _ABSENT_A]]


def test_sync_of_satisfied_requirements_runs_no_installer(
    python_installer: PythonInstaller,
) -> None:
    assert sync_python_dependencies((_PRESENT,)) == ()
    assert python_installer.runs == []


def test_active_sync_installs_the_whole_active_union_and_reports_the_unsatisfied(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    install_directory(
        write_python_package(tmp_path / "alpha", "alpha", _PRESENT, _ABSENT_A), home=home, env={}
    )
    install_directory(
        write_python_package(tmp_path / "bravo", "bravo", _ABSENT_B),
        home=home,
        env={},
        editable=True,
    )
    python_installer.runs.clear()

    assert sync_active_python_dependencies(global_store(home=home, env={})) == (
        _ABSENT_A,
        _ABSENT_B,
    )
    assert python_installer.specs == [[_PRESENT, _ABSENT_A, _ABSENT_B]]


def _install_two_alphas(tmp_path: Path, home: Path) -> None:
    """Install alpha 1.0.0 (requiring A), then alpha 2.0.0 (requiring B) as the active one."""
    install_directory(write_python_package(tmp_path / "one", "alpha", _ABSENT_A), home=home, env={})
    two = write_python_package(tmp_path / "two", "alpha", _ABSENT_B)
    manifest = two / "package.toml"
    manifest.write_text(manifest.read_text().replace("1.0.0", "2.0.0"), encoding="utf-8")
    install_directory(two, home=home, env={})


def test_active_sync_adds_the_requirements_of_a_home_pinned_version(
    tmp_path: Path, python_installer: PythonInstaller, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = python_installer.home
    monkeypatch.setenv("AGM_HOME", str(home / ".agm"))
    _install_two_alphas(tmp_path, home)
    (home / ".agm" / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
    python_installer.runs.clear()

    assert sync_active_python_dependencies(global_store(home=home, env={})) == (
        _ABSENT_B,
        _ABSENT_A,
    )
    assert python_installer.specs == [[_ABSENT_B, _ABSENT_A]]


def test_active_sync_inside_a_project_covers_a_home_pin_to_a_version_both_stores_hold(
    tmp_path: Path, python_installer: PythonInstaller, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = python_installer.home
    monkeypatch.setenv("AGM_HOME", str(home / ".agm"))
    _install_two_alphas(tmp_path, home)
    project = tmp_path / "project"
    project.mkdir()
    own = write_python_package(tmp_path / "own", "alpha", "agm-test-absent-c")
    install_directory_with_plan(
        StoreLayers(global_store(home=home, env={}), project_store(project)), own
    )
    (home / ".agm" / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
    monkeypatch.setenv("PROJ_DIR", str(project))
    monkeypatch.chdir(project)
    python_installer.runs.clear()

    assert sync_active_python_dependencies(global_store(home=home, env={})) == (
        _ABSENT_B,
        _ABSENT_A,
    )


def test_active_sync_covers_a_pin_of_the_install_prefix_layer(
    tmp_path: Path,
    python_installer: PythonInstaller,
    monkeypatch: pytest.MonkeyPatch,
    installed_agm_prefix: Callable[[Path], None],
) -> None:
    home = python_installer.home
    monkeypatch.setenv("AGM_HOME", str(home / ".agm"))
    _install_two_alphas(tmp_path, home)
    prefix = tmp_path / "prefix"
    (prefix / ".agm").mkdir(parents=True)
    (prefix / ".agm" / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
    installed_agm_prefix(prefix)
    python_installer.runs.clear()

    assert sync_active_python_dependencies(global_store(home=home, env={})) == (
        _ABSENT_B,
        _ABSENT_A,
    )


def test_active_sync_ignores_pins_of_the_project_and_invocation_directory_layers(
    tmp_path: Path, python_installer: PythonInstaller, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = python_installer.home
    monkeypatch.setenv("AGM_HOME", str(home / ".agm"))
    _install_two_alphas(tmp_path, home)
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nalpha = "1.0.0"\n', encoding="utf-8"
    )
    (project / ".agm").mkdir()
    (project / ".agm" / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
    monkeypatch.setenv("PROJ_DIR", str(project))
    monkeypatch.chdir(project)
    python_installer.runs.clear()

    assert sync_active_python_dependencies(global_store(home=home, env={})) == (_ABSENT_B,)
    assert python_installer.specs == [[_ABSENT_B]]


def test_active_sync_of_an_unreadable_activation_index_is_a_package_install_error(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    store = global_store(home=python_installer.home, env={})
    store.root.mkdir(parents=True)
    store.index_path.write_text("[packages\n", encoding="utf-8")

    with pytest.raises(PackageInstallError):
        sync_active_python_dependencies(store)


def test_active_sync_of_an_unresolvable_activation_is_a_package_install_error(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home
    source = write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A)
    install_directory(source, home=home, env={}, editable=True)
    python_installer.runs.clear()
    (source / "package.toml").unlink()

    with pytest.raises(PackageInstallError):
        sync_active_python_dependencies(global_store(home=home, env={}))
    assert python_installer.runs == []


_TEST_ONLY = "agm-test-absent-test-only"


def _install_test_requiring(tmp_path: Path, home: Path, *, editable: bool) -> None:
    source = write_python_package(tmp_path / "alpha", "alpha", _ABSENT_A, test_specs=(_TEST_ONLY,))
    install_directory(source, home=home, env={}, editable=editable)


def test_editable_install_and_sync_install_test_requirements(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home

    _install_test_requiring(tmp_path, home, editable=True)

    assert python_installer.specs == [[_ABSENT_A, _TEST_ONLY]]
    python_installer.runs.clear()
    assert sync_active_python_dependencies(global_store(home=home, env={})) == (
        _ABSENT_A,
        _TEST_ONLY,
    )
    assert python_installer.specs == [[_ABSENT_A, _TEST_ONLY]]


def test_store_install_and_sync_ignore_test_requirements(
    tmp_path: Path, python_installer: PythonInstaller
) -> None:
    home = python_installer.home

    _install_test_requiring(tmp_path, home, editable=False)

    assert python_installer.specs == [[_ABSENT_A]]
    python_installer.runs.clear()
    assert sync_active_python_dependencies(global_store(home=home, env={})) == (_ABSENT_A,)
    assert python_installer.specs == [[_ABSENT_A]]


def test_dry_run_store_install_does_not_report_test_requirements(
    tmp_path: Path, python_installer: PythonInstaller, capsys: pytest.CaptureFixture[str]
) -> None:
    dry_run.set_enabled(True)

    _install_test_requiring(tmp_path, python_installer.home, editable=False)

    out = capsys.readouterr().out
    assert _ABSENT_A in out
    assert _TEST_ONLY not in out
