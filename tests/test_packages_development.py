"""Tests for development-directory package discovery."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agnette.core.path import display_path
from agnette.packages.development import (
    containing_development_package,
    discover_development_packages,
)
from agnette.packages.model import PackageInfo
from agnette.packages.store import global_store


def _write_package(
    root: Path, name: str, dependencies: str = "", *, version: str = "1.0.0"
) -> None:
    root.mkdir()
    (root / "package.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "{version}"\n' + dependencies
    )
    (root / name).mkdir()


def test_package_domain_imports_in_a_fresh_process_before_the_agl_facade() -> None:
    script = """
import sys
import agnette.packages
from agnette.packages.development import discover_development_packages
from agnette.packages.manifest import load_manifest
from agnette.core.path import display_path
from agnette.packages.model import PackageInfo
assert callable(discover_development_packages)
assert callable(load_manifest)
assert PackageInfo.__name__ == "PackageInfo"
assert "agnette.agl.pipeline" not in sys.modules
"""

    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_agl_facade_lazily_exposes_its_public_api() -> None:
    from agnette import agl
    from agnette.agl.pipeline import PipelineDriver
    from agnette.agl.program_host import ArgumentPreflightFailure

    exported = {name: getattr(agl, name) for name in agl.__all__}
    # Every advertised name serves the very object its owning module defines,
    # and repeated access keeps serving that same object.
    assert exported["PipelineDriver"] is PipelineDriver
    assert exported["ArgumentPreflightFailure"] is ArgumentPreflightFailure
    assert all(getattr(agl, name) is value for name, value in exported.items())
    with pytest.raises(AttributeError):
        getattr(agl, "missing")


@pytest.mark.parametrize(
    "module",
    ("agnette.agl.pipeline", "agnette.agl.runtime.agents"),
)
def test_agl_modules_import_in_a_fresh_process_before_the_package_facade(module: str) -> None:
    script = f"""
import {module}
"""

    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_live_source_preserves_manifest_bytes_without_completing_commands(tmp_path: Path) -> None:
    content = (
        '[package]\r\nname = "alpha"\rversion = "1.0.0"\r\n'
        'description = """Résumé\r\nsecond line"""\r\n'
        '[commands.devel]\r\ndoc = "Development workflows"\r\n'
    ).encode("utf-8")
    (tmp_path / "package.toml").write_bytes(content)

    package, original = PackageInfo.live_source_with_manifest_bytes(tmp_path)

    assert original == content
    assert package == PackageInfo.live_source(tmp_path)
    assert package.manifest.description == "Résumé\nsecond line"
    assert not package.commands_complete


def test_discovery_ignores_a_directory_without_a_containing_manifest(tmp_path: Path) -> None:
    assert discover_development_packages(global_store(home=tmp_path / "home"), tmp_path) == ()


def test_discovery_uses_path_dependencies_recursively_and_ignores_unavailable_sources(
    tmp_path: Path,
) -> None:
    alpha = tmp_path / "alpha"
    bravo = tmp_path / "bravo"
    _write_package(
        alpha,
        "alpha",
        "\n[dependencies]\n"
        'bravo = { version = "1", path = "../bravo" }\n'
        'missing = { version = "1", path = "../missing" }\n'
        'registry = "1"\n',
    )
    _write_package(
        bravo,
        "bravo",
        "\n[dependencies]\nalpha = { version = " + '"1", path = "../alpha" }\n',
    )

    packages = discover_development_packages(
        global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
    )

    assert tuple(package.manifest.name for package in packages) == ("alpha", "bravo")


def test_discovery_accepts_a_path_dependency_whose_group_is_completed_by_source(
    tmp_path: Path,
) -> None:
    """A source tree's ``@command`` programs are merged later, so a bare group is legal."""
    alpha = tmp_path / "alpha"
    bravo = tmp_path / "bravo"
    _write_package(
        alpha, "alpha", '\n[dependencies]\nbravo = { version = "1", path = "../bravo" }\n'
    )
    _write_package(bravo, "bravo")
    (bravo / "package.toml").write_text(
        '[package]\nname = "bravo"\nversion = "1.0.0"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n',
        encoding="utf-8",
    )

    packages = discover_development_packages(
        global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
    )

    assert tuple(package.manifest.name for package in packages) == ("alpha", "bravo")


def test_recursive_discovery_leaves_store_dependencies_to_activation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    alpha = tmp_path / "alpha"
    stored = home / ".agm" / "packages" / "bravo" / "1.0.0"
    relative_store = stored.relative_to(tmp_path)
    stored.parent.mkdir(parents=True)
    _write_package(
        alpha,
        "alpha",
        f'\n[dependencies]\nbravo = {{ version = "1", path = "../{relative_store}" }}\n',
    )
    _write_package(stored, "bravo")

    packages = discover_development_packages(global_store(home=home), alpha / "alpha" / "main.agl")

    assert tuple(package.manifest.name for package in packages) == ("alpha",)


