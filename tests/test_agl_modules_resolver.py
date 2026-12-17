"""Tests for ModuleId→path resolution in src/agnette/agl/modules/resolver.py."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agnette.agl.modules.errors import AmbiguousModule, ModuleNotFound, ModulePrefixNotFound
from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.resolver import expand_wildcard, resolve_module
from agnette.agl.modules.roots import RootSet, assemble_roots
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.manifest import load_manifest
from agnette.packages.model import PackageInfo

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _roots(*paths: Path) -> RootSet:
    """Build a RootSet from canonical paths (must exist)."""
    return RootSet(roots=frozenset(paths))


def _make_module(root: Path, module_path: str) -> Path:
    """Write an empty .agl file for the given module path under root."""
    mid = ModuleId.from_path(module_path)
    path = root / mid.relpath().replace("/", os.sep)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


def _mounted_package_roots(tmp_path: Path, *, also_loose: bool = False) -> RootSet:
    """Mount a package whose root also contains AgL files outside its module tree."""
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    package_root = tmp_path / "package"
    (package_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    manifest_path = package_root / "package.toml"
    manifest_path.write_text('[package]\nname = "demo"\nversion = "1.0.0"\n')
    package = PackageInfo(package_root, load_manifest(manifest_path))
    _make_module(package_root, "assets/rogue")
    _make_module(package_root, "demo")
    _make_module(package_root, "demo/main")
    _make_module(package.module_root, "main")
    _make_module(package.module_root, "sub/deep")
    return assemble_roots(
        invocation_root=invocation,
        stdlib_root=tmp_path / "absent-stdlib",
        lib_root=None,
        configured=(),
        cli=(str(package_root),) if also_loose else (),
        cwd=tmp_path,
        package_roots=(package,),
    )


def _stdlib_roots(tmp_path: Path) -> RootSet:
    """Select a standard-library root holding one module and one stray file."""
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    stdlib_root = tmp_path / "stdlib"
    (stdlib_root / MODULE_TREE_DIRNAME).mkdir(parents=True)
    _make_module(stdlib_root / MODULE_TREE_DIRNAME, "prelude")
    _make_module(stdlib_root, "stray")
    return assemble_roots(
        invocation_root=invocation,
        stdlib_root=stdlib_root,
        lib_root=None,
        configured=(),
        cli=(),
        cwd=tmp_path,
    )


# ---------------------------------------------------------------------------
# resolve_module — basic lookup
# ---------------------------------------------------------------------------


class TestResolveModuleFound:
    def test_single_root_finds_module(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        root.mkdir()
        expected = _make_module(root, "foo/bar")
        result = resolve_module(ModuleId.from_path("foo/bar"), _roots(root))
        assert result == expected.resolve()

    def test_returns_canonical_path(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        root.mkdir()
        _make_module(root, "mymod")
        # Access through a symlinked root
        link = tmp_path / "link"
        link.symlink_to(root)
        result = resolve_module(ModuleId.from_path("mymod"), _roots(link))
        assert result == (root / "mymod.agl").resolve()

    def test_finds_module_in_one_of_multiple_roots(self, tmp_path: Path) -> None:
        root_a = tmp_path / "a"
        root_b = tmp_path / "b"
        root_a.mkdir()
        root_b.mkdir()
        _make_module(root_b, "util/helper")
        result = resolve_module(ModuleId.from_path("util/helper"), _roots(root_a, root_b))
        assert result == (root_b / "util" / "helper.agl").resolve()

    def test_same_file_via_two_roots_counts_once(self, tmp_path: Path) -> None:
        """Duplicate/symlinked roots that resolve to the same canonical file → ok."""
        root = tmp_path / "lib"
        root.mkdir()
        _make_module(root, "foo")
        # Add a symlink root that points to the same directory
        link = tmp_path / "link"
        link.symlink_to(root)
        # Both roots resolve to the same canonical file → exactly one → ok
        result = resolve_module(ModuleId.from_path("foo"), _roots(root, link))
        assert result == (root / "foo.agl").resolve()


class TestPackageMounts:
    """A mounted package resolves ``<name>/<rest>`` inside its module tree."""

    def test_a_mounted_module_resolves_under_the_package_name(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path)
        module_root = (tmp_path / "package" / MODULE_TREE_DIRNAME).resolve()

        assert resolve_module(ModuleId.from_path("demo/main"), roots) == module_root / "main.agl"
        assert (
            resolve_module(ModuleId.from_path("demo/sub/deep"), roots)
            == module_root / "sub" / "deep.agl"
        )

    def test_a_file_beside_the_module_tree_is_not_a_module(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path)

        with pytest.raises(ModuleNotFound):
            resolve_module(ModuleId.from_path("assets/rogue"), roots)
        with pytest.raises(ModuleNotFound):
            resolve_module(ModuleId.from_path("demo"), roots)

    def test_a_loose_root_over_a_package_root_makes_its_own_tree_ambiguous(
        self, tmp_path: Path
    ) -> None:
        # The package root holds a directory named after the package; supplying
        # that root loosely makes its files modules too, and the same id then
        # names two distinct files.
        roots = _mounted_package_roots(tmp_path, also_loose=True)

        with pytest.raises(AmbiguousModule):
            resolve_module(ModuleId.from_path("demo/main"), roots)

    def test_not_found_lists_the_searched_module_trees(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path)

        with pytest.raises(ModuleNotFound) as exc_info:
            resolve_module(ModuleId.from_path("demo/absent"), roots)

        assert exc_info.value.searched_roots == (
            (tmp_path / "invocation").resolve(),
            (tmp_path / "package" / MODULE_TREE_DIRNAME).resolve(),
        )

    def test_not_found_names_the_file_tried_under_each_root(self, tmp_path: Path) -> None:
        """A mount is searched for the path below its name, a loose root for the whole id."""
        roots = _mounted_package_roots(tmp_path)

        with pytest.raises(ModuleNotFound) as exc_info:
            resolve_module(ModuleId.from_path("demo/absent"), roots)

        tried = (
            (tmp_path / "invocation").resolve() / "demo" / "absent.agl",
            (tmp_path / "package" / MODULE_TREE_DIRNAME).resolve() / "absent.agl",
        )
        assert exc_info.value.tried == tried
        assert all(str(path) in str(exc_info.value) for path in tried)

    def test_not_found_lists_only_the_roots_that_were_searched(self, tmp_path: Path) -> None:
        # Nothing mounts "assets", so only the loose invocation root is
        # searched -- and no module tree may be named as if it had been.
        roots = _mounted_package_roots(tmp_path)

        with pytest.raises(ModuleNotFound) as exc_info:
            resolve_module(ModuleId.from_path("assets/absent"), roots)

        assert exc_info.value.searched_roots == ((tmp_path / "invocation").resolve(),)


class TestStandardLibraryMount:
    """The selected standard-library root mounts ``std`` and nothing else."""

    def test_std_resolves_inside_the_library_module_tree(self, tmp_path: Path) -> None:
        roots = _stdlib_roots(tmp_path)

        assert (
            resolve_module(ModuleId.from_path("std/prelude"), roots)
            == (tmp_path / "stdlib" / MODULE_TREE_DIRNAME / "prelude.agl").resolve()
        )

    def test_the_library_root_is_not_loose(self, tmp_path: Path) -> None:
        roots = _stdlib_roots(tmp_path)

        with pytest.raises(ModuleNotFound):
            resolve_module(ModuleId.from_path("stray"), roots)


class TestResolveModuleNotFound:
    def test_not_found_lists_every_searched_root_and_tried_file(self, tmp_path: Path) -> None:
        root_a = tmp_path / "a"
        root_b = tmp_path / "b"
        root_a.mkdir()
        root_b.mkdir()

        with pytest.raises(ModuleNotFound) as exc_info:
            resolve_module(ModuleId.from_path("absent"), _roots(root_a, root_b))

        assert exc_info.value.module_id == ModuleId.from_path("absent")
        assert exc_info.value.searched_roots == (root_a, root_b)
        assert exc_info.value.tried == (root_a / "absent.agl", root_b / "absent.agl")

    def test_a_directory_named_like_a_module_file_is_not_a_module(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        (root / "x.agl").mkdir(parents=True)

        with pytest.raises(ModuleNotFound):
            resolve_module(ModuleId.from_path("x"), _roots(root))

    def test_a_directory_named_like_a_mounted_module_file_is_not_a_module(
        self, tmp_path: Path
    ) -> None:
        roots = _mounted_package_roots(tmp_path)
        (tmp_path / "package" / MODULE_TREE_DIRNAME / "box.agl").mkdir()

        with pytest.raises(ModuleNotFound):
            resolve_module(ModuleId.from_path("demo/box"), roots)

    @pytest.mark.parametrize("module_path", ["foo", "other/x"])
    def test_no_root_and_no_mount_tries_no_file(self, module_path: str) -> None:
        with pytest.raises(ModuleNotFound) as exc_info:
            resolve_module(ModuleId.from_path(module_path), RootSet(roots=frozenset()))

        assert (exc_info.value.searched_roots, exc_info.value.tried) == ((), ())


class TestResolveModuleAmbiguous:
    def test_ambiguous_error_lists_the_sorted_canonical_candidates(self, tmp_path: Path) -> None:
        root_a = tmp_path / "a"
        root_b = tmp_path / "b"
        root_a.mkdir()
        root_b.mkdir()
        first = _make_module(root_a, "shared/util")
        second = _make_module(root_b, "shared/util")

        with pytest.raises(AmbiguousModule) as exc_info:
            resolve_module(ModuleId.from_path("shared/util"), _roots(root_b, root_a))

        assert exc_info.value.candidates == (first.resolve(), second.resolve())

    def test_a_directory_named_like_a_module_file_does_not_make_it_ambiguous(
        self, tmp_path: Path
    ) -> None:
        root_a = tmp_path / "a"
        root_b = tmp_path / "b"
        (root_a / "x.agl").mkdir(parents=True)
        module = _make_module(root_b, "x")

        assert resolve_module(ModuleId.from_path("x"), _roots(root_a, root_b)) == module.resolve()


# ---------------------------------------------------------------------------
# expand_wildcard
# ---------------------------------------------------------------------------


class TestExpandWildcard:
    def test_a_package_wildcard_spans_its_whole_module_tree(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path)
        module_root = (tmp_path / "package" / MODULE_TREE_DIRNAME).resolve()

        with pytest.raises(ModulePrefixNotFound):
            expand_wildcard(("assets",), roots)
        assert expand_wildcard(("demo",), roots) == {
            ModuleId.from_path("demo/main"): module_root / "main.agl",
            ModuleId.from_path("demo/sub/deep"): module_root / "sub" / "deep.agl",
        }

    def test_a_wildcard_below_the_package_name_spans_that_subtree(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path)
        module_root = (tmp_path / "package" / MODULE_TREE_DIRNAME).resolve()
        _make_module(module_root, "sub")

        assert expand_wildcard(("demo", "sub"), roots) == {
            ModuleId.from_path("demo/sub"): module_root / "sub.agl",
            ModuleId.from_path("demo/sub/deep"): module_root / "sub" / "deep.agl",
        }

    def test_a_standard_library_wildcard_stays_inside_the_module_tree(self, tmp_path: Path) -> None:
        roots = _stdlib_roots(tmp_path)

        assert expand_wildcard(("std",), roots) == {
            ModuleId.from_path("std/prelude"): (
                tmp_path / "stdlib" / MODULE_TREE_DIRNAME / "prelude.agl"
            ).resolve()
        }

    def test_explicit_loose_root_still_exposes_all_files(self, tmp_path: Path) -> None:
        roots = _mounted_package_roots(tmp_path, also_loose=True)

        module_id = ModuleId.from_path("assets/rogue")
        assert resolve_module(module_id, roots).name == "rogue.agl"
        assert expand_wildcard(("assets",), roots) == {
            module_id: (tmp_path / "package" / "assets" / "rogue.agl").resolve()
        }

    def test_a_loose_root_over_a_package_root_makes_its_wildcard_ambiguous(
        self, tmp_path: Path
    ) -> None:
        roots = _mounted_package_roots(tmp_path, also_loose=True)

        with pytest.raises(AmbiguousModule):
            expand_wildcard(("demo",), roots)

    @pytest.mark.parametrize(
        ("prefix", "files", "expected"),
        [
            (("foo",), ["foo/bar"], ["foo/bar"]),
            (("ns",), ["ns/sub/deep", "ns/direct"], ["ns/direct", "ns/sub/deep"]),
            (("mylib",), ["mylib/util", "mylib"], ["mylib", "mylib/util"]),
            (("pkg",), ["pkg/z", "pkg/a", "pkg/m"], ["pkg/a", "pkg/m", "pkg/z"]),
            (("a", "b"), ["a/b/d", "a/b/c", "a/x"], ["a/b/c", "a/b/d"]),
            (("foo",), ["foobar", "foo/real"], ["foo/real"]),
        ],
        ids=["single", "subtree", "prefix-file", "ordered", "multi-segment", "no-sibling"],
    )
    def test_expansion_is_the_prefix_module_and_its_subtree_in_id_order(
        self, tmp_path: Path, prefix: tuple[str, ...], files: list[str], expected: list[str]
    ) -> None:
        root = tmp_path / "lib"
        root.mkdir()
        paths = {name: _make_module(root, name).resolve() for name in files}

        result = expand_wildcard(prefix, _roots(root))

        assert list(result.items()) == [
            (ModuleId.from_path(name), paths[name]) for name in expected
        ]

    def test_wildcard_spans_multiple_roots_in_id_order(self, tmp_path: Path) -> None:
        root_a, root_b = tmp_path / "a", tmp_path / "b"
        root_a.mkdir()
        root_b.mkdir()
        y = _make_module(root_a, "pkg/y").resolve()
        x = _make_module(root_b, "pkg/x").resolve()

        assert list(expand_wildcard(("pkg",), _roots(root_a, root_b)).items()) == [
            (ModuleId.from_path("pkg/x"), x),
            (ModuleId.from_path("pkg/y"), y),
        ]

    def test_empty_wildcard_raises_prefix_not_found(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        root.mkdir()
        _make_module(root, "other/mod")

        with pytest.raises(ModulePrefixNotFound):
            expand_wildcard(("nosuchprefix",), _roots(root))

    def test_ambiguous_id_across_roots_raises_ambiguous(self, tmp_path: Path) -> None:
        root_a, root_b = tmp_path / "a", tmp_path / "b"
        root_a.mkdir()
        root_b.mkdir()
        _make_module(root_a, "ns/clash")
        _make_module(root_b, "ns/clash")

        with pytest.raises(AmbiguousModule):
            expand_wildcard(("ns",), _roots(root_a, root_b))

    def test_same_canonical_file_via_symlinked_roots_is_not_ambiguous(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        root.mkdir()
        module = _make_module(root, "x/mod").resolve()
        link = tmp_path / "link"
        link.symlink_to(root)

        assert expand_wildcard(("x",), _roots(root, link)) == {ModuleId.from_path("x/mod"): module}

    def test_a_directory_named_like_a_module_file_is_not_expanded(self, tmp_path: Path) -> None:
        root = tmp_path / "lib"
        (root / "ns" / "subdir.agl").mkdir(parents=True)
        real = _make_module(root, "ns/real").resolve()

        assert expand_wildcard(("ns",), _roots(root)) == {ModuleId.from_path("ns/real"): real}
