"""Tests for installed-package activation, pins, command ownership, and root selection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Never

import pytest
import semver

import agnette.packages.activation as activation_module
from agnette.agl.keywords import KEYWORDS
from agnette.agm.cli_support.exec_roots import effective_exec_roots
from agnette.core.toml import TomlDict
from agnette.packages.activation import (
    ActivationIndex,
    ActivePackage,
    CommandRegistration,
    CommandShadow,
    PackageActivationError,
    checked_provenance_path,
    command_shadow_diagnostics,
    effective_command_index,
    load_activation_index,
    load_package_pins,
    load_package_provenance,
    merge_package_commands,
    resolve_active_package,
    resolve_indexed_packages,
    select_active_packages,
    select_package_roots,
    write_activation_index,
    write_package_provenance,
)
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.manifest import CommandSpec, load_manifest
from agnette.packages.model import PackageInfo
from agnette.packages.record import write_record
from agnette.packages.store import global_store
from agnette.version import AGM_VERSION
from tests._git_helpers import add_linked_worktree, init_repo
from tests._package_helpers import package_info


def _write_package(
    home: Path,
    name: str,
    version: str,
    dependencies: str = "",
) -> Path:
    root = home / "packages" / name / version
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "{version}"\n' + dependencies,
        encoding="utf-8",
    )
    write_record(root)
    return root


def _write_development_package(
    root: Path, name: str, version: str, dependencies: str = ""
) -> PackageInfo:
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "{version}"\n' + dependencies,
        encoding="utf-8",
    )
    return package_info(root)


def test_activation_index_round_trips_command_ownership_and_registration_order(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    index = ActivationIndex(
        packages={"alpha": ActivePackage(semver.Version.parse("1.2.3"), registration_order=4)},
        commands={
            "alpha run": CommandRegistration(
                package="alpha",
                program="alpha/main::main",
                doc="Run alpha",
            )
        },
    )

    write_activation_index(global_store(home=home, env={"AGM_HOME": str(home)}), index)

    assert load_activation_index(global_store(home=home, env={"AGM_HOME": str(home)})) == index


def test_package_provenance_is_a_record_external_sidecar(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    active = ActivePackage(semver.Version.parse("1.2.3"), shadow=True, registration_order=4)
    package = _write_package(home, "alpha", "1.2.3")

    path = write_package_provenance(
        global_store(home=home, env={"AGM_HOME": str(home)}), "alpha", active
    )

    provenance = load_package_provenance(
        global_store(home=home, env={"AGM_HOME": str(home)}), "alpha", active.version
    )

    assert path == package.parent / ".provenance" / "1.2.3.toml"
    assert not path.is_relative_to(package)
    assert provenance is not None
    assert provenance.registration_order == 4
    assert provenance.shadow


@pytest.mark.parametrize(
    "content",
    (
        "not valid = [\n",
        "extra = true\n",
        "activation = 'not a table'\n",
        "[activation]\nregistration-order = 1\nshadow = true\nextra = true\n",
        "[activation]\nregistration-order = 0\nshadow = true\n",
    ),
)
def test_package_provenance_rejects_invalid_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    home = tmp_path / "agm-home"
    _write_package(home, "alpha", "1.0.0")
    path = checked_provenance_path(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        "alpha",
        semver.Version.parse("1.0.0"),
    )
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(PackageActivationError) as raised:
        load_package_provenance(
            global_store(home=home, env={"AGM_HOME": str(home)}),
            "alpha",
            semver.Version.parse("1.0.0"),
        )
    # The file is named relative to the working directory.
    assert f" {path.relative_to(tmp_path)}" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)


def test_an_invalid_activation_index_is_named_relative_to_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = global_store(home=tmp_path / "agm-home", env={"AGM_HOME": str(tmp_path / "agm-home")})
    store.index_path.parent.mkdir(parents=True)
    store.index_path.write_text("not valid = [\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(PackageActivationError) as raised:
        load_activation_index(store)
    assert f" {store.index_path.relative_to(tmp_path)}" in str(raised.value)
    assert f" {tmp_path}" not in str(raised.value)


def test_package_provenance_refuses_escaped_store_sidecars(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    store = home / "packages"
    external = tmp_path / "external"
    store.mkdir(parents=True)
    external.mkdir()
    (store / "alpha").symlink_to(external, target_is_directory=True)

    with pytest.raises(PackageActivationError):
        checked_provenance_path(
            global_store(home=home, env={"AGM_HOME": str(home)}),
            "alpha",
            semver.Version.parse("1.0.0"),
        )


def test_package_provenance_rejects_editable_and_write_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agm-home"
    version = semver.Version.parse("1.0.0")
    with pytest.raises(PackageActivationError):
        write_package_provenance(
            global_store(home=home, env={}), "alpha", ActivePackage(version, editable=tmp_path)
        )

    def fail_open(_: Path, *__: object, **___: object) -> Never:
        raise OSError("full")

    monkeypatch.setattr(Path, "open", fail_open)
    with pytest.raises(PackageActivationError):
        write_package_provenance(
            global_store(home=home, env={}), "alpha", ActivePackage(version, registration_order=1)
        )


def test_activation_index_round_trips_all_activation_markers(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    editable = tmp_path / "editable"
    index = ActivationIndex(
        packages={
            "alpha": ActivePackage(semver.Version.parse("1.2.3"), shadow=True),
            "bravo": ActivePackage(semver.Version.parse("2.0.0"), editable=editable),
        }
    )

    env = {"AGM_HOME": str(home)}
    write_activation_index(global_store(home=home, env=env), index)

    assert global_store(home=home, env=env).index_path == home / "packages" / "index.toml"
    assert load_activation_index(global_store(home=home, env=env)) == index


def test_activation_index_write_failure_keeps_the_previous_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    original = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))})
    write_activation_index(global_store(home=home, env=env), original)

    def fail_open(_: Path, *__: object, **___: object) -> Never:
        raise OSError("full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_open)
        with pytest.raises(PackageActivationError):
            write_activation_index(
                global_store(home=home, env=env),
                ActivationIndex({"alpha": ActivePackage(semver.Version.parse("2.0.0"))}),
            )

    assert load_activation_index(global_store(home=home, env=env)) == original


def test_effective_command_index_reconciles_cached_immutable_command_priority(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    alpha = _write_package(home, "alpha", "1.0.0")
    bravo = _write_package(home, "bravo", "1.0.0")
    for root, name in ((alpha, "alpha"), (bravo, "bravo")):
        (root / "package.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "1.0.0"\n\n'
            f'[commands]\nlaunch = {{ program = "{name}/main::main" }}\n',
            encoding="utf-8",
        )
        write_record(root)
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {
                "alpha": ActivePackage(semver.Version.parse("1.0.0"), registration_order=1),
                "bravo": ActivePackage(
                    semver.Version.parse("1.0.0"), shadow=True, registration_order=2
                ),
            },
            {"launch": CommandRegistration("alpha", "alpha/main::main")},
        ),
    )

    assert effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands == {
        "launch": CommandRegistration("bravo", "bravo/main::main")
    }


def test_effective_command_index_uses_live_editable_manifest_commands(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    root = tmp_path / "editable"
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::current" }\n',
        encoding="utf-8",
    )
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex(
        {"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=root)},
        {"launch": CommandRegistration("alpha", "alpha/main::stale")},
    )
    write_activation_index(global_store(home=home, env=env), index)

    assert effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands == {
        "launch": CommandRegistration("alpha", "alpha/main::current")
    }


def test_effective_command_index_rejects_a_live_editable_command_conflict_without_shadow(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    alpha = _write_package(home, "alpha", "1.0.0")
    (alpha / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    write_record(alpha)
    bravo = tmp_path / "editable"
    (bravo / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (bravo / "package.toml").write_text(
        '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
        '[commands]\ninspect = { program = "bravo/main::main" }\n',
        encoding="utf-8",
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {
                "alpha": ActivePackage(semver.Version.parse("1.0.0"), registration_order=1),
                "bravo": ActivePackage(
                    semver.Version.parse("1.0.0"),
                    editable=bravo,
                    registration_order=2,
                ),
            },
            {
                "launch": CommandRegistration("alpha", "alpha/main::main"),
                "inspect": CommandRegistration("bravo", "bravo/main::main"),
            },
        ),
    )
    (bravo / "package.toml").write_text(
        '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
        '[commands]\ninspect = { program = "bravo/main::main" }\n'
        'launch = { program = "bravo/main::main" }\n',
        encoding="utf-8",
    )

    with pytest.raises(PackageActivationError, match=r"launch"):
        effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env)


@pytest.mark.parametrize("active_kind", ("editable", "legacy"))
def test_effective_command_index_uses_pinned_version_provenance_without_losing_active_metadata(
    tmp_path: Path, active_kind: str
) -> None:
    home = tmp_path / "agm-home"
    old = _write_package(home, "alpha", "1.0.0")
    current = _write_package(home, "alpha", "2.0.0")
    for root in (old, current):
        (root / "package.toml").write_text(
            f'[package]\nname = "alpha"\nversion = "{root.name}"\n\n'
            '[commands]\nlaunch = { program = "alpha/main::main" }\n',
            encoding="utf-8",
        )
        write_record(root)
    if active_kind == "editable":
        bravo = tmp_path / "editable"
        (bravo / MODULE_TREE_DIRNAME).mkdir(parents=True)
        (bravo / "package.toml").write_text(
            '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "bravo/main::main" }\n',
            encoding="utf-8",
        )
        editable = bravo
    else:
        bravo = _write_package(home, "bravo", "1.0.0")
        (bravo / "package.toml").write_text(
            '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
            '[commands]\nlaunch = { program = "bravo/main::main" }\n',
            encoding="utf-8",
        )
        write_record(bravo)
        editable = None

    env = {"AGM_HOME": str(home)}
    version = semver.Version.parse("1.0.0")
    write_package_provenance(
        global_store(home=home, env=env), "alpha", ActivePackage(version, registration_order=1)
    )
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {
                "alpha": ActivePackage(
                    semver.Version.parse("2.0.0"), shadow=True, registration_order=3
                ),
                "bravo": ActivePackage(
                    version, editable=editable, shadow=True, registration_order=2
                ),
            },
            {"launch": CommandRegistration("alpha", "alpha/main::main")},
        ),
    )
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nalpha = "1.0.0"\n', encoding="utf-8"
    )

    effective = effective_command_index(home=home, proj_dir=project, cwd=project, env=env)

    assert effective.packages["alpha"] == ActivePackage(version, registration_order=1)
    assert effective.commands == {"launch": CommandRegistration("bravo", "bravo/main::main")}


@pytest.mark.parametrize(("indexed", "registration_order"), ((True, 4), (False, 0)))
def test_effective_command_index_supports_legacy_pins_without_version_provenance(
    tmp_path: Path, indexed: bool, registration_order: int
) -> None:
    home = tmp_path / "agm-home"
    old = _write_package(home, "alpha", "1.0.0")
    (old / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    write_record(old)
    env = {"AGM_HOME": str(home)}
    if indexed:
        _write_package(home, "alpha", "2.0.0")
        write_activation_index(
            global_store(home=home, env=env),
            ActivationIndex(
                {
                    "alpha": ActivePackage(
                        semver.Version.parse("2.0.0"),
                        shadow=True,
                        registration_order=registration_order,
                    )
                }
            ),
        )
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nalpha = "1.0.0"\n', encoding="utf-8"
    )

    effective = effective_command_index(home=home, proj_dir=project, cwd=project, env=env)

    assert effective.packages["alpha"] == ActivePackage(
        semver.Version.parse("1.0.0"),
        shadow=indexed,
        registration_order=registration_order,
    )
    assert effective.commands == {"launch": CommandRegistration("alpha", "alpha/main::main")}


def test_effective_command_index_rebuilds_for_a_pin_with_different_build_metadata(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    old = _write_package(home, "alpha", "1.0.0+old")
    new = _write_package(home, "alpha", "1.0.0+new")
    for root, program in ((old, "old"), (new, "new")):
        (root / "package.toml").write_text(
            f'[package]\nname = "alpha"\nversion = "{root.name}"\n\n'
            f'[commands]\nlaunch = {{ program = "alpha/main::{program}" }}\n',
            encoding="utf-8",
        )
        write_record(root)
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nalpha = "1.0.0+new"\n', encoding="utf-8"
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {"alpha": ActivePackage(semver.Version.parse("1.0.0+old"))},
            {"launch": CommandRegistration("alpha", "alpha/main::old")},
        ),
    )

    assert effective_command_index(home=home, proj_dir=project, cwd=project, env=env).commands == {
        "launch": CommandRegistration("alpha", "alpha/main::new")
    }


def test_effective_command_index_rejects_a_pinned_command_conflict_without_provenance(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    alpha = _write_package(home, "alpha", "1.0.0")
    bravo = _write_package(home, "bravo", "1.0.0")
    env = {"AGM_HOME": str(home)}
    for package, name in ((alpha, "alpha"), (bravo, "bravo")):
        (package / "package.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "1.0.0"\n\n'
            f'[commands]\nlaunch = {{ program = "{name}/main::main" }}\n',
            encoding="utf-8",
        )
        write_record(package)
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {"alpha": ActivePackage(semver.Version.parse("1.0.0"), registration_order=1)},
            {"launch": CommandRegistration("alpha", "alpha/main::main")},
        ),
    )
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nbravo = "1.0.0"\n', encoding="utf-8"
    )

    # bravo is newly pinned and has no provenance sidecar, so reconciling its
    # colliding command has no shadow history to consult.
    with pytest.raises(PackageActivationError):
        effective_command_index(home=home, proj_dir=project, cwd=project, env=env)


def test_effective_command_index_rejects_a_pinned_command_conflict_without_shadow_intent(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    alpha = _write_package(home, "alpha", "1.0.0")
    bravo = _write_package(home, "bravo", "1.0.0")
    env = {"AGM_HOME": str(home)}
    for package, name in ((alpha, "alpha"), (bravo, "bravo")):
        (package / "package.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "1.0.0"\n\n'
            f'[commands]\nlaunch = {{ program = "{name}/main::main" }}\n',
            encoding="utf-8",
        )
        write_record(package)
    version = semver.Version.parse("1.0.0")
    write_package_provenance(
        global_store(home=home, env=env), "bravo", ActivePackage(version, registration_order=2)
    )
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {"alpha": ActivePackage(version, registration_order=1)},
            {"launch": CommandRegistration("alpha", "alpha/main::main")},
        ),
    )
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[packages]\nbravo = "1.0.0"\n', encoding="utf-8"
    )

    # bravo's own provenance sidecar records a later registration that never
    # claimed shadow intent over alpha's existing "launch" command.
    with pytest.raises(PackageActivationError):
        effective_command_index(home=home, proj_dir=project, cwd=project, env=env)


def test_command_shadow_diagnostics_and_registry_merge_are_deterministic(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    alpha = _write_package(home, "alpha", "1.0.0")
    bravo = _write_package(home, "bravo", "1.0.0")
    charlie = _write_package(home, "charlie", "1.0.0")
    for package, name, extra in (
        (alpha, "alpha", ""),
        (bravo, "bravo", 'inspect = { program = "bravo/main::main" }\n'),
        (charlie, "charlie", ""),
    ):
        (package / "package.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "1.0.0"\n\n'
            f'[commands]\nlaunch = {{ program = "{name}/main::main" }}\n{extra}',
            encoding="utf-8",
        )
        write_record(package)
    version = semver.Version.parse("1.0.0")
    index = ActivationIndex(
        {
            "alpha": ActivePackage(version, registration_order=1),
            "bravo": ActivePackage(version, registration_order=3),
            "charlie": ActivePackage(version, registration_order=2),
        },
        {"launch": CommandRegistration("alpha", "alpha/main::main")},
    )

    diagnostics = command_shadow_diagnostics(
        index,
        packages=resolve_indexed_packages(
            global_store(home=home, env={"AGM_HOME": str(home)}), index
        ),
    )

    assert diagnostics == {"bravo": (CommandShadow("launch", ("alpha", "charlie")),)}
    with pytest.raises(PackageActivationError, match="launch"):
        merge_package_commands(index, load_manifest(bravo / "package.toml"), shadow=False)


def test_project_pin_overrides_the_global_active_version(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    one = _write_package(home, "alpha", "1.0.0")
    two = _write_package(home, "alpha", "2.0.0")
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text('[packages]\nalpha = "2.0.0"\n', encoding="utf-8")

    packages = select_active_packages(
        home=home,
        proj_dir=project,
        cwd=project,
        env={"AGM_HOME": str(home)},
    )

    assert tuple(package.root for package in packages) == (two.resolve(),)
    assert one.resolve() not in tuple(package.root for package in packages)


def test_pinned_selection_checks_package_requirements_loudly(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    _write_package(home, "bravo", "1.0.0")
    _write_package(
        home,
        "alpha",
        "1.0.0",
        '\n[dependencies]\nbravo = "2.0"\n',
    )
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text('[packages]\nbravo = "1.0.0"\n', encoding="utf-8")

    with pytest.raises(PackageActivationError, match="bravo"):
        select_active_packages(
            home=home,
            proj_dir=project,
            cwd=project,
            env={"AGM_HOME": str(home)},
        )


def test_unrelated_config_sections_do_not_prevent_pin_loading(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    selected = _write_package(home, "alpha", "1.0.0")
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        '[packages]\nalpha = "1.0.0"\n\n[unrelated]\ntrace-file = "%{MISSING}"\n',
        encoding="utf-8",
    )

    packages = select_active_packages(
        home=home,
        proj_dir=project,
        cwd=project,
        env={"AGM_HOME": str(home)},
    )

    assert tuple(package.root for package in packages) == (selected.resolve(),)


def test_development_package_shadows_an_active_package_with_the_same_name(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    store_root = _write_package(home, "alpha", "1.0.0")
    development_root = tmp_path / "development"
    (development_root / "alpha").mkdir(parents=True)
    (development_root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "2.0.0"\n', encoding="utf-8"
    )
    development = package_info(development_root)
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    packages = select_package_roots(
        home=home,
        proj_dir=None,
        cwd=tmp_path,
        development_packages=(development,),
        env=env,
    )

    assert tuple(package.root for package in packages) == (development_root.resolve(),)
    assert store_root.resolve() not in tuple(package.root for package in packages)


@pytest.mark.parametrize("selection", ("active", "pin"))
@pytest.mark.parametrize("store_state", ("missing", "mismatched"))
def test_development_package_shadows_stale_or_missing_active_or_pinned_store_selection(
    tmp_path: Path, selection: str, store_state: str
) -> None:
    home = tmp_path / "agm-home"
    if store_state == "mismatched":
        stale_root = _write_package(home, "alpha", "1.0.0")
        (stale_root / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "2.0.0"\n', encoding="utf-8"
        )
    development = _write_development_package(tmp_path / "development", "alpha", "2.0.0")
    env = {"AGM_HOME": str(home)}
    project = tmp_path / "project"
    if selection == "active":
        write_activation_index(
            global_store(home=home, env=env),
            ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
        )
        proj_dir = None
    else:
        config = project / "config"
        config.mkdir(parents=True)
        (config / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
        proj_dir = project

    packages = select_package_roots(
        home=home,
        proj_dir=proj_dir,
        cwd=project,
        development_packages=(development,),
        env=env,
    )

    assert packages == (development,)


def test_final_root_selection_validates_requirements_after_shadowing_missing_selection(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    _write_package(home, "bravo", "1.0.0")
    development = _write_development_package(
        tmp_path / "development",
        "alpha",
        "2.0.0",
        '\n[dependencies]\nbravo = "2.0"\n',
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            packages={
                "alpha": ActivePackage(semver.Version.parse("1.0.0")),
                "bravo": ActivePackage(semver.Version.parse("1.0.0")),
            }
        ),
    )

    with pytest.raises(PackageActivationError, match="bravo"):
        select_package_roots(
            home=home,
            proj_dir=None,
            cwd=tmp_path,
            development_packages=(development,),
            env=env,
        )


def test_final_root_selection_validates_development_package_requirements(tmp_path: Path) -> None:
    development = _write_development_package(
        tmp_path / "development",
        "alpha",
        "1.0.0",
        '\n[dependencies]\nbravo = "1.0"\n',
    )

    with pytest.raises(PackageActivationError, match="bravo"):
        select_package_roots(
            home=tmp_path / "home",
            proj_dir=None,
            cwd=tmp_path,
            development_packages=(development,),
            env={},
        )


def test_final_root_selection_uses_development_package_for_active_requirements(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    _write_package(home, "alpha", "1.0.0", '\n[dependencies]\nbravo = "2.0"\n')
    _write_package(home, "bravo", "1.0.0")
    development = _write_development_package(tmp_path / "development", "bravo", "2.0.0")
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            packages={
                "alpha": ActivePackage(semver.Version.parse("1.0.0")),
                "bravo": ActivePackage(semver.Version.parse("1.0.0")),
            }
        ),
    )

    packages = select_package_roots(
        home=home,
        proj_dir=None,
        cwd=tmp_path,
        development_packages=(development,),
        env=env,
    )

    assert tuple(package.root for package in packages) == (
        development.root,
        (home / "packages" / "alpha" / "1.0.0").resolve(),
    )


def test_only_store_tree_selections_are_installed(tmp_path: Path) -> None:
    """Development checkouts and editable selections are live source, not installed."""
    home = tmp_path / "agm-home"
    _write_package(home, "alpha", "1.0.0")
    editable = _write_development_package(tmp_path / "editable", "bravo", "1.0.0")
    development = _write_development_package(tmp_path / "development", "charlie", "1.0.0")
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            packages={
                "alpha": ActivePackage(semver.Version.parse("1.0.0")),
                "bravo": ActivePackage(semver.Version.parse("1.0.0"), editable=editable.root),
            }
        ),
    )

    packages = select_package_roots(
        home=home,
        proj_dir=None,
        cwd=tmp_path,
        development_packages=(development,),
        env=env,
    )

    assert {package.manifest.name: package.installed for package in packages} == {
        "alpha": True,
        "bravo": False,
        "charlie": False,
    }


def test_std_is_never_selected_as_a_package_root(tmp_path: Path) -> None:
    """``std`` is mounted only through the stdlib seam, never as a package root."""
    home = tmp_path / "agm-home"
    _write_package(home, "std", "1.0.0")
    development_root = tmp_path / "development"
    (development_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (development_root / "package.toml").write_text(
        '[package]\nname = "std"\nversion = "2.0.0"\n', encoding="utf-8"
    )
    development = package_info(development_root)
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"std": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    packages = select_package_roots(
        home=home,
        proj_dir=None,
        cwd=tmp_path,
        development_packages=(development,),
        env=env,
    )

    assert packages == ()


def test_effective_exec_roots_mounts_indexed_packages_under_agm_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agm-home"
    package_root = _write_package(home, "alpha", "1.0.0")
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(tmp_path / "missing-stdlib"))
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    roots = effective_exec_roots(
        entry_path=None,
        module_paths=[],
        cwd=cwd,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert tuple(package.manifest.name for package in roots.packages) == ("alpha",)
    assert roots.packages[0].root == package_root.resolve()
    assert roots.is_installed(roots.packages[0].module_root / "main.agl")


def test_effective_exec_roots_treats_stdlib_override_as_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An override must not also mount the active managed std package."""
    home = tmp_path / "agm-home"
    active_std = _write_package(home, "std", AGM_VERSION)
    _write_package(home, "alpha", "1.0.0", f'\n[dependencies]\nstd = "{AGM_VERSION}"\n')
    override = tmp_path / "override"
    (override / MODULE_TREE_DIRNAME).mkdir(parents=True)
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex(
            packages={
                "std": ActivePackage(semver.Version.parse(AGM_VERSION)),
                "alpha": ActivePackage(semver.Version.parse("1.0.0")),
            }
        ),
    )
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(override))
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    roots = effective_exec_roots(
        entry_path=None,
        module_paths=[],
        cwd=cwd,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {override.resolve()}
    assert not roots.is_installed(override / MODULE_TREE_DIRNAME / "prelude.agl")
    assert tuple(package.manifest.name for package in roots.packages) == ("alpha",)
    assert active_std.resolve() not in roots.roots


def test_effective_exec_roots_falls_back_when_active_std_tree_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing managed tree does not block the source-checkout fallback."""
    home = tmp_path / "agm-home"
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex({"std": ActivePackage(semver.Version.parse(AGM_VERSION))}),
    )
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.delenv("AGM_STDLIB", raising=False)
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    roots = effective_exec_roots(
        entry_path=None,
        module_paths=[],
        cwd=cwd,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    shipped = Path(__file__).resolve().parents[1] / "packages" / "stdlib"
    assert roots.stdlib_roots == {shipped}
    assert roots.is_installed(shipped / MODULE_TREE_DIRNAME / "prelude.agl")
    assert roots.packages == ()


def test_package_root_selection_rejects_a_std_requirement_newer_than_agm(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    newer_agm = semver.Version.parse(AGM_VERSION).bump_major()
    _write_package(home, "alpha", "1.0.0", f'\n[dependencies]\nstd = "{newer_agm}"\n')
    write_activation_index(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    with pytest.raises(PackageActivationError):
        select_package_roots(
            home=home,
            proj_dir=None,
            cwd=tmp_path,
            env={"AGM_HOME": str(home)},
        )


def test_missing_activation_index_reads_as_empty(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}

    assert load_activation_index(global_store(home=home, env=env)) == ActivationIndex()


@pytest.mark.parametrize(
    "content",
    (
        "extra = true\n",
        "packages = 1\n",
        '[packages.alpha]\nversion = "1.0"\n',
        '[packages.alpha]\nversion = "1.0.0"\nextra = true\n',
        '[packages.alpha]\nversion = "1.0.0"\neditable = "relative"\n',
        '[packages.alpha]\nversion = "1.0.0"\nshadow = "yes"\n',
        '[packages.alpha]\nversion = "1.0.0"\nregistration-order = "first"\n',
        '[packages]\nalpha = "1.0.0"\n',
        "[packages.alpha]\n",
        '[packages."bad/name"]\nversion = "1.0.0"\n',
        "commands = 1\n",
        '[commands.launch]\nprogram = "alpha/main::main"\n',
        '[commands.launch]\npackage = "alpha"\nprogram = 1\n',
        '[commands.launch]\npackage = ""\nprogram = "alpha/main::main"\n',
        '[commands.launch]\npackage = "alpha"\ndoc = 1\n',
        '[commands.launch]\npackage = "alpha"\ndoc = ""\n',
        '[commands]\nlaunch = "not a table"\n',
        '[packages.alpha]\nversion = "1.0.0"\n\n[commands.launch]\npackage = "alpha"\n',
        (
            '[packages.alpha]\nversion = "1.0.0"\n\n[commands.launch]\n'
            'package = "alpha"\nprogram = "alpha/main::main"\ndoc = 1\n'
        ),
        (
            '[packages.alpha]\nversion = "1.0.0"\n\n[commands."bad  path"]\n'
            'package = "alpha"\nprogram = "alpha/main::main"\n'
        ),
        (
            '[packages.alpha]\nversion = "1.0.0"\n\n[commands."exec launch"]\n'
            'package = "alpha"\nprogram = "alpha/main::main"\n'
        ),
        (
            '[packages.alpha]\nversion = "1.0.0"\n\n[commands.launch]\n'
            'package = "bravo"\nprogram = "bravo/main::main"\n'
        ),
    ),
)
def test_activation_index_rejects_invalid_state(tmp_path: Path, content: str) -> None:
    home = tmp_path / "agm-home"
    index_path = home / "packages" / "index.toml"
    index_path.parent.mkdir(parents=True)
    index_path.write_text(content, encoding="utf-8")

    with pytest.raises(PackageActivationError):
        load_activation_index(global_store(home=home, env={"AGM_HOME": str(home)}))


def test_activation_index_drops_command_fields_this_build_does_not_know(tmp_path: Path) -> None:
    """A registration another build wrote still loads, minus what it alone understands."""
    home = tmp_path / "agm-home"
    index_path = home / "packages" / "index.toml"
    index_path.parent.mkdir(parents=True)
    index_path.write_text(
        '[packages.alpha]\nversion = "1.0.0"\n\n[commands.launch]\n'
        'package = "alpha"\nprogram = "alpha/main::main"\n'
        'doc = "Launch alpha"\nshadowed-package = "bravo"\n',
        encoding="utf-8",
    )

    index = load_activation_index(global_store(home=home, env={"AGM_HOME": str(home)}))

    assert index.commands == {
        "launch": CommandRegistration("alpha", "alpha/main::main", "Launch alpha")
    }


@pytest.mark.parametrize(
    ("active", "command"),
    (
        (ActivePackage(semver.Version.parse("1.0.0"), registration_order=-1), None),
        (ActivePackage(semver.Version.parse("1.0.0")), CommandRegistration("alpha", "")),
        (
            ActivePackage(semver.Version.parse("1.0.0")),
            CommandRegistration("alpha", "alpha/main::main", doc=""),
        ),
    ),
)
def test_activation_index_rejects_invalid_in_memory_command_registration(
    tmp_path: Path, active: ActivePackage, command: CommandRegistration | None
) -> None:
    commands = {} if command is None else {"launch": command}
    with pytest.raises(PackageActivationError):
        write_activation_index(
            global_store(home=tmp_path / "home", env={}),
            ActivationIndex(packages={"alpha": active}, commands=commands),
        )


def test_activation_index_rejects_option_shaped_command_segment(tmp_path: Path) -> None:
    with pytest.raises(PackageActivationError):
        write_activation_index(
            global_store(home=tmp_path / "home", env={}),
            ActivationIndex(
                packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))},
                commands={"tools --help": CommandRegistration("alpha", "alpha/main::main")},
            ),
        )


def test_activation_index_rejects_invalid_toml(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    index_path = home / "packages" / "index.toml"
    index_path.parent.mkdir(parents=True)
    index_path.write_text("[packages\n", encoding="utf-8")

    with pytest.raises(PackageActivationError):
        load_activation_index(global_store(home=home, env={"AGM_HOME": str(home)}))


@pytest.mark.parametrize("pin", ("1.0", "not-a-version"))
def test_package_pins_must_be_complete_semver(tmp_path: Path, pin: str) -> None:
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(f'[packages]\nalpha = "{pin}"\n', encoding="utf-8")

    with pytest.raises(PackageActivationError):
        select_active_packages(
            home=tmp_path / "home",
            proj_dir=project,
            cwd=project,
            env={},
        )


@pytest.mark.parametrize("config_text", ("[packages]\nalpha = 1\n", 'packages = "wrong"\n'))
def test_package_pins_must_be_a_table_of_version_strings(tmp_path: Path, config_text: str) -> None:
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(config_text, encoding="utf-8")

    with pytest.raises(PackageActivationError):
        select_active_packages(
            home=tmp_path / "home",
            proj_dir=project,
            cwd=project,
            env={},
        )


def test_package_pins_are_empty_when_the_section_is_absent(tmp_path: Path) -> None:
    assert load_package_pins(home=tmp_path / "home", proj_dir=None, cwd=tmp_path, env={}) == {}


def test_a_pin_of_the_managed_std_package_is_invalid(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text('[packages]\nstd = "1.0.0"\n', encoding="utf-8")

    with pytest.raises(PackageActivationError):
        load_package_pins(home=tmp_path / "home", proj_dir=project, cwd=project, env={})


def test_non_editable_package_cannot_escape_the_canonical_store_root(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    external_root = tmp_path / "external"
    _write_development_package(external_root, "alpha", "1.0.0")
    store_version = home / "packages" / "alpha" / "1.0.0"
    store_version.parent.mkdir(parents=True)
    store_version.symlink_to(external_root, target_is_directory=True)
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)


def test_active_package_must_exist_and_match_its_selected_identity(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            packages={
                "alpha": ActivePackage(
                    semver.Version.parse("1.0.0"), editable=tmp_path / "missing-editable"
                )
            }
        ),
    )
    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )
    root = _write_package(home, "alpha", "1.0.0")
    (root / "package.toml").write_text(
        '[package]\nname = "bravo"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    write_record(root)
    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "2.0.0"\n', encoding="utf-8"
    )
    write_record(root)
    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)


def test_active_immutable_package_must_match_exact_build_metadata(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    root = _write_package(home, "alpha", "1.0.0+selected")
    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0+other"\n', encoding="utf-8"
    )
    write_record(root)
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0+selected"))}),
    )

    with pytest.raises(PackageActivationError):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)


def test_editable_package_resolves_to_its_live_root(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    editable = _write_development_package(tmp_path / "editable", "alpha", "1.0.0")
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            {"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=editable.root)}
        ),
    )

    selected = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert selected == (replace(editable, store=global_store(home=home, env=env)),)


def test_editable_package_uses_its_live_manifest_for_requirement_checks(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "2.0.0"\n\n[dependencies]\nbravo = "1.0"\n',
        encoding="utf-8",
    )
    bravo = _write_package(home, "bravo", "1.0.0")
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(
            packages={
                "alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=editable),
                "bravo": ActivePackage(semver.Version.parse("1.0.0")),
            }
        ),
    )

    packages = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert tuple(package.root for package in packages) == (editable.resolve(), bravo.resolve())


def test_editable_package_resolves_its_own_source_declared_commands(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "review.agl").write_text(
        '@command("alpha review")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=editable)}),
    )

    (package,) = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert "alpha review" in package.manifest.commands


def test_editable_package_source_command_conflict_falls_back_to_manifest_commands(
    tmp_path: Path,
) -> None:
    """Discovery is best-effort *for a read*: a conflicting source registration is dropped
    rather than failing, leaving the manifest's own declared commands in force."""
    home = tmp_path / "agm-home"
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nreview = { program = "alpha/other::main" }\n',
        encoding="utf-8",
    )
    (editable / MODULE_TREE_DIRNAME / "other.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "review.agl").write_text(
        '@command("review")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=editable)}),
    )

    (package,) = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert package.manifest.commands == {"review": CommandSpec("alpha/other::main")}


