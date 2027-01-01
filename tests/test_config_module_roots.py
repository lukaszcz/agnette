"""Module-root configuration: ``load_module_roots`` and ``resolve_lib_root``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agnette.config.general import ConfigKeyError
from agnette.config.module_roots import (
    ModuleRootsConfig,
    load_module_roots,
    resolve_lib_root,
)
from tests._git_helpers import add_linked_worktree, init_repo


class TestLoadModuleRootsDefaults:
    def test_no_config_files_returns_none_lib_root_and_empty_extra(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        cfg = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
        assert cfg.lib_root is None
        assert cfg.extra == ()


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
        """Extra roots accumulate across layers, most general first."""
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[modules]\nroots = ["/home/lib"]\n')
        proj_dir = tmp_path / "proj"
        config_dir = proj_dir / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('[modules]\nroots = ["/proj/lib"]\n')
        cfg = load_module_roots(home=home, proj_dir=proj_dir, cwd=tmp_path)
        assert cfg.extra == (("/home/lib", home / ".agm"), ("/proj/lib", config_dir))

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

        origin = tmp_path / "config"
        cfg = ModuleRootsConfig(lib_root=("~/mylib", origin), extra=())
        result = resolve_lib_root(cfg)
        # ~/mylib must expand to an absolute path rooted at the real home dir.
        expected = Path(os.path.expanduser("~/mylib"))
        assert result == expected
        assert result.is_absolute()
        # Must NOT be treated as a path relative to the origin directory.
        assert result != origin / "~/mylib"

    def test_expands_variables_in_lib_root_and_extra_roots(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        config_dir = home / ".agm"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text(
            '[modules]\nlib_root = "$PROJ/lib"\nroots = ["${PROJ}/a", "plain/b", "$MISSING"]\n'
        )
        monkeypatch.setenv("PROJ", str(tmp_path / "project"))
        monkeypatch.delenv("MISSING", raising=False)

        config = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)

        assert resolve_lib_root(config) == tmp_path / "project" / "lib"
        assert [raw for raw, _ in config.extra] == [
            str(tmp_path / "project" / "a"),
            "plain/b",
            "$MISSING",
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

        cfg = ModuleRootsConfig(lib_root=None, extra=())
        result = resolve_lib_root(cfg)
        assert result == Path(os.path.expanduser("~/.agm/lib"))
        assert result.is_absolute()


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
            assert str(home / ".agm" / entry) in warning
            assert f"modules.{key}" in warning
            assert str(config_file) in warning

    def test_the_library_root_is_warned_about_before_the_other_roots(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[modules]\nroots = ["absent-1", "absent-2"]\nlib_root = "absent-library"\n'
        )

        warnings = load_module_roots(home=home, proj_dir=None, cwd=tmp_path).warnings

        absent = ["absent-library", "absent-1", "absent-2"]
        assert len(warnings) == len(absent)
        for warning, entry in zip(warnings, absent, strict=True):
            assert str(home / ".agm" / entry) in warning

    def test_existing_entries_are_not_warned_about(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm" / "lib").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text(
            '[modules]\nlib_root = "lib"\nroots = ["lib", ""]\n'
        )

        assert load_module_roots(home=home, proj_dir=None, cwd=tmp_path).warnings == ()


def test_workspace_config_overrides_lib_root_and_adds_roots(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    workspace = add_linked_worktree(repo, project / "worktrees" / "feat", env, branch="feat")
    project_config = project / "config"
    workspace_config = project_config / "worktrees" / "feat"
    workspace_config.mkdir(parents=True)
    for directory in (project_config, workspace_config):
        (directory / "lib").mkdir()
        (directory / "config.toml").write_text(
            '[modules]\nlib_root = "lib"\nroots = ["lib"]\n', encoding="utf-8"
        )

    config = load_module_roots(home=tmp_path / "home", proj_dir=project, cwd=workspace)

    assert config.lib_root == ("lib", workspace_config)
    assert config.extra == (("lib", project_config), ("lib", workspace_config))
