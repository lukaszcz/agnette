"""Tests for load_module_roots in src/agnette/config/module_roots.py."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import IO

import pytest
import semver

import agnette.packages.distribution as distribution_module
import agnette.packages.install as install_module
import agnette.packages.model as model_module
import agnette.packages.stdlib as stdlib_module
import agnette.stdlib_locator as stdlib_locator
from agnette.config.general import ConfigKeyError
from agnette.config.module_roots import (
    ModuleRootsConfig,
    StdlibResolutionError,
    StdlibVersionMismatchError,
    load_module_roots,
    resolve_lib_root,
    select_stdlib_root,
)
from agnette.core import dry_run, fs
from agnette.packages.activation import ActivationIndex, ActivePackage, write_activation_index
from agnette.packages.distribution import DistributionError
from agnette.packages.install import refresh_managed_stdlib
from agnette.packages.manifest import ManifestError
from agnette.packages.record import RECORD_NAME, RecordError, read_record, write_record
from agnette.packages.store import global_store
from agnette.version import AGM_VERSION
from tests._package_helpers import install_directory, write_installed_package

_REPO_ROOT = Path(__file__).resolve().parents[1]
_STD = semver.Version.parse(AGM_VERSION)


class TestModuleRootsConfigConstruction:
    def test_no_lib_root_no_extras(self) -> None:
        cfg = ModuleRootsConfig(lib_root=None, extra=())
        assert cfg.lib_root is None
        assert cfg.extra == ()

    def test_with_lib_root(self, tmp_path: Path) -> None:
        cfg = ModuleRootsConfig(lib_root=("~/.agm/lib", tmp_path), extra=())
        assert cfg.lib_root == ("~/.agm/lib", tmp_path)

    def test_frozen(self, tmp_path: Path) -> None:
        cfg = ModuleRootsConfig(lib_root=None, extra=())
        with pytest.raises((AttributeError, TypeError)):
            setattr(cfg, "lib_root", ("foo", tmp_path))


class TestLoadModuleRootsDefaults:
    def test_no_config_files_returns_none_lib_root_and_empty_extra(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is None
        assert cfg.extra == ()

    def test_default_lib_root_absent_when_no_config(self, tmp_path: Path) -> None:
        """The default ~/.agm/lib is applied by the assembler caller, not load_module_roots."""
        home = tmp_path / "home"
        home.mkdir()
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is None


class TestLoadModuleRootsFromHomeConfig:
    def test_lib_root_from_home_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        config_file = home / ".agm" / "config.toml"
        config_file.write_text('[modules]\nlib_root = "/usr/local/agm/lib"\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is not None
        raw, origin = cfg.lib_root
        assert raw == "/usr/local/agm/lib"
        # origin is the directory of the config file
        assert origin == config_file.parent

    def test_extra_roots_from_home_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        config_file = home / ".agm" / "config.toml"
        config_file.write_text('[modules]\nroots = ["/extra/lib1", "/extra/lib2"]\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert len(cfg.extra) == 2
        raw0, origin0 = cfg.extra[0]
        raw1, origin1 = cfg.extra[1]
        assert raw0 == "/extra/lib1"
        assert raw1 == "/extra/lib2"
        assert origin0 == config_file.parent
        assert origin1 == config_file.parent

    def test_relative_lib_root_origin_is_config_dir(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        config_file = home / ".agm" / "config.toml"
        config_file.write_text('[modules]\nlib_root = "mylib"\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is not None
        raw, origin = cfg.lib_root
        assert raw == "mylib"
        # Caller must resolve relative paths against this origin
        assert origin == home / ".agm"

    def test_relative_extra_root_origin_is_config_dir(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        config_file = home / ".agm" / "config.toml"
        config_file.write_text('[modules]\nroots = ["./local_lib"]\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert len(cfg.extra) == 1
        raw, origin = cfg.extra[0]
        assert raw == "./local_lib"
        assert origin == home / ".agm"


class TestLoadModuleRootsFromProjectConfig:
    def test_lib_root_from_project_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        proj_dir = tmp_path / "proj"
        config_dir = proj_dir / "config"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        config_file.write_text('[modules]\nlib_root = "/proj/lib"\n')
        cfg = load_module_roots(home=home, proj_dir=proj_dir, cwd=tmp_path)
        assert cfg.lib_root is not None
        raw, origin = cfg.lib_root
        assert raw == "/proj/lib"
        assert origin == config_dir

    def test_project_config_overrides_home_lib_root(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[modules]\nlib_root = "/home/lib"\n')
        proj_dir = tmp_path / "proj"
        config_dir = proj_dir / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('[modules]\nlib_root = "/proj/lib"\n')
        cfg = load_module_roots(home=home, proj_dir=proj_dir, cwd=tmp_path)
        # Project overrides home (same key, last-write-wins via merge)
        assert cfg.lib_root is not None
        raw, _ = cfg.lib_root
        assert raw == "/proj/lib"

    def test_project_extra_roots_use_project_config_dir_as_origin(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        proj_dir = tmp_path / "proj"
        config_dir = proj_dir / "config"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        config_file.write_text('[modules]\nroots = ["../extra"]\n')
        cfg = load_module_roots(home=home, proj_dir=proj_dir, cwd=tmp_path)
        assert len(cfg.extra) == 1
        raw, origin = cfg.extra[0]
        assert raw == "../extra"
        assert origin == config_dir


class TestLoadModuleRootsFromCwdConfig:
    def test_lib_root_from_cwd_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        agm_dir = tmp_path / ".agm"
        agm_dir.mkdir()
        config_file = agm_dir / "config.toml"
        config_file.write_text('[modules]\nlib_root = "/cwd/lib"\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is not None
        raw, origin = cfg.lib_root
        assert raw == "/cwd/lib"
        assert origin == agm_dir

    def test_cwd_config_extra_roots_use_agm_dir_as_origin(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        agm_dir = tmp_path / ".agm"
        agm_dir.mkdir()
        config_file = agm_dir / "config.toml"
        config_file.write_text('[modules]\nroots = ["local_lib"]\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert len(cfg.extra) == 1
        raw, origin = cfg.extra[0]
        assert raw == "local_lib"
        assert origin == agm_dir


class TestLoadModuleRootsLayering:
    def test_extra_roots_accumulated_across_layers(self, tmp_path: Path) -> None:
        """Extra roots from home + project configs are both included."""
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[modules]\nroots = ["/home/lib"]\n')
        proj_dir = tmp_path / "proj"
        config_dir = proj_dir / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('[modules]\nroots = ["/proj/lib"]\n')
        cfg = load_module_roots(home=home, proj_dir=proj_dir, cwd=tmp_path)
        raws = [r for r, _ in cfg.extra]
        assert "/home/lib" in raws
        assert "/proj/lib" in raws

    def test_no_modules_section_gives_no_roots(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text("[exec]\nstrict-json = true\n")
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is None
        assert cfg.extra == ()

    def test_empty_roots_list_gives_no_extras(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text("[modules]\nroots = []\n")
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.extra == ()

    def test_whitespace_only_roots_entry_is_skipped(self, tmp_path: Path) -> None:
        """A roots entry that is whitespace-only is ignored, same as an empty string."""
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[modules]\nroots = ["  ", "/real/path"]\n')
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        # Only the non-whitespace entry survives
        assert len(cfg.extra) == 1
        raw, _ = cfg.extra[0]
        assert raw == "/real/path"


class TestResolveLibRoot:
    """Tests for resolve_lib_root — ensures expanduser and path resolution are correct."""

    def test_tilde_prefixed_lib_root_is_expanded(self, tmp_path: Path) -> None:
        """Regression: a ~-prefixed lib_root must use expanduser, not treated as relative."""
        import os

        origin = tmp_path / "config"
        cfg = ModuleRootsConfig(lib_root=("~/mylib", origin), extra=())
        result = resolve_lib_root(cfg)
        # ~/mylib must expand to an absolute path rooted at the real home dir.
        expected = Path(os.path.expanduser("~/mylib"))
        assert result == expected
        assert result.is_absolute()
        # Must NOT be treated as a path relative to the origin directory.
        assert result != origin / "~/mylib"

    def test_interpolates_lib_root_and_extra_roots_leniently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        config_dir = home / ".agm"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text(
            '[modules]\nlib_root = "%{PROJ}/lib"\nroots = ["%{PROJ}/a", "plain/b", "%{MISSING}"]\n'
        )
        monkeypatch.setenv("PROJ", str(tmp_path / "project"))

        config = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)

        assert resolve_lib_root(config) == tmp_path / "project" / "lib"
        assert [raw for raw, _ in config.extra] == [
            str(tmp_path / "project" / "a"),
            "plain/b",
            "%{MISSING}",
        ]

    def test_absolute_lib_root_returned_as_is(self, tmp_path: Path) -> None:
        abs_path = tmp_path / "absolute" / "lib"
        cfg = ModuleRootsConfig(lib_root=(str(abs_path), tmp_path / "config"), extra=())
        result = resolve_lib_root(cfg)
        assert result == abs_path

    def test_relative_lib_root_resolved_against_origin(self, tmp_path: Path) -> None:
        origin = tmp_path / "config"
        cfg = ModuleRootsConfig(lib_root=("mylib", origin), extra=())
        result = resolve_lib_root(cfg)
        assert result == origin / "mylib"

    def test_none_lib_root_returns_default_agm_lib(self) -> None:
        """When no lib_root is configured, the default ~/.agm/lib path is returned."""
        import os

        cfg = ModuleRootsConfig(lib_root=None, extra=())
        result = resolve_lib_root(cfg)
        assert result == Path(os.path.expanduser("~/.agm/lib"))
        assert result.is_absolute()


class TestResolveStdlibRoot:
    def test_matching_active_store_stdlib_is_selected(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

    def test_same_version_store_stdlib_with_different_content_is_bypassed(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        """A stale installed copy at the running version never shadows the shipped tree."""
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        (store_stdlib / "stale_only.txt").write_text("old", encoding="utf-8")
        write_record(store_stdlib)

        selection = select_stdlib_root(home=home, env={})

        assert selection.root == _REPO_ROOT / "packages" / "stdlib"
        assert selection.installed

    def test_edited_store_stdlib_is_bypassed_until_reinstalled(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        first = next(store_stdlib.rglob("*.agl"))
        first.write_text("changed", encoding="utf-8")
        write_record(store_stdlib)
        assert select_stdlib_root(home=home, env={}).root != store_stdlib.resolve()

        shutil.rmtree(store_stdlib)
        install_store_stdlib(global_store(home=home, env={}))
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

    def test_store_stdlib_without_a_readable_record_is_bypassed(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        (store_stdlib / RECORD_NAME).unlink()

        assert select_stdlib_root(home=home, env={}).root == _REPO_ROOT / "packages" / "stdlib"

    @pytest.mark.parametrize("metadata", ["record", "signature", "source-manifest"])
    def test_store_stdlib_does_not_read_fifo_metadata(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        metadata: str,
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store)
        assert _prime(home, monkeypatch) == installed.resolve()
        fifo = {
            "record": installed / RECORD_NAME,
            "signature": store.shipped_signature_path("std", _STD),
            "source-manifest": store.source_manifest_digest_path("std", _STD),
        }[metadata]
        fifo.unlink()
        os.mkfifo(fifo)
        read_text = fs.read_text

        def read_without_blocking(path: Path, *, encoding: str = "utf-8") -> str:
            assert path != fifo, "reading the FIFO would block"
            return read_text(path, encoding=encoding)

        monkeypatch.setattr(fs, "read_text", read_without_blocking)
        expected = (
            installed.resolve() if metadata == "signature" else stdlib_locator.shipped_stdlib_root()
        )
        assert select_stdlib_root(home=home, env={}).root == expected

    def test_selecting_without_a_store_copy_loads_no_distribution_machinery(
        self, tmp_path: Path
    ) -> None:
        """An empty store costs no hashing, so the hashing imports stay lazy."""
        probe = (
            "import sys, pathlib\n"
            "from agnette.packages.stdlib import select_std_package\n"
            "from agnette.packages.store import global_store\n"
            f"select_std_package(global_store(home=pathlib.Path({str(tmp_path)!r}), env={{}}))\n"
            "assert 'pathspec' not in sys.modules\n"
        )

        subprocess.run([sys.executable, "-c", probe], check=True)

    def test_the_installers_own_store_copy_is_served(self, tmp_path: Path) -> None:
        """The selector and ``refresh_managed_stdlib`` agree on the content identity."""
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        refresh_managed_stdlib(store, _REPO_ROOT / "packages" / "stdlib")

        selection = select_stdlib_root(home=home, env={})

        assert (
            selection.root
            == store.canonical_package_path("std", semver.Version.parse(AGM_VERSION)).resolve()
        )

    def test_a_refreshed_stdlib_with_a_crlf_source_manifest_is_served(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        manifest = (
            f'[package]\r\nname = "std"\r\nversion = "{AGM_VERSION}"\r\n'
            'description = """First line\r\nSecond line"""\r\n'
        )
        installed = install_store_stdlib(
            global_store(home=home, env={}), files={"package.toml": manifest}
        )

        assert select_stdlib_root(home=home, env={}).root == installed.resolve()

    def test_a_shipped_tree_with_cache_residue_still_matches_its_installed_copy(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}),
            files={"src/__pycache__/residue.pyc": "x", "src/probe.agl": "def p() -> int = 1\n"},
        )

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

    def test_editing_the_shipped_tree_invalidates_a_long_lived_process_cache(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

        (shipped / "src" / "probe.agl").write_text("def p() -> int = 22\n", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == shipped

    @pytest.mark.parametrize(
        ("target", "name", "error"),
        [
            (distribution_module, "distribution_files", DistributionError),
            (stdlib_module, "file_digest", RecordError),
        ],
    )
    def test_an_unhashable_shipped_tree_is_a_resolution_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        target: ModuleType,
        name: str,
        error: type[ValueError],
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(
            global_store(home=home, env={}), files={"src/e.agl": "def e() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        (shipped / "src" / "e.agl").write_text("def e() -> int = 11\n", encoding="utf-8")

        def fail(*_: object) -> None:
            raise error("unreadable")

        monkeypatch.setattr(target, name, fail)

        with pytest.raises(StdlibResolutionError):
            select_stdlib_root(home=home, env={})

    def test_editing_only_the_shipped_manifest_bypasses_the_installed_copy(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

        manifest = shipped / "package.toml"
        manifest.write_text(manifest.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_store_manifest_changed_with_matching_record_is_bypassed(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        installed = install_store_stdlib(global_store(home=home, env={}))
        assert select_stdlib_root(home=home, env={}).root == installed.resolve()
        manifest = installed / "package.toml"
        manifest.write_text(manifest.read_text() + 'description = "changed"\n')
        write_record(installed)

        assert select_stdlib_root(home=home, env={}).root == stdlib_locator.shipped_stdlib_root()

    def test_old_signature_cannot_validate_a_changed_manifest(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store)
        shipped = stdlib_locator.shipped_stdlib_root()
        manifest = installed / "package.toml"
        manifest.write_text(manifest.read_text() + 'description = "changed"\n')
        write_record(installed)
        signature, _ = stdlib_module._signature_text(
            store,
            _STD,
            shipped,
            stdlib_module._tree_signature(shipped),
            stdlib_module._tree_signature(installed),
        )
        legacy = json.loads(signature)
        legacy["version"] = 4
        store.shipped_signature_path("std", _STD).write_text(json.dumps(legacy))

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_unrenderable_shipped_manifest_is_a_resolution_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(global_store(home=home, env={}))

        def fail(_: Path, **_options: bool) -> None:
            raise ManifestError("cannot load")

        monkeypatch.setattr(model_module, "load_manifest_with_bytes", fail)
        with pytest.raises(StdlibResolutionError):
            select_stdlib_root(home=home, env={})

    def test_manifest_edit_during_refresh_bypasses_the_installed_copy(
        self, tmp_path: Path, copy_stdlib: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shipped = copy_stdlib(tmp_path / "shipped")
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: shipped)
        original = install_module.materialize_distribution

        def edit_after_staging(
            source: Path, manifest: install_module.PackageManifest, target: Path
        ) -> None:
            original(source, manifest, target)
            path = shipped / "package.toml"
            path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

        monkeypatch.setattr(install_module, "materialize_distribution", edit_after_staging)
        home = tmp_path / "home"
        refresh_managed_stdlib(global_store(home=home, env={}), shipped)

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_manifest_edit_during_directory_install_bypasses_the_installed_copy(
        self, tmp_path: Path, copy_stdlib: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shipped = copy_stdlib(tmp_path / "shipped")
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: shipped)
        original = install_module.materialize_distribution

        def edit_during_staging(
            source: Path, manifest: install_module.PackageManifest, target: Path
        ) -> None:
            path = shipped / "package.toml"
            path.write_text(path.read_text(encoding="utf-8") + '\ndescription = "changed"\n')
            original(source, manifest, target)

        monkeypatch.setattr(install_module, "materialize_distribution", edit_during_staging)
        home = tmp_path / "home"
        install_directory(shipped, home=home, env={})

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_a_store_copy_without_a_recorded_source_manifest_is_bypassed(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        install_store_stdlib(store)
        store.source_manifest_digest_path("std", semver.Version.parse(AGM_VERSION)).unlink()

        assert select_stdlib_root(home=home, env={}).root == _REPO_ROOT / "packages" / "stdlib"

    def test_renaming_a_shipped_file_bypasses_the_installed_copy(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

        (shipped / "src" / "probe.agl").rename(shipped / "src" / "renamed.agl")

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_swapping_a_shipped_file_for_another_of_the_same_size_bypasses_the_copy(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        """Same file count, same size, older mtime: only the path set differs."""
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

        original = shipped / "src" / "probe.agl"
        swapped = shipped / "src" / "other.agl"
        stamp = original.stat().st_mtime_ns
        original.unlink()
        swapped.write_text("def p() -> int = 1\n", encoding="utf-8")
        os.utime(swapped, ns=(stamp, stamp))

        assert select_stdlib_root(home=home, env={}).root == shipped

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
    def test_an_unreadable_shipped_directory_is_a_resolution_error(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(
            global_store(home=home, env={}), files={"src/sub/probe.agl": "def p() -> int = 1\n"}
        )
        locked = stdlib_locator.shipped_stdlib_root() / "src" / "sub"
        locked.chmod(0)
        try:
            with pytest.raises(StdlibResolutionError):
                select_stdlib_root(home=home, env={})
        finally:
            locked.chmod(0o755)

    def test_a_file_added_to_the_shipped_tree_bypasses_the_installed_copy(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

        (shipped / "src" / "added.agl").write_text("def a() -> int = 1\n", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_incompatible_active_store_stdlib_requires_the_managed_refresh(
        self, tmp_path: Path
    ) -> None:
        """An installed library with the legacy method registry cannot be selected."""
        home = tmp_path / "home"
        installed_version = "0.1.1"
        assert installed_version != AGM_VERSION
        write_installed_package(home, "std", version=installed_version)

        with pytest.raises(StdlibVersionMismatchError):
            select_stdlib_root(home=home, env={})

    def test_active_store_stdlib_version_mismatch_names_versions_and_remediation(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        installed_version = "0.0.1"
        write_installed_package(home, "std", version=installed_version)

        with pytest.raises(StdlibVersionMismatchError) as exc_info:
            select_stdlib_root(home=home, env={})

        message = str(exc_info.value)
        assert installed_version in message
        assert AGM_VERSION in message
        assert "just install" in message

    def test_missing_active_store_tree_falls_back_to_repo_checkout(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        write_activation_index(
            global_store(home=home, env={}),
            ActivationIndex({"std": ActivePackage(semver.Version.parse(AGM_VERSION))}),
        )

        assert select_stdlib_root(home=home, env={}).root == _REPO_ROOT / "packages" / "stdlib"

    def test_unreadable_active_store_stdlib_manifest_reports_a_resolution_error(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        (store_stdlib / "package.toml").write_text("not valid = [", encoding="utf-8")

        with pytest.raises(StdlibResolutionError, match="manifest"):
            select_stdlib_root(home=home, env={})

    def test_malformed_activation_is_a_stdlib_resolution_error(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        index_path = home / ".agm" / "packages" / "index.toml"
        index_path.parent.mkdir(parents=True)
        index_path.write_text("not valid = [", encoding="utf-8")

        with pytest.raises(StdlibResolutionError, match="activation"):
            select_stdlib_root(home=home, env={})

    def test_editable_active_stdlib_is_rejected(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        editable = tmp_path / "editable"
        editable.mkdir()
        write_activation_index(
            global_store(home=home, env={}),
            ActivationIndex(
                {"std": ActivePackage(semver.Version.parse(AGM_VERSION), editable=editable)}
            ),
        )

        with pytest.raises(StdlibResolutionError, match="editable"):
            select_stdlib_root(home=home, env={})

    def test_active_stdlib_store_path_rejects_a_symlink(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        store = home / ".agm" / "packages"
        target = tmp_path / "target"
        target.mkdir()
        store.mkdir(parents=True)
        (store / "std").symlink_to(target, target_is_directory=True)
        write_activation_index(
            global_store(home=home, env={}),
            ActivationIndex({"std": ActivePackage(semver.Version.parse(AGM_VERSION))}),
        )

        with pytest.raises(StdlibResolutionError, match="symlink"):
            select_stdlib_root(home=home, env={})

    def test_active_stdlib_store_path_must_be_a_directory(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        store_stdlib = home / ".agm" / "packages" / "std" / AGM_VERSION
        store_stdlib.parent.mkdir(parents=True)
        store_stdlib.touch()
        write_activation_index(
            global_store(home=home, env={}),
            ActivationIndex({"std": ActivePackage(semver.Version.parse(AGM_VERSION))}),
        )

        with pytest.raises(StdlibResolutionError, match="directory"):
            select_stdlib_root(home=home, env={})

    def test_active_stdlib_manifest_must_match_the_activation(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        (store_stdlib / "package.toml").write_text(
            '[package]\nname = "other"\nversion = "1.0.0"\n', encoding="utf-8"
        )

        with pytest.raises(StdlibResolutionError, match="declares 'other'"):
            select_stdlib_root(home=home, env={})

    def test_agm_stdlib_override_is_returned_unchecked(self, tmp_path: Path) -> None:
        synthetic_stdlib = tmp_path / "synthetic_stdlib"
        synthetic_stdlib.mkdir()

        result = select_stdlib_root(
            home=tmp_path / "home", env={"AGM_STDLIB": str(synthetic_stdlib)}
        ).root

        assert result == synthetic_stdlib

    def test_missing_active_store_stdlib_falls_back_to_repo_checkout(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()

        assert select_stdlib_root(home=home, env={}).root == _REPO_ROOT / "packages" / "stdlib"

    def test_missing_shipped_stdlib_fails_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        locator = tmp_path / "site-packages" / "agnette" / "stdlib_locator.py"
        locator.parent.mkdir(parents=True)
        monkeypatch.setattr(stdlib_locator, "__file__", str(locator))

        with pytest.raises(StdlibResolutionError, match="shipped"):
            select_stdlib_root(home=tmp_path / "home", env={})

    def test_clean_wheel_context_falls_back_to_bundled_stdlib(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        locator = tmp_path / "site-packages" / "agnette" / "stdlib_locator.py"
        bundled_stdlib = locator.parent / "stdlib"
        bundled_stdlib.mkdir(parents=True)
        monkeypatch.setattr(stdlib_locator, "__file__", str(locator))

        assert select_stdlib_root(home=tmp_path / "home", env={}).root == bundled_stdlib


def _observe_verification_reads(monkeypatch: pytest.MonkeyPatch, installed: Path) -> set[Path]:
    """Observe package reads other than the installed manifest lookup needed for selection."""
    shipped = stdlib_locator.shipped_stdlib_root()
    manifest = installed / "package.toml"
    reads: set[Path] = set()
    manifest_reads = 0
    real_open = Path.open

    def observe(
        path: Path,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> IO[str] | IO[bytes]:
        nonlocal manifest_reads
        if mode.startswith("r"):
            if path == manifest:
                manifest_reads += 1
                if manifest_reads > 1:
                    reads.add(path)
            elif path.is_relative_to(shipped) or path.is_relative_to(installed):
                reads.add(path)
        return real_open(path, mode, buffering, encoding, errors, newline)

    monkeypatch.setattr(Path, "open", observe)
    return reads


def _clock_at(monkeypatch: pytest.MonkeyPatch, offset_ns: int) -> None:
    """Make selection observe the time *offset_ns* from now."""
    monkeypatch.setattr(
        stdlib_module, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + offset_ns)
    )


# An hour either way: no fixture, however slow the machine, takes long enough to cross it.
_SETTLED = 3600 * 10**9  # past every stamp of a just-written tree
_UNSETTLED = -_SETTLED  # before every stamp of a just-written tree


def _prime(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the full check once at a settled time, so it records the signature."""
    _clock_at(monkeypatch, _SETTLED)
    return select_stdlib_root(home=home, env={}).root