def test_editable_package_with_an_unparsable_module_falls_back_to_manifest_commands(
    tmp_path: Path,
) -> None:
    """A half-written module is an editable package's normal transient state, so a read of
    activation state must not fail because one module cannot be parsed."""
    home = tmp_path / "agm-home"
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    (editable / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "review.agl").write_text(
        '@command("review")\nprogram def main() -> unit = ()\n', encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "broken.agl").write_text(
        "program def main( -> unit = ()\n", encoding="utf-8"
    )
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=editable)}),
    )

    (package,) = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert package.manifest.commands == {"launch": CommandSpec("alpha/main::main")}


def test_resolve_active_package_strict_default_rejects_broken_editable_source(
    tmp_path: Path,
) -> None:
    """Mutating activation must see the true command set: with the strict default, a module
    that fails discovery raises rather than silently falling back to the manifest."""
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    (editable / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "broken.agl").write_text(
        "program def main( -> unit = ()\n", encoding="utf-8"
    )
    active = ActivePackage(semver.Version.parse("1.0.0"), editable=editable)

    with pytest.raises(PackageActivationError, match="alpha"):
        resolve_active_package(global_store(home=tmp_path / "agm-home", env={}), "alpha", active)


def test_resolve_active_package_tolerant_flag_returns_manifest_commands(tmp_path: Path) -> None:
    """The same broken-source input succeeds and keeps the manifest's own commands when the
    caller opts into the read-path fallback."""
    editable = tmp_path / "editable"
    (editable / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (editable / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands]\nlaunch = { program = "alpha/main::main" }\n',
        encoding="utf-8",
    )
    (editable / MODULE_TREE_DIRNAME / "main.agl").write_text(
        "program def main() -> unit = ()\n", encoding="utf-8"
    )
    (editable / MODULE_TREE_DIRNAME / "broken.agl").write_text(
        "program def main( -> unit = ()\n", encoding="utf-8"
    )
    active = ActivePackage(semver.Version.parse("1.0.0"), editable=editable)

    package = resolve_active_package(
        global_store(home=tmp_path / "agm-home", env={}),
        "alpha",
        active,
        fallback_to_manifest_commands=True,
    )

    assert package.manifest.commands == {"launch": CommandSpec("alpha/main::main")}