@pytest.mark.parametrize(
    ("dependency", "actual_name", "actual_version"),
    (("bravo", "charlie", "1.0.0"), ("bravo", "bravo", "0.9.0")),
)
def test_discovery_validates_path_dependency_identity(
    tmp_path: Path, dependency: str, actual_name: str, actual_version: str
) -> None:
    alpha = tmp_path / "alpha"
    target = tmp_path / "target"
    _write_package(
        alpha,
        "alpha",
        f'\n[dependencies]\n{dependency} = {{ version = "1", path = "../target" }}\n',
    )
    _write_package(target, actual_name, version=actual_version)

    with pytest.raises(ValueError, match="bravo") as error:
        discover_development_packages(
            global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
        )

    # Names the declaring package and the path that broke the declaration.
    assert "'alpha'" in str(error.value)
    assert display_path(target) in str(error.value)


def test_discovery_rejects_a_symbolic_link_path_dependency(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha"
    target = tmp_path / "target"
    linked = tmp_path / "linked"
    _write_package(
        alpha,
        "alpha",
        '\n[dependencies]\nbravo = { version = "1", path = "../linked" }\n',
    )
    _write_package(target, "bravo")
    linked.symlink_to(target, target_is_directory=True)

    with pytest.raises(ValueError) as error:
        discover_development_packages(
            global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
        )

    assert "'bravo' of package 'alpha'" in str(error.value)


def test_discovery_rejects_different_roots_with_the_same_package_identity(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha"
    left = tmp_path / "left"
    right = tmp_path / "right"
    shared_one = tmp_path / "shared-one"
    shared_two = tmp_path / "shared-two"
    _write_package(
        alpha,
        "alpha",
        '\n[dependencies]\nleft = { version = "1", path = "../left" }\n'
        'right = { version = "1", path = "../right" }\n',
    )
    _write_package(
        left,
        "left",
        '\n[dependencies]\nshared = { version = "1", path = "../shared-one" }\n',
    )
    _write_package(
        right,
        "right",
        '\n[dependencies]\nshared = { version = "1", path = "../shared-two" }\n',
    )
    _write_package(shared_one, "shared")
    _write_package(shared_two, "shared")

    with pytest.raises(ValueError, match="shared"):
        discover_development_packages(
            global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
        )


def test_containing_development_package_reports_the_nearest_manifest(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha"
    _write_package(alpha, "alpha")

    package = containing_development_package(
        global_store(home=tmp_path / "home"), alpha / "alpha" / "main.agl"
    )

    assert package is not None
    assert package.root == alpha.resolve()
    assert package.manifest.name == "alpha"


def test_containing_development_package_ignores_a_directory_without_a_manifest(
    tmp_path: Path,
) -> None:
    assert containing_development_package(global_store(home=tmp_path / "home"), tmp_path) is None


def test_containing_development_package_leaves_a_store_tree_to_activation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    stored = home / ".agm" / "packages" / "bravo" / "1.0.0"
    stored.parent.mkdir(parents=True)
    _write_package(stored, "bravo")

    assert containing_development_package(global_store(home=home), stored / "bravo") is None


def test_containing_development_package_accepts_a_group_completed_by_source(
    tmp_path: Path,
) -> None:
    root = tmp_path / "alpha"
    _write_package(root, "alpha")
    (root / "package.toml").write_text(
        '[package]\nname = "alpha"\nversion = "1.0.0"\n\n'
        '[commands.devel]\ndoc = "Development workflows"\n',
        encoding="utf-8",
    )

    package = containing_development_package(global_store(home=tmp_path / "home"), root)

    assert package is not None
    assert package.manifest.name == "alpha"


def _write_test_dependency_packages(tmp_path: Path) -> Path:
    """``alpha`` test-depends on ``bravo``, which depends on ``charlie`` and test-depends on
    ``delta``; all by path."""

    def entry(name: str) -> str:
        return f'{name} = {{ version = "1", path = "../{name}" }}\n'

    alpha = tmp_path / "alpha"
    _write_package(alpha, "alpha", "\n[test.dependencies]\n" + entry("bravo"))
    _write_package(
        tmp_path / "bravo",
        "bravo",
        "\n[dependencies]\n" + entry("charlie") + "\n[test.dependencies]\n" + entry("delta"),
    )
    _write_package(tmp_path / "charlie", "charlie")
    _write_package(tmp_path / "delta", "delta")
    (alpha / "tests").mkdir()
    (alpha / "tests" / "entry.agl").write_text("", encoding="utf-8")
    return alpha


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        ("tests/entry.agl", ("alpha", "bravo", "charlie")),
        ("tests/unsaved.agl", ("alpha", "bravo", "charlie")),
        ("src/main.agl", ("alpha",)),
        ("tests", ("alpha",)),
        (".", ("alpha",)),
    ],
)
def test_discovery_follows_the_seed_test_dependencies_for_a_test_module_only(
    tmp_path: Path, anchor: str, expected: tuple[str, ...]
) -> None:
    alpha = _write_test_dependency_packages(tmp_path)

    packages = discover_development_packages(global_store(home=tmp_path / "home"), alpha / anchor)

    assert tuple(package.manifest.name for package in packages) == expected