def _change_ctime(path: Path, step: Callable[[], object]) -> None:
    """Run *step* until it has moved *path*'s ctime, which a coarse clock may not at first."""
    before = path.lstat().st_ctime_ns
    deadline = time.monotonic() + 5
    while True:
        step()
        if path.lstat().st_ctime_ns != before:
            return
        if time.monotonic() > deadline:
            pytest.fail(f"the ctime of {path} did not move")
        time.sleep(0.001)


class TestShippedSignatureFastPath:
    """An install verified once against an unchanged shipped tree is accepted on stamps alone."""

    @pytest.mark.parametrize("cached", [False, True])
    @pytest.mark.parametrize(
        "damage",
        ["removed", "modified", "extra", "extra-in-cache", "cache-link", "symlink", "unreadable"],
    )
    def test_damaged_store_payload_falls_back_to_shipped(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        cached: bool,
        damage: str,
    ) -> None:
        home = tmp_path / "home"
        installed = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        probe = installed / "src" / "probe.agl"
        cache = probe.parent / "__pycache__"
        if damage in {"extra-in-cache", "cache-link"}:
            cache.mkdir()
        if cached:
            assert _prime(home, monkeypatch) == installed.resolve()
        if damage == "removed":
            probe.unlink()
        elif damage == "modified":
            probe.write_text("def p() -> int = 2\n", encoding="utf-8")
        elif damage in {"extra", "extra-in-cache"}:
            directory = cache if damage == "extra-in-cache" else probe.parent
            (directory / "extra.agl").write_text("()\n", encoding="utf-8")
        elif damage == "cache-link":
            (cache / "probe.cpython-314.pyc").symlink_to(probe)
        elif damage == "symlink":
            probe.unlink()
            probe.symlink_to(stdlib_locator.shipped_stdlib_root() / "src" / "probe.agl")
        else:
            real_digest = stdlib_module.file_digest

            def digest(path: Path) -> str:
                if path == probe:
                    raise RecordError("unreadable")
                return real_digest(path)

            monkeypatch.setattr(stdlib_module, "file_digest", digest)
            if cached:
                probe.touch()

        assert select_stdlib_root(home=home, env={}).root == stdlib_locator.shipped_stdlib_root()

    def test_a_shipped_module_in_a_cache_directory_invalidates_the_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store, files={})
        shipped = stdlib_locator.shipped_stdlib_root()
        cache = shipped / "src" / "__pycache__"
        cache.mkdir(exist_ok=True)
        assert _prime(home, monkeypatch) == installed.resolve()
        sidecar = store.shipped_signature_path("std", _STD)
        assert sidecar.is_file()

        (cache / "probe.agl").write_text(
            '@command("probe")\nprogram def probe() -> unit = ()\n', encoding="utf-8"
        )

        cached_selection = select_stdlib_root(home=home, env={}).root
        sidecar.unlink()
        assert select_stdlib_root(home=home, env={}).root == shipped
        assert cached_selection == shipped

    def test_an_unfinished_ignored_module_falls_back_to_shipped(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store, files={"src/.gitignore": "scratch.agl\n"})
        shipped = stdlib_locator.shipped_stdlib_root()
        assert _prime(home, monkeypatch) == installed.resolve()
        assert store.shipped_signature_path("std", _STD).is_file()

        (shipped / "src" / "scratch.agl").write_text("def scratch(", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == shipped

    @pytest.mark.parametrize("tree", ["installed", "shipped"])
    def test_python_cache_files_do_not_invalidate_the_store_copy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        tree: str,
    ) -> None:
        home = tmp_path / "home"
        installed = install_store_stdlib(global_store(home=home, env={}), files={})
        root = installed if tree == "installed" else stdlib_locator.shipped_stdlib_root()
        cache = root / "src" / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "module.cpython-314.pyc").write_bytes(b"cache")
        assert _prime(home, monkeypatch) == installed.resolve()
        reads = _observe_verification_reads(monkeypatch, installed)

        (cache / "other.cpython-314.pyc").write_bytes(b"cache")

        assert select_stdlib_root(home=home, env={}).root == installed.resolve()
        assert not reads

    def test_an_untouched_shipped_tree_selects_the_store_copy_without_hashing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        reads = _observe_verification_reads(monkeypatch, store_stdlib)

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        assert not reads

    def test_a_refresh_from_a_custom_tree_is_served_without_hashing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        reads = _observe_verification_reads(monkeypatch, store_stdlib)

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        assert not reads

    def test_stamps_not_yet_settled_record_no_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        _clock_at(monkeypatch, _UNSETTLED)

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        assert not store.shipped_signature_path("std", _STD).exists()

    def test_unsettled_shipped_stamps_do_not_cache_stale_digests(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store, files={"src/probe.agl": "def p() -> int = 1\n"})
        shipped = stdlib_locator.shipped_stdlib_root()
        signature = stdlib_module._shipped_tree_signature(shipped)
        monkeypatch.setattr(stdlib_module, "_shipped_tree_signature", lambda root: signature)
        _clock_at(monkeypatch, _UNSETTLED)

        assert select_stdlib_root(home=home, env={}).root == installed.resolve()
        (shipped / "src" / "probe.agl").write_text("def p() -> int = 2\n", encoding="utf-8")
        assert select_stdlib_root(home=home, env={}).root == shipped

        _clock_at(monkeypatch, _SETTLED)
        assert select_stdlib_root(home=home, env={}).root == shipped
        assert not store.shipped_signature_path("std", _STD).exists()

    def test_a_modified_shipped_file_falls_back_to_hashing_and_bypasses_the_copy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        installed = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        assert _prime(home, monkeypatch) == installed.resolve()
        reads = _observe_verification_reads(monkeypatch, installed)

        probe = shipped / "src" / "probe.agl"
        probe.write_text("def p() -> int = 22\n", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == shipped
        assert probe in reads

    def test_a_same_size_shipped_edit_under_a_restored_mtime_is_caught(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        _prime(home, monkeypatch)
        probe = shipped / "src" / "probe.agl"
        before = probe.lstat()

        def edit() -> None:
            probe.write_text("def p() -> int = 2\n", encoding="utf-8")
            os.utime(probe, ns=(before.st_atime_ns, before.st_mtime_ns))

        _change_ctime(probe, edit)

        assert select_stdlib_root(home=home, env={}).root == shipped

    def test_a_shipped_file_overwritten_by_a_timestamp_preserving_copy_is_caught(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        shipped = stdlib_locator.shipped_stdlib_root()
        _prime(home, monkeypatch)
        probe = shipped / "src" / "probe.agl"
        before = probe.lstat()
        other = tmp_path / "other.agl"
        other.write_text("def p() -> int = 3\n", encoding="utf-8")
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))

        _change_ctime(probe, lambda: shutil.copy2(other, probe))

        assert select_stdlib_root(home=home, env={}).root == shipped

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_a_shipped_file_made_unreadable_is_a_resolution_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        probe = stdlib_locator.shipped_stdlib_root() / "src" / "probe.agl"
        _prime(home, monkeypatch)

        probe.chmod(0)
        try:
            with pytest.raises(StdlibResolutionError):
                select_stdlib_root(home=home, env={})
        finally:
            probe.chmod(0o644)

    def test_a_store_file_forged_with_a_same_size_record_under_a_restored_mtime_is_caught(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        _prime(home, monkeypatch)
        record = store_stdlib / RECORD_NAME
        before = record.lstat()
        (store_stdlib / "src" / "probe.agl").write_text("def p() -> int = 9\n", encoding="utf-8")

        def forge() -> None:
            write_record(store_stdlib)
            os.utime(record, ns=(before.st_atime_ns, before.st_mtime_ns))

        _change_ctime(record, forge)
        assert record.stat().st_size == before.st_size

        assert select_stdlib_root(home=home, env={}).root == stdlib_locator.shipped_stdlib_root()

    def test_retargeting_a_shipped_symlink_to_an_identical_stamp_is_caught(
        self, tmp_path: Path, copy_stdlib: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = copy_stdlib(tmp_path / "shipped")
        first, second = source / "src" / "one.txt", source / "src" / "two.txt"
        first.write_text("one\n", encoding="utf-8")
        second.write_text("two\n", encoding="utf-8")
        stamp = first.stat()
        os.utime(second, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        link = source / "src" / "link.txt"
        link.symlink_to("one.txt")
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: source)
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        refresh_managed_stdlib(store, source)
        installed = store.canonical_package_path("std", _STD).resolve()
        assert _prime(home, monkeypatch) == installed
        before = link.lstat()
        scratch = source / "src" / "scratch.lnk"

        def relink() -> None:
            scratch.unlink(missing_ok=True)
            scratch.symlink_to("two.txt")
            os.utime(scratch, ns=(before.st_atime_ns, before.st_mtime_ns), follow_symlinks=False)

        _change_ctime(link, lambda: (relink(), scratch.replace(link)))

        assert select_stdlib_root(home=home, env={}).root == source

    def test_editing_the_target_of_a_shipped_symlink_is_caught(
        self, tmp_path: Path, copy_stdlib: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A symlinked shipped file is distributed by content, so its target is stamped too."""
        source = copy_stdlib(tmp_path / "shipped")
        target = source / "src" / "target.txt"
        target.write_text("one\n", encoding="utf-8")
        (source / "src" / "link.txt").symlink_to("target.txt")
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: source)
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        refresh_managed_stdlib(store, source)
        installed = store.canonical_package_path("std", _STD).resolve()
        assert _prime(home, monkeypatch) == installed

        target.write_text("two!\n", encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == source

    def test_a_directory_swapped_for_another_changes_the_tree_signature(
        self, tmp_path: Path
    ) -> None:
        """An empty directory replaced by a distinct one: only directory identity differs."""
        root = tmp_path / "tree"
        (root / "sub").mkdir(parents=True)
        before = stdlib_module._tree_signature(root)
        (tmp_path / "decoy").mkdir()

        (tmp_path / "decoy").rename(root / "sub")

        assert stdlib_module._tree_signature(root) != before

    def test_a_root_swapped_for_another_changes_the_tree_signature(self, tmp_path: Path) -> None:
        root = tmp_path / "tree"
        root.mkdir()
        before = stdlib_module._tree_signature(root)
        (tmp_path / "decoy").mkdir()

        (tmp_path / "decoy").rename(root)

        assert stdlib_module._tree_signature(root) != before

    def test_a_dangling_symlink_in_the_shipped_tree_is_only_a_changed_path_set(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(
            global_store(home=home, env={}), files={"src/probe.agl": "def p() -> int = 1\n"}
        )
        (stdlib_locator.shipped_stdlib_root() / "src" / "dangling.txt").symlink_to("absent")

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()

    def test_an_install_for_another_shipped_root_never_matches_on_stamps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        """Two agnette installs sharing one store: identical trees at other paths are rechecked."""
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store, files={"src/probe.agl": "def p() -> int = 1\n"})
        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        twin = tmp_path / "twin"
        shutil.copytree(stdlib_locator.shipped_stdlib_root(), twin)
        monkeypatch.setattr(stdlib_locator, "shipped_stdlib_root", lambda: twin)

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        sidecar = store.shipped_signature_path("std", _STD)
        assert json.loads(sidecar.read_text(encoding="utf-8"))["root"] == str(twin.resolve())

    @pytest.mark.parametrize("damage", ["removed", "unreadable", "rewritten"])
    def test_a_damaged_record_is_never_vouched_for_by_the_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        damage: str,
    ) -> None:
        if damage == "unreadable" and os.geteuid() == 0:
            pytest.skip("root reads any file")
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        sidecar = store.shipped_signature_path("std", _STD)
        before = sidecar.read_bytes()
        record = store_stdlib / RECORD_NAME
        text = record.read_text(encoding="utf-8")
        if damage == "removed":
            record.unlink()
        elif damage == "unreadable":
            _change_ctime(record, lambda: record.chmod(0))
        else:
            _change_ctime(record, lambda: record.write_text(text, encoding="utf-8"))

        selection = select_stdlib_root(home=home, env={})

        if damage == "rewritten":
            assert selection.root == store_stdlib.resolve()
            assert sidecar.read_bytes() != before
        else:
            assert selection.root == stdlib_locator.shipped_stdlib_root()
            assert sidecar.read_bytes() == before

    @pytest.mark.parametrize("sidecar", ["missing", "garbage", "other-root"])
    def test_a_successful_full_check_rewrites_an_unusable_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
        sidecar: str,
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        path = store.shipped_signature_path("std", _STD)
        before = path.read_text(encoding="utf-8")
        if sidecar == "missing":
            path.unlink()
        elif sidecar == "garbage":
            path.write_text("{not json", encoding="utf-8")
        else:
            recorded = json.loads(before)
            recorded["root"] = "/elsewhere"
            path.write_text(json.dumps(recorded), encoding="utf-8")

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        assert path.read_text(encoding="utf-8") == before
        reads = _observe_verification_reads(monkeypatch, store_stdlib)

        assert select_stdlib_root(home=home, env={}).root == store_stdlib.resolve()
        assert not reads

    def test_refresh_rollback_during_hashing_does_not_verify_the_restored_tree(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store)
        replacement = installed.parent / ".replacement"
        previous = installed.parent / ".previous"
        shutil.copytree(installed, replacement)
        last = installed / read_record(replacement)[-1].path
        probe = installed / "src" / "prelude.agl"
        probe.write_text("corrupt\n")
        # Ensure the rename changes the parent stamp even on a coarse filesystem clock.
        os.utime(installed.parent, ns=(0, 0))
        digest = stdlib_module.file_digest

        def hash_during_refresh(path: Path) -> str:
            if path.is_relative_to(installed) and not previous.exists():
                installed.rename(previous)
                replacement.rename(installed)
            result = digest(path)
            if path == last:
                installed.rename(replacement)
                previous.rename(installed)
            return result

        _clock_at(monkeypatch, _SETTLED)
        with monkeypatch.context() as refresh:
            refresh.setattr(stdlib_module, "file_digest", hash_during_refresh)
            during_refresh = select_stdlib_root(home=home, env={}).root

        shipped = stdlib_locator.shipped_stdlib_root()
        assert probe.read_text() == "corrupt\n"
        assert select_stdlib_root(home=home, env={}).root == shipped
        assert during_refresh == shipped
        assert not store.shipped_signature_path("std", _STD).exists()

    def test_a_failed_full_check_writes_no_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        (store_stdlib / "stale_only.txt").write_text("old", encoding="utf-8")
        write_record(store_stdlib)

        assert _prime(home, monkeypatch) != store_stdlib.resolve()
        assert not store.shipped_signature_path("std", _STD).exists()

    def test_a_full_check_under_dry_run_writes_no_signature(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        dry_run.set_enabled(True)

        assert _prime(home, monkeypatch) == store_stdlib.resolve()
        assert not store.shipped_signature_path("std", _STD).exists()

    def test_an_unwritable_signature_location_does_not_fail_selection(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        store_stdlib = install_store_stdlib(store)
        store.shipped_signature_path("std", _STD).mkdir()

        assert _prime(home, monkeypatch) == store_stdlib.resolve()

    def test_a_symlinked_signature_is_ignored(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        install_store_stdlib: Callable[..., Path],
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store)
        assert _prime(home, monkeypatch) == installed.resolve()
        sidecar = store.shipped_signature_path("std", _STD)
        target = sidecar.rename(tmp_path / "signature")
        sidecar.symlink_to(target)
        reads = _observe_verification_reads(monkeypatch, installed)

        assert select_stdlib_root(home=home, env={}).root == installed.resolve()
        assert installed / RECORD_NAME in reads
        assert sidecar.readlink() == target

    @pytest.mark.parametrize("symlink", [False, True])
    def test_the_managed_refresh_repairs_std_with_an_unusable_signature(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path], symlink: bool
    ) -> None:
        home = tmp_path / "home"
        store = global_store(home=home, env={})
        installed = install_store_stdlib(store)
        shipped = stdlib_locator.shipped_stdlib_root()
        (installed / "src" / "prelude.agl").write_text("corrupt\n", encoding="utf-8")
        sidecar = store.shipped_signature_path("std", _STD)
        if symlink:
            unrelated = tmp_path / "keep"
            sidecar.symlink_to(unrelated)
        else:
            sidecar.mkdir()
            unrelated = sidecar / "keep"
        unrelated.touch()
        assert select_stdlib_root(home=home, env={}).root == shipped

        refresh_managed_stdlib(store, shipped)

        assert select_stdlib_root(home=home, env={}).root == installed.resolve()
        assert unrelated.is_file()

    def test_the_managed_refresh_records_no_signature_and_drops_a_stale_one(
        self, tmp_path: Path
    ) -> None:
        store = global_store(home=tmp_path / "home", env={})
        shipped = _REPO_ROOT / "packages" / "stdlib"
        refresh_managed_stdlib(store, shipped)
        sidecar = store.shipped_signature_path("std", _STD)
        assert not sidecar.exists()
        sidecar.write_text("stale", encoding="utf-8")

        refresh_managed_stdlib(store, shipped)

        assert not sidecar.exists()


def _write_std_checkout(root: Path, version: str) -> Path:
    """Create a development ``std`` package checkout at *root*."""
    (root / "src").mkdir(parents=True)
    (root / "package.toml").write_text(
        f'[package]\nname = "std"\nversion = "{version}"\n', encoding="utf-8"
    )
    return root


class TestResolveStdlibRootFromAnchor:
    """The ``std`` checkout containing the anchor is the standard library."""

    def test_development_std_checkout_containing_the_anchor_is_selected(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        checkout = _write_std_checkout(tmp_path / "checkout", AGM_VERSION)

        selected = select_stdlib_root(home=home, env={}, anchor=checkout / "src" / "agent.agl").root

        assert selected == checkout.resolve()

    def test_development_std_checkout_outranks_a_mismatched_active_store_package(
        self, tmp_path: Path
    ) -> None:
        """Editing a checkout must not be blocked by a stale activated store tree."""
        home = tmp_path / "home"
        write_installed_package(home, "std", version="0.0.1")
        checkout = _write_std_checkout(tmp_path / "checkout", "9.9.9")

        selected = select_stdlib_root(home=home, env={}, anchor=checkout / "src" / "agent.agl").root

        assert selected == checkout.resolve()

    def test_anchor_inside_the_immutable_store_keeps_store_selection(self, tmp_path: Path) -> None:
        """A store tree is owned by activation, so it is never a development checkout."""
        home = tmp_path / "home"
        module = write_installed_package(home, "std", version="0.0.1")

        with pytest.raises(StdlibVersionMismatchError):
            select_stdlib_root(home=home, env={}, anchor=module)

    def test_agm_stdlib_override_outranks_a_development_std_checkout(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        checkout = _write_std_checkout(tmp_path / "checkout", AGM_VERSION)
        override = tmp_path / "override"
        override.mkdir()

        selected = select_stdlib_root(
            home=home,
            env={"AGM_STDLIB": str(override)},
            anchor=checkout / "src" / "agent.agl",
        ).root

        assert selected == override

    def test_anchor_in_a_non_std_development_package_keeps_store_selection(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        alpha = tmp_path / "alpha"
        (alpha / "src").mkdir(parents=True)
        (alpha / "package.toml").write_text(
            '[package]\nname = "alpha"\nversion = "1.0.0"\n', encoding="utf-8"
        )

        selected = select_stdlib_root(home=home, env={}, anchor=alpha / "src" / "main.agl").root

        assert selected == store_stdlib.resolve()

    def test_unreadable_anchor_manifest_keeps_store_selection(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        """A broken manifest is reported by package discovery, not by stdlib selection."""
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "package.toml").write_text("not valid = [", encoding="utf-8")

        selected = select_stdlib_root(home=home, env={}, anchor=broken / "main.agl").root

        assert selected == store_stdlib.resolve()

    def test_std_package_whose_modules_exclude_the_anchor_is_not_the_standard_library(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        """An unrelated package named ``std`` stays inert for the files beside it."""
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))
        unrelated = _write_std_checkout(tmp_path / "work", "9.9.9")
        (unrelated / "notes").mkdir()

        beside = select_stdlib_root(home=home, env={}, anchor=unrelated / "notes" / "main.agl").root
        at_the_root = select_stdlib_root(home=home, env={}, anchor=unrelated).root

        assert beside == store_stdlib.resolve()
        assert at_the_root == store_stdlib.resolve()


class TestStdlibOrigin:
    """The selection says whether the library is installed (store or shipped) or local."""

    def test_the_active_store_package_is_installed(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        store_stdlib = install_store_stdlib(global_store(home=home, env={}))

        selection = select_stdlib_root(home=home, env={})

        assert (selection.root, selection.installed) == (store_stdlib.resolve(), True)

    def test_the_shipped_tree_is_installed(self, tmp_path: Path) -> None:
        selection = select_stdlib_root(home=tmp_path / "home", env={})

        assert (selection.root, selection.installed) == (_REPO_ROOT / "packages" / "stdlib", True)

    def test_a_development_std_checkout_is_local(
        self, tmp_path: Path, install_store_stdlib: Callable[..., Path]
    ) -> None:
        home = tmp_path / "home"
        install_store_stdlib(global_store(home=home, env={}))
        checkout = _write_std_checkout(tmp_path / "checkout", AGM_VERSION)

        selection = select_stdlib_root(home=home, env={}, anchor=checkout / "src" / "agent.agl")

        assert (selection.root, selection.installed) == (checkout.resolve(), False)

    def test_the_agm_stdlib_override_is_local(self, tmp_path: Path) -> None:
        override = tmp_path / "override"
        override.mkdir()

        selection = select_stdlib_root(home=tmp_path / "home", env={"AGM_STDLIB": str(override)})

        assert (selection.root, selection.installed) == (override, False)


class TestModuleRootsConfigChecks:
    @pytest.mark.parametrize(
        ("toml", "key"),
        [
            ('[modules]\nroots = "lib"\n', ("modules", "roots")),
            ("[modules]\nroots = [1]\n", ("modules", "roots")),
            ("[modules]\nlib_root = 1\n", ("modules", "lib_root")),
            ("modules = 1\n", ("modules",)),
            ("[modules]\nbogus = 1\n", ("modules", "bogus")),
        ],
    )
    def test_a_wrong_typed_or_unknown_key_is_rejected_naming_its_file(
        self, tmp_path: Path, toml: str, key: tuple[str, ...]
    ) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[modules]\nroots = ["a"]\n')
        (tmp_path / ".agm").mkdir()
        (tmp_path / ".agm" / "config.toml").write_text(toml)

        with pytest.raises(ConfigKeyError) as raised:
            load_module_roots(home=home, proj_dir=None, cwd=tmp_path)

        assert raised.value.key == key
        assert raised.value.file == tmp_path / ".agm" / "config.toml"

    @pytest.mark.parametrize("key", ["roots", "lib_root"])
    def test_an_entry_that_is_no_directory_is_warned_about(self, tmp_path: Path, key: str) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        config_file = home / ".agm" / "config.toml"
        (home / ".agm" / "a-file").write_text("")
        (home / ".agm" / "present").mkdir()
        value = '["present", "absent-root", "a-file"]' if key == "roots" else '"absent-root"'
        config_file.write_text(f"[modules]\n{key} = {value}\n")

        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)

        expected = ["absent-root", "a-file"] if key == "roots" else ["absent-root"]
        assert len(cfg.warnings) == len(expected)
        for warning, entry in zip(cfg.warnings, expected, strict=True):
            assert entry in warning
            assert f"modules.{key}" in warning
            assert str(config_file) in warning

    def test_existing_entries_are_not_warned_about(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm" / "lib").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[modules]\nlib_root = "lib"\nroots = ["lib", ""]\n'
        )

        assert load_module_roots(home=home, proj_dir=None, cwd=tmp_path).warnings == ()