def test_requirements_must_name_an_active_package(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    _write_package(home, "alpha", "1.0.0", '\n[dependencies]\nbravo = "1.0"\n')
    env = {"AGM_HOME": str(home)}
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex(packages={"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    with pytest.raises(PackageActivationError, match="bravo"):
        select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)


@pytest.mark.parametrize("name", ("1bad", "alpha/bravo"))
def test_write_activation_index_rejects_non_segment_package_names(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(PackageActivationError):
        write_activation_index(
            global_store(home=tmp_path / "home", env={}),
            ActivationIndex(packages={name: ActivePackage(semver.Version.parse("1.0.0"))}),
        )


@pytest.mark.parametrize("name", sorted(KEYWORDS))
def test_write_activation_index_rejects_reserved_keyword_package_names(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(PackageActivationError):
        write_activation_index(
            global_store(home=tmp_path / "home", env={}),
            ActivationIndex(packages={name: ActivePackage(semver.Version.parse("1.0.0"))}),
        )


def _write_std_checkout(root: Path, version: str) -> Path:
    """Create a development ``std`` package checkout holding one module."""
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        f'[package]\nname = "std"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / MODULE_TREE_DIRNAME / "agent.agl").write_text(
        "def value() -> int = 1\n", encoding="utf-8"
    )
    return root


def test_effective_exec_roots_mounts_the_development_std_checkout_holding_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing the standard library resolves it from the checkout being edited."""
    home = tmp_path / "agm-home"
    home.mkdir()
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.delenv("AGM_STDLIB", raising=False)
    checkout = _write_std_checkout(tmp_path / "checkout", "9.9.9")

    roots = effective_exec_roots(
        entry_path=checkout / MODULE_TREE_DIRNAME / "agent.agl",
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {checkout.resolve()}
    assert (checkout / MODULE_TREE_DIRNAME).resolve() not in roots.roots
    assert tuple(package.root for package in roots.packages) == (checkout.resolve(),)


def test_effective_exec_roots_keeps_a_std_checkout_entry_loose_under_a_stdlib_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An override still selects the standard library, so the checkout is not mounted."""
    home = tmp_path / "agm-home"
    home.mkdir()
    override = tmp_path / "override"
    (override / MODULE_TREE_DIRNAME).mkdir(parents=True)
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(override))
    checkout = _write_std_checkout(tmp_path / "checkout", "9.9.9")

    roots = effective_exec_roots(
        entry_path=checkout / MODULE_TREE_DIRNAME / "agent.agl",
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {override.resolve()}
    assert (checkout / MODULE_TREE_DIRNAME).resolve() in roots.roots
    assert roots.packages == ()


def test_effective_exec_roots_mounts_the_store_stdlib_holding_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, install_store_stdlib: Callable[..., Path]
) -> None:
    """A standard-library file in the immutable store is owned by its package too."""
    home = tmp_path / "agm-home"
    store_root = install_store_stdlib(
        global_store(home=home, env={"AGM_HOME": str(home)}),
        files={f"{MODULE_TREE_DIRNAME}/probe.agl": "def value() -> int = 1\n"},
    )
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.delenv("AGM_STDLIB", raising=False)

    roots = effective_exec_roots(
        entry_path=store_root / MODULE_TREE_DIRNAME / "probe.agl",
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {store_root.resolve()}
    assert (store_root / MODULE_TREE_DIRNAME).resolve() not in roots.roots
    assert tuple(package.root for package in roots.packages) == (store_root.resolve(),)


def test_effective_exec_roots_mounts_a_stdlib_override_that_is_a_std_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ownership follows the selected root, even when an override selected it."""
    home = tmp_path / "agm-home"
    home.mkdir()
    override = _write_std_checkout(tmp_path / "override", "9.9.9")
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(override))

    roots = effective_exec_roots(
        entry_path=override / MODULE_TREE_DIRNAME / "agent.agl",
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {override.resolve()}
    assert (override / MODULE_TREE_DIRNAME).resolve() not in roots.roots
    assert tuple(package.root for package in roots.packages) == (override.resolve(),)


def test_effective_exec_roots_mounts_nothing_for_a_stdlib_override_without_a_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A synthetic override tree is not a package, so its files stay loose."""
    home = tmp_path / "agm-home"
    home.mkdir()
    override = tmp_path / "override"
    (override / MODULE_TREE_DIRNAME).mkdir(parents=True)
    entry = override / MODULE_TREE_DIRNAME / "agent.agl"
    entry.write_text("def value() -> int = 1\n", encoding="utf-8")
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(override))

    roots = effective_exec_roots(
        entry_path=entry,
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {override.resolve()}
    assert (override / MODULE_TREE_DIRNAME).resolve() in roots.roots
    assert roots.packages == ()


def test_effective_exec_roots_leaves_the_stdlib_unmounted_for_an_entry_outside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mounting is scoped to the entry, so ordinary invocations keep their packages."""
    home = tmp_path / "agm-home"
    home.mkdir()
    override = _write_std_checkout(tmp_path / "override", "9.9.9")
    loose = tmp_path / "loose"
    loose.mkdir()
    entry = loose / "prog.agl"
    entry.write_text("def value() -> int = 1\n", encoding="utf-8")
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(override))

    roots = effective_exec_roots(
        entry_path=entry,
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    assert roots.stdlib_roots == {override.resolve()}
    assert roots.packages == ()


def test_effective_exec_roots_mounts_nothing_when_the_stdlib_root_is_not_a_std_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a ``std`` manifest makes the selected stdlib root an owning package."""
    home = tmp_path / "agm-home"
    home.mkdir()
    alpha = _write_development_package(tmp_path / "alpha", "alpha", "1.0.0")
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.setenv("AGM_STDLIB", str(alpha.root))

    roots = effective_exec_roots(
        entry_path=alpha.root / MODULE_TREE_DIRNAME / "main.agl",
        module_paths=[],
        cwd=tmp_path,
        home=tmp_path / "user-home",
        proj_dir=None,
    ).roots

    # Mounted once, by development discovery — the standard-library seam added
    # nothing, because the selected root does not declare the ``std`` package.
    assert tuple(package.root for package in roots.packages) == (alpha.root,)


def _write_editable_group_package(root: Path) -> None:
    """Write an editable package whose only group leaf is registered in source."""
    (root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n\n'
        '[aliases]\nrev = "devel review"\n',
        encoding="utf-8",
    )
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text(
        '@command("devel review")\nprogram def review() -> unit =\n  print "reviewed"\n',
        encoding="utf-8",
    )


def test_editable_package_completes_a_manifest_group_from_its_source_commands(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    root = tmp_path / "editable"
    _write_editable_group_package(root)
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=root)})
    write_activation_index(global_store(home=home, env=env), index)

    commands = effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands

    assert commands["devel review"] == CommandRegistration("alpha", "alpha/main::review")
    assert commands["rev"] == CommandRegistration("alpha", "alpha/main::review")


def test_editable_package_with_broken_source_drops_an_unsatisfiable_command_set(
    tmp_path: Path,
) -> None:
    home = tmp_path / "agm-home"
    root = tmp_path / "editable"
    _write_editable_group_package(root)
    (root / MODULE_TREE_DIRNAME / "main.agl").write_text("program def (", encoding="utf-8")
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=root)})
    write_activation_index(global_store(home=home, env=env), index)

    commands = effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands

    assert commands == {}


