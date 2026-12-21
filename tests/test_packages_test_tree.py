"""A package's test tree: module identity, mounting, wildcards, and import rules.

``<package>/tests/x.agl`` is the package-owned module ``<package>/tests/x``,
importable only by the package's own test modules and by sources no package owns.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.cli as cli
from agnette.agl.modules.errors import (
    AmbiguousModule,
    ImportOfTestModuleError,
    ModuleNotFound,
    ModulePrefixNotFound,
)
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.modules.loader import ModuleGraph
from agnette.agl.modules.roots import RootSet, assemble_roots
from agnette.config.module_roots import select_stdlib_root
from agnette.packages.model import PackageInfo, owning_package
from agnette.packages.walk import in_nested_package, iter_module_files
from tests._package_helpers import package_info
from tests.agl.module_graph import load_graph

_UNIT = "def placeholder() -> unit = ()\n"


def _write(path: Path, source: str = _UNIT) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _package(
    root: Path, name: str, *, dependencies: tuple[str, ...] = (), installed: bool = False
) -> PackageInfo:
    table = "".join(f'{dependency} = "1"\n' for dependency in dependencies)
    _write(
        root / "package.toml",
        f'[package]\nname = "{name}"\nversion = "1.0.0"\n'
        + (f"\n[dependencies]\n{table}" if dependencies else ""),
    )
    (root / "src").mkdir(exist_ok=True)
    info = package_info(root)
    return PackageInfo(info.root, info.manifest, installed=installed)


def _roots(
    tmp_path: Path,
    *packages: PackageInfo,
    loose: tuple[Path, ...] = (),
    stdlib_root: Path | None = None,
) -> RootSet:
    return assemble_roots(
        invocation_root=None,
        stdlib_root=tmp_path / "absent-stdlib" if stdlib_root is None else stdlib_root,
        lib_root=None,
        configured=[],
        cli=[str(root) for root in loose],
        cwd=tmp_path,
        package_roots=packages,
    )


def _load(roots: RootSet, source: str, *, entry_path: Path | None = None) -> ModuleGraph:
    return load_graph(source, entry_path=entry_path, roots=roots, default_stdlib=False)


def _ids(graph: ModuleGraph) -> set[str]:
    return {module_id.path_str() for module_id in graph.modules if module_id != ENTRY_ID}


class TestModuleIdentity:
    def test_both_trees_map_in_both_directions(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")
        source = _write(package.root / "src" / "sub" / "a.agl")
        test = _write(package.root / "tests" / "sub" / "b.agl")

        assert package.test_root == package.root / "tests"
        assert package.module_id_segments(source) == ("demo", "sub", "a")
        assert package.module_path(("demo", "sub", "a")) == source
        assert package.module_id_segments(test) == ("demo", "tests", "sub", "b")
        assert package.module_path(("demo", "tests", "sub", "b")) == test
        assert package.module_path(("demo", "tests", "absent")) == (
            package.root / "tests" / "absent.agl"
        )
        assert package.module_path(("demo", "tests")) == package.root / "src" / "tests.agl"

    def test_a_tests_id_only_src_holds_maps_to_src(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")
        legacy = _write(package.root / "src" / "tests" / "x.agl")

        assert package.module_path(("demo", "tests", "x")) == legacy

        test = _write(package.root / "tests" / "x.agl")

        assert package.module_path(("demo", "tests", "x")) == test

    def test_a_file_outside_both_trees_has_no_identity(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")

        with pytest.raises(ValueError):
            package.module_id_segments(package.root / "assets" / "x.agl")
        with pytest.raises(ValueError):
            package.module_path(("demo",))

    def test_the_tree_decides_what_is_a_test_module(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")

        assert package.is_test_module(package.root / "tests" / "x.agl")
        assert not package.is_test_module(package.root / "src" / "tests" / "x.agl")
        assert not package.is_test_module(package.root / "src" / "x.agl")

    def test_the_innermost_tree_owns_a_file_under_nested_packages(self, tmp_path: Path) -> None:
        outer = _package(tmp_path / "outer", "outer")
        inner = _package(outer.root / "tests" / "fixture", "inner")
        packages = (outer, inner)

        assert owning_package(inner.root / "src" / "a.agl", packages) is inner
        assert owning_package(inner.root / "tests" / "a.agl", packages) is inner
        assert owning_package(outer.root / "tests" / "helpers.agl", packages) is outer
        assert owning_package(inner.root / "notes.agl", packages) is outer
        assert owning_package(outer.root / "assets" / "a.agl", packages) is None


class TestTestTreeWalk:
    def test_nested_packages_are_skipped(self, tmp_path: Path) -> None:
        tree = tmp_path / "tests"
        own = _write(tree / "package.toml", "")
        kept = [_write(tree / "a.agl"), _write(tree / "deep" / "b.agl")]
        _write(tree / "fixture" / "package.toml", "")
        nested = _write(tree / "fixture" / "src" / "c.agl")
        _write(tree / "notes.txt")
        (tree / "dir.agl").mkdir()

        assert own.exists()
        assert list(iter_module_files(tree)) == kept
        assert list(iter_module_files(tree, tree / "deep")) == kept[1:]
        assert list(iter_module_files(tree, tree / "fixture" / "src")) == []
        assert list(iter_module_files(tree, tree / "absent")) == []
        assert in_nested_package(nested, tree)
        assert not in_nested_package(kept[1], tree)


def _demo(tmp_path: Path) -> PackageInfo:
    package = _package(tmp_path / "demo", "demo")
    _write(package.root / "src" / "main.agl")
    _write(package.root / "tests" / "helpers.agl")
    _write(package.root / "tests" / "deep" / "more.agl")
    _write(package.root / "tests" / "fixture" / "package.toml", "")
    _write(package.root / "tests" / "fixture" / "src" / "inside.agl")
    return package


class TestResolution:
    def test_a_test_module_resolves_under_the_tests_segment(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)

        graph = _load(_roots(tmp_path, package), "import demo/tests/helpers")

        loaded = graph.modules[ModuleId.from_path("demo/tests/helpers")]
        assert loaded.path == package.test_root / "helpers.agl"
        assert graph.owner_of(loaded.module_id) == package.test_root

    def test_a_package_wildcard_covers_src_only(self, tmp_path: Path) -> None:
        graph = _load(_roots(tmp_path, _demo(tmp_path)), "import demo/*")

        assert _ids(graph) == {"demo/main"}

    def test_a_tests_wildcard_covers_the_test_tree_without_nested_packages(
        self, tmp_path: Path
    ) -> None:
        graph = _load(_roots(tmp_path, _demo(tmp_path)), "import demo/tests/*")

        assert _ids(graph) == {"demo/tests/helpers", "demo/tests/deep/more"}

    def test_a_tests_wildcard_may_name_a_test_module_or_subtree(self, tmp_path: Path) -> None:
        roots = _roots(tmp_path, _demo(tmp_path))

        assert _ids(_load(roots, "import demo/tests/deep/*")) == {"demo/tests/deep/more"}
        assert _ids(_load(roots, "import demo/tests/helpers/*")) == {"demo/tests/helpers"}

    def test_a_wildcard_does_not_reach_into_a_nested_package(self, tmp_path: Path) -> None:
        roots = _roots(tmp_path, _demo(tmp_path))

        with pytest.raises(ModulePrefixNotFound):
            _load(roots, "import demo/tests/fixture/*")

    def test_the_same_id_in_both_trees_is_ambiguous(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)
        _write(package.root / "src" / "tests" / "helpers.agl")
        roots = _roots(tmp_path, package)

        with pytest.raises(AmbiguousModule):
            _load(roots, "import demo/tests/helpers")
        with pytest.raises(AmbiguousModule):
            _load(roots, "import demo/tests/*")

    def test_a_standard_library_root_mounts_no_test_tree(self, tmp_path: Path) -> None:
        std = _package(tmp_path / "std", "std")
        _write(std.root / "tests" / "helpers.agl")

        with pytest.raises(ModuleNotFound):
            _load(_roots(tmp_path, stdlib_root=std.root), "import std/tests/helpers")


class TestImportRule:
    def test_test_modules_import_each_other_and_src(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)
        entry = _write(package.root / "tests" / "entry.agl")

        graph = _load(
            _roots(tmp_path, package),
            "import demo/main\nimport demo/tests/*",
            entry_path=entry,
        )

        assert graph.entry_id == ModuleId.from_path("demo/tests/entry")
        assert {"demo/main", "demo/tests/helpers"} <= _ids(graph)

    @pytest.mark.parametrize(
        "statement",
        ["import demo/tests/helpers", "import demo/tests/*", "export demo/tests/helpers"],
    )
    def test_src_cannot_import_a_test_module(self, tmp_path: Path, statement: str) -> None:
        package = _demo(tmp_path)
        _write(package.root / "src" / "uses.agl", statement)

        with pytest.raises(ImportOfTestModuleError):
            _load(_roots(tmp_path, package), "import demo/uses")

    def test_another_package_cannot_import_a_test_module(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)
        other = _package(tmp_path / "other", "other", dependencies=("demo",))
        _write(other.root / "tests" / "uses.agl", "import demo/tests/helpers")

        with pytest.raises(ImportOfTestModuleError):
            _load(_roots(tmp_path, package, other), "import other/tests/uses")

    def test_a_package_cannot_import_a_standard_library_test_module(self, tmp_path: Path) -> None:
        std = _package(tmp_path / "std", "std")
        _write(std.root / "tests" / "helpers.agl")
        other = _package(tmp_path / "other", "other")
        _write(other.root / "src" / "uses.agl", "import std/tests/helpers")

        with pytest.raises(ImportOfTestModuleError):
            _load(_roots(tmp_path, std, other, stdlib_root=std.root), "import other/uses")

    def test_sources_no_package_owns_are_unrestricted(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)
        roots = _roots(tmp_path, package)
        loose = _write(tmp_path / "loose" / "entry.agl")

        for entry_path in (None, loose):
            graph = _load(roots, "import demo/tests/helpers", entry_path=entry_path)
            assert "demo/tests/helpers" in _ids(graph)

    def test_an_installed_package_keeps_using_its_src_tests_directory(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "old", "old", installed=True)
        _write(package.root / "src" / "tests" / "x.agl")
        _write(package.root / "src" / "main.agl", "import old/tests/x")
        other = _package(tmp_path / "other", "other", dependencies=("old",))
        _write(other.root / "src" / "uses.agl", "import old/main\nimport old/tests/x")

        graph = _load(_roots(tmp_path, package, other), "import other/uses")

        assert "old/tests/x" in _ids(graph)

    def test_a_visibility_query_applies_the_rule(self, tmp_path: Path) -> None:
        package = _demo(tmp_path)
        graph = _load(_roots(tmp_path, package), "")
        helpers = ModuleId.from_path("demo/tests/helpers")

        assert graph.import_target(helpers, importer=package.module_root / "main.agl") is None
        assert graph.import_target(helpers, importer=package.test_root / "x.agl") == (
            package.test_root / "helpers.agl"
        )


def test_a_test_file_selects_its_standard_library_checkout(tmp_path: Path) -> None:
    std = _package(tmp_path / "std", "std")
    entry = _write(std.root / "tests" / "entry.agl")

    assert select_stdlib_root(home=tmp_path / "home", anchor=entry, env={}).root == std.root


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A development package ``demo`` in an isolated home, entered as the working directory."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = _package(tmp_path / "demo", "demo").root
    _write(root / "src" / "main.agl", "def double(x: int) -> int = x * 2\n")
    monkeypatch.chdir(root)
    return root


def _agm(*argv: str) -> Result:
    return CliRunner().invoke(get_command(cli.app), list(argv), catch_exceptions=False)


class TestCommands:
    def test_check_accepts_a_test_file_importing_src_and_test_modules(self, project: Path) -> None:
        _write(
            project / "tests" / "helpers.agl",
            "import demo/main::*\ndef four() -> int = double(2)\n",
        )
        _write(
            project / "tests" / "entry.agl",
            "import demo/main::*\nimport demo/tests/helpers::*\n"
            "def use() -> int = double(four())\n",
        )

        result = _agm("check", "tests/entry.agl")

        assert result.exit_code == 0, result.output

    def test_check_rejects_a_src_file_importing_a_test_module(self, project: Path) -> None:
        _write(project / "tests" / "helpers.agl")
        _write(project / "src" / "uses.agl", "import demo/tests/helpers\n")

        assert _agm("check", "src/uses.agl").exit_code == 1

    def test_a_package_wildcard_exposes_no_loaded_test_module(self, project: Path) -> None:
        _write(project / "tests" / "helpers.agl", "def hidden() -> int = 1\n")
        _write(project / "src" / "wild.agl", "import demo/*\ndef use() -> int = hidden()\n")
        _write(project / "tests" / "entry.agl", "import demo/tests/helpers\nimport demo/wild\n")

        assert _agm("check", "tests/entry.agl").exit_code == 1

    def test_resources_of_a_test_module_anchor_at_the_package_root(self, project: Path) -> None:
        _write(project / "data.txt", "from the root")
        _write(
            project / "tests" / "entry.agl",
            'import std/fs\nprogram def main() -> unit = print(fs::read(resource("data.txt")))\n',
        )

        result = _agm("exec", "--no-trace", "tests/entry.agl")

        assert result.exit_code == 0, result.output
        assert result.output == "from the root\n"

    def test_a_companion_beside_a_test_module_is_loaded(self, project: Path) -> None:
        _write(project / "tests" / "native.agl", "extern def answer() -> int\n")
        _write(project / "tests" / "native.py", "def answer():\n    return 42\n")
        _write(
            project / "tests" / "entry.agl",
            "import demo/tests/native::*\nprogram def main() -> unit = print(answer())\n",
        )

        result = _agm("exec", "--no-trace", "tests/entry.agl")

        assert result.exit_code == 0, result.output
        assert result.output == "42\n"

    def test_a_nested_package_under_tests_is_its_own_package(self, project: Path) -> None:
        fixture = _package(project / "tests" / "fixture", "fixture").root
        _write(fixture / "src" / "main.agl", "def one() -> int = 1\n")
        _write(fixture / "tests" / "entry.agl", "import fixture/main::*\ndef a() -> int = one()\n")
        _write(project / "tests" / "entry.agl", "import demo/tests/*\n")

        assert _agm("check", "tests/entry.agl").exit_code == 0
        assert _agm("check", "tests/fixture/tests/entry.agl").exit_code == 0

    def test_check_accepts_a_standard_library_test_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.delenv("AGM_STDLIB", raising=False)
        std = _package(tmp_path / "std", "std").root
        _write(std / "tests" / "helpers.agl", "def one() -> int = 1\n")
        _write(std / "tests" / "entry.agl", "import std/tests/helpers::*\ndef a() -> int = one()\n")
        monkeypatch.chdir(std)

        result = _agm("check", "--no-stdlib", "tests/entry.agl")

        assert result.exit_code == 0, result.output
