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
from agnette.agl import artifact_cache
from agnette.agl.modules.errors import (
    AmbiguousModule,
    ImportOfTestModuleError,
    ModuleNotFound,
    ModulePrefixNotFound,
    PackageImportVisibilityError,
)
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.modules.loader import ModuleGraph
from agnette.agl.modules.roots import RootSet, assemble_roots
from agnette.config.module_roots import select_stdlib_root
from agnette.core.path import display_path
from agnette.packages.model import PackageInfo, owning_package
from agnette.packages.walk import in_nested_package, iter_module_files
from tests._package_helpers import package_info, write_file, write_installed_package
from tests.agl.module_graph import load_graph

_UNIT = "def placeholder() -> unit = ()\n"


def _write(path: Path, source: str = _UNIT) -> Path:
    return write_file(path, source)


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

    def test_a_tests_id_maps_to_the_only_tree_holding_it(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")
        legacy = _write(package.root / "src" / "tests" / "x.agl")

        assert package.module_path(("demo", "tests", "x")) == legacy

        test = _write(package.root / "tests" / "x.agl")

        with pytest.raises(AmbiguousModule) as raised:
            package.module_path(("demo", "tests", "x"))
        assert raised.value.candidates == (legacy, test)

        legacy.unlink()

        assert package.module_path(("demo", "tests", "x")) == test

    def test_tests_linked_into_src_are_modules_of_src(self, tmp_path: Path) -> None:
        package = _package(tmp_path / "demo", "demo")
        module = _write(package.root / "src" / "tests" / "x.agl")
        (package.root / "tests").symlink_to(package.root / "src" / "tests")
        _write(package.root / "src" / "main.agl", "import demo/tests/x")

        assert not package.is_test_module(package.root / "tests" / "x.agl")
        assert package.module_path(("demo", "tests", "x")).resolve() == module
        assert "demo/tests/x" in _ids(_load(_roots(tmp_path, package), "import demo/main"))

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
        assert list(iter_module_files(tree / "absent")) == []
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


def _outcome(result: Result) -> tuple[int, str]:
    return result.exit_code, result.output


_PRINTS = 'program def main() -> unit = print("{0}")\n'


@pytest.mark.parametrize("argv", [("run-it",), ("exec", "--no-trace", "demo/tests/x::main")])
class TestReferencesIntoTestIds:
    """A registered command and an installed reference naming a ``<package>/tests/...`` id."""

    def _install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *trees: str) -> Path:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.chdir(tmp_path)
        module = write_installed_package(
            tmp_path / "home",
            "demo",
            source=_PRINTS.format("src"),
            commands={"run-it": "demo/tests/x::main"},
            module_path="tests/x",
        )
        root = module.parents[2]
        if "src" not in trees:
            module.unlink()
        if "tests" in trees:
            _write(root / "tests" / "x.agl", _PRINTS.format("tests"))
        return root

    @pytest.mark.parametrize("tree", ["src", "tests"])
    def test_the_only_tree_holding_the_id_runs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        argv: tuple[str, ...],
        tree: str,
    ) -> None:
        self._install(tmp_path, monkeypatch, tree)

        assert _outcome(_agm(*argv)) == (0, f"{tree}\n")

    def test_an_id_both_trees_hold_is_reported_as_ambiguous(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
    ) -> None:
        root = self._install(tmp_path, monkeypatch, "src", "tests")

        result = _agm(*argv)

        assert result.exit_code == 1
        assert result.stdout == ""
        for candidate in (root / "src" / "tests" / "x.agl", root / "tests" / "x.agl"):
            assert display_path(candidate) in result.stderr

    def test_an_id_neither_tree_holds_names_the_test_tree_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
    ) -> None:
        root = self._install(tmp_path, monkeypatch)

        result = _agm(*argv)

        assert result.exit_code == 1
        assert display_path(root / "tests" / "x.agl") in result.stderr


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
    def test_check_rejects_a_test_tree_instance_of_the_packages_trait_and_type(
        self, project: Path
    ) -> None:
        _write(
            project / "src" / "shapes.agl",
            "trait Display[A]\n  def display(x: A) -> text\nrecord Square\n  side: int\n",
        )
        _write(
            project / "tests" / "entry.agl",
            'import demo/shapes::*\ninstance Display[Square]\n  def display(x) = "square"\n',
        )

        result = _agm("check", "tests/entry.agl")

        assert result.exit_code == 1
        assert "'demo/shapes'" in result.stderr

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

    def test_a_cached_check_follows_a_directory_becoming_a_nested_package(
        self, project: Path
    ) -> None:
        _write(project / "tests" / "sub" / "y.agl", "def y() -> int = 1\n")
        _write(
            project / "tests" / "m.agl",
            "import demo/tests/*\nimport demo/tests/sub/y as q\ndef m() -> int = y::y()\n",
        )
        _write(project / "tests" / "entry.agl", "import demo/tests/m\n")
        artifact_cache.clear_retained_artifacts()
        assert _agm("check", "tests/entry.agl").exit_code == 0

        _write(project / "tests" / "sub" / "package.toml", "")

        assert _agm("check", "tests/entry.agl").exit_code == 1
        artifact_cache.clear_retained_artifacts()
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

    @pytest.mark.parametrize("command", [("check",), ("exec", "--no-trace")])
    @pytest.mark.parametrize("installed", [False, True], ids=["path", "store"])
    def test_a_test_file_uses_a_test_dependency(
        self, tmp_path: Path, project: Path, command: tuple[str, ...], installed: bool
    ) -> None:
        source = "def one() -> int = 1\n"
        if installed:
            write_installed_package(tmp_path / "home", "helper", source=source)
            requirement = '"1"'
        else:
            _write(_package(tmp_path / "helper", "helper").root / "src" / "main.agl", source)
            requirement = '{ version = "1", path = "../helper" }'
        manifest = project / "package.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8")
            + f"\n[test.dependencies]\nhelper = {requirement}\n",
            encoding="utf-8",
        )
        _write(project / "tests" / "shared.agl", "import helper/main::*\ndef a() -> int = one()\n")
        _write(
            project / "tests" / "entry.agl",
            "import helper/main::*\nimport demo/tests/shared::*\n"
            "program def main() -> unit = print(one() + a())\n",
        )

        result = _agm(*command, "tests/entry.agl")

        assert result.exit_code == 0, result.output


class TestTestDependencyVisibility:
    @pytest.mark.parametrize("tree", ["src", "tests"])
    def test_only_test_modules_see_test_dependencies(self, tmp_path: Path, tree: str) -> None:
        package = _package(tmp_path / "demo", "demo")
        manifest = package.root / "package.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + '\n[test.dependencies]\nhelper = "1"\n',
            encoding="utf-8",
        )
        package = package_info(package.root)
        helper = _package(tmp_path / "helper", "helper")
        _write(helper.root / "src" / "main.agl")
        entry = _write(package.root / tree / "entry.agl")
        roots = _roots(tmp_path, package, helper)

        if tree == "tests":
            graph = _load(roots, "import helper/main", entry_path=entry)
            assert "helper/main" in _ids(graph)
        else:
            with pytest.raises(PackageImportVisibilityError):
                _load(roots, "import helper/main", entry_path=entry)