def test_one_invocation_parses_the_activation_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))})
    write_activation_index(global_store(home=home, env=env), index)
    original = activation_module.load_toml_file
    reads = 0

    def counted(path: Path) -> TomlDict:
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(activation_module, "load_toml_file", counted)

    assert load_activation_index(global_store(home=home, env=env)) == index
    assert load_activation_index(global_store(home=home, env=env)) == index
    assert reads == 1


def test_a_written_activation_index_supersedes_an_earlier_read(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    first = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))})
    write_activation_index(global_store(home=home, env=env), first)
    assert load_activation_index(global_store(home=home, env=env)) == first

    second = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("2.0.0"))})
    write_activation_index(global_store(home=home, env=env), second)

    assert load_activation_index(global_store(home=home, env=env)) == second


def test_an_activation_index_rewritten_outside_agm_is_read_again(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))})
    path = write_activation_index(global_store(home=home, env=env), index)
    assert load_activation_index(global_store(home=home, env=env)) == index

    path.write_text(
        '[packages]\n[packages.alpha]\nversion = "3.0.0"\nregistration-order = 0\n',
        encoding="utf-8",
    )

    selected = load_activation_index(global_store(home=home, env=env)).packages["alpha"]
    assert selected.version == semver.Version.parse("3.0.0")


def test_repeated_selections_reuse_one_package_resolution(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    env = {"AGM_HOME": str(home)}
    _write_package(home, "alpha", "1.0.0")
    write_activation_index(
        global_store(home=home, env=env),
        ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"))}),
    )

    first = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)
    second = select_active_packages(home=home, proj_dir=None, cwd=tmp_path, env=env)

    assert first[0] is second[0]


def test_an_edited_editable_source_command_is_seen_by_a_later_read(tmp_path: Path) -> None:
    home = tmp_path / "agm-home"
    root = tmp_path / "editable"
    _write_development_package(root, "alpha", "1.0.0")
    module = root / MODULE_TREE_DIRNAME / "main.agl"
    module.write_text(
        '@command("tools review")\nprogram def review() -> unit =\n  print "reviewed"\n',
        encoding="utf-8",
    )
    env = {"AGM_HOME": str(home)}
    index = ActivationIndex({"alpha": ActivePackage(semver.Version.parse("1.0.0"), editable=root)})
    write_activation_index(global_store(home=home, env=env), index)
    assert (
        "tools review"
        in effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands
    )

    module.write_text(
        '@command("tools inspect")\nprogram def review() -> unit =\n  print "inspected"\n',
        encoding="utf-8",
    )

    commands = effective_command_index(home=home, proj_dir=None, cwd=tmp_path, env=env).commands
    assert "tools inspect" in commands
    assert "tools review" not in commands


def test_package_pins_follow_the_environment_they_expand_from(tmp_path: Path) -> None:
    config_dir = tmp_path / ".agm"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[packages]\nalpha = "$ALPHA"\n', encoding="utf-8")

    for version in ("1.0.0", "2.0.0"):
        pins = load_package_pins(
            home=tmp_path / "home", proj_dir=None, cwd=tmp_path, env={"ALPHA": version}
        )
        assert pins == {"alpha": semver.Version.parse(version)}


def test_package_pins_are_read_again_after_their_config_layer_changes(tmp_path: Path) -> None:
    project = tmp_path / "project"
    config = project / "config"
    config.mkdir(parents=True)
    (config / "config.toml").write_text('[packages]\nalpha = "1.0.0"\n', encoding="utf-8")
    home = tmp_path / "home"

    pins = load_package_pins(home=home, proj_dir=project, cwd=project, env={})
    assert pins == {"alpha": semver.Version.parse("1.0.0")}
    pins.clear()
    assert load_package_pins(home=home, proj_dir=project, cwd=project, env={}) == {
        "alpha": semver.Version.parse("1.0.0")
    }

    (config / "config.toml").write_text('[packages]\nalpha = "2.0.0"\n', encoding="utf-8")

    assert load_package_pins(home=home, proj_dir=project, cwd=project, env={}) == {
        "alpha": semver.Version.parse("2.0.0")
    }


def test_workspace_config_pins_override_the_projects(tmp_path: Path, env: dict[str, str]) -> None:
    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    workspace = add_linked_worktree(repo, project / "worktrees" / "feat", env, branch="feat")
    workspace_config = project / "config" / "worktrees" / "feat"
    workspace_config.mkdir(parents=True)
    for directory, version in ((project / "config", "1.0.0"), (workspace_config, "2.0.0")):
        (directory / "config.toml").write_text(
            f'[packages]\nalpha = "{version}"\n', encoding="utf-8"
        )
    home = tmp_path / "home"

    versions = [
        str(load_package_pins(home=home, proj_dir=project, cwd=cwd, env=env)["alpha"])
        for cwd in (None, repo, workspace)
    ]

    assert versions == ["1.0.0", "1.0.0", "2.0.0"]
