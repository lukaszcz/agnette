"""Tests for agnette.agm.project.dependency_env."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from agnette.agm.project.dependency_env import (
    WorkspaceDependency,
    config_toml_file,
    dep_env_var_name,
    ensure_dependency_configs_for_branch,
    ensure_project_name_in_config,
    load_dependency_env,
    read_deps_table,
    remove_dependency_entries,
    reselect_dependency_checkout,
    update_all_project_dependency_configs,
    update_dependency_config,
    update_dependency_configs,
    workspace_dependencies,
)
from agnette.core.toml import TomlFileError
from tests._git_helpers import add_linked_worktree, git_run, init_repo

# ---------------------------------------------------------------------------
# dep_env_var_name
# ---------------------------------------------------------------------------


class TestDepEnvVarName:
    def test_simple_lowercase(self) -> None:
        assert dep_env_var_name("mylib") == "MYLIB_DIR"

    def test_simple_uppercase(self) -> None:
        assert dep_env_var_name("MYLIB") == "MYLIB_DIR"

    def test_mixed_case(self) -> None:
        assert dep_env_var_name("MyLib") == "MYLIB_DIR"

    def test_hyphen_replaced_by_underscore(self) -> None:
        assert dep_env_var_name("my-lib") == "MY_LIB_DIR"

    def test_dot_replaced_by_underscore(self) -> None:
        assert dep_env_var_name("my.lib") == "MY_LIB_DIR"

    def test_space_replaced_by_underscore(self) -> None:
        assert dep_env_var_name("my lib") == "MY_LIB_DIR"

    def test_multiple_non_alnum_collapsed(self) -> None:
        assert dep_env_var_name("my--lib") == "MY_LIB_DIR"

    def test_leading_digit_gets_underscore_prefix(self) -> None:
        assert dep_env_var_name("1lib") == "_1LIB_DIR"

    def test_all_digits_gets_underscore_prefix(self) -> None:
        assert dep_env_var_name("123") == "_123_DIR"

    def test_empty_string_returns_dep(self) -> None:
        assert dep_env_var_name("") == "DEP_DIR"

    def test_only_special_chars_returns_dep(self) -> None:
        assert dep_env_var_name("---") == "DEP_DIR"

    def test_only_special_chars_mixed_returns_dep(self) -> None:
        assert dep_env_var_name("...") == "DEP_DIR"

    def test_underscores_preserved(self) -> None:
        assert dep_env_var_name("my_lib") == "MY_LIB_DIR"

    def test_leading_underscore_stripped_then_uppercased(self) -> None:
        # leading/trailing _ are stripped by .strip("_") before checking digit
        assert dep_env_var_name("_mylib") == "MYLIB_DIR"

    def test_numbers_in_middle(self) -> None:
        assert dep_env_var_name("lib2go") == "LIB2GO_DIR"

    def test_single_letter(self) -> None:
        assert dep_env_var_name("a") == "A_DIR"

    def test_digit_only_after_stripping(self) -> None:
        # "-1-" → strip "_" → "1" → starts with digit → "_1"
        assert dep_env_var_name("-1-") == "_1_DIR"

    def test_complex_name(self) -> None:
        assert dep_env_var_name("some-complex.dep_name") == "SOME_COMPLEX_DEP_NAME_DIR"


# ---------------------------------------------------------------------------
# config_toml_file
# ---------------------------------------------------------------------------


class TestConfigTomlFile:
    def test_no_branch_returns_config_dir_config_toml(self, tmp_path: Path) -> None:
        # split layout: data_dir = project_dir, config_dir = project_dir / "config"
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        (project_dir / "repo").mkdir()
        result = config_toml_file(project_dir, None)
        assert result == project_dir / "config" / "config.toml"

    def test_branch_returns_config_dir_workspace_config_toml(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        (project_dir / "repo").mkdir()
        result = config_toml_file(project_dir, "feat/x")
        assert result == project_dir / "config" / "worktrees" / "feat/x" / "config.toml"

    def test_embedded_layout_uses_agm_subdir(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        agm_dir = project_dir / ".agm"
        agm_dir.mkdir()
        result = config_toml_file(agm_dir, None)
        assert result == agm_dir / "config" / "config.toml"

    def test_embedded_layout_with_branch(self, tmp_path: Path) -> None:
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        agm_dir = project_dir / ".agm"
        agm_dir.mkdir()
        result = config_toml_file(agm_dir, "main")
        assert result == agm_dir / "config" / "worktrees" / "main" / "config.toml"


# ---------------------------------------------------------------------------
# update_dependency_config / ensure_project_name_in_config
# ---------------------------------------------------------------------------


def _project(tmp_path: Path) -> Path:
    """Return a split-layout project directory with an empty ``repo``."""
    project_dir = tmp_path / "proj"
    (project_dir / "repo").mkdir(parents=True)
    return project_dir


def _parsed(config_file: Path) -> dict[str, object]:
    with config_file.open("rb") as file:
        return tomllib.load(file)


# A lone surrogate spelled as an 8-digit escape.
_LONE_SURROGATE = "\\U0000D800"


class TestUpdateDependencyConfig:
    @pytest.mark.parametrize(
        ("existing", "dep_name", "checkout", "expected"),
        [
            (None, "mylib", "main", {"deps": {"mylib": "main"}}),
            ("", "mylib", "main", {"deps": {"mylib": "main"}}),
            (
                '[other]\nkey = "value"',
                "mylib",
                "main",
                {"other": {"key": "value"}, "deps": {"mylib": "main"}},
            ),
            ('[deps]\nmylib = "old"\n', "mylib", "new", {"deps": {"mylib": "new"}}),
            (
                '[deps]\nfirst = "a"\nsecond = "old"\n',
                "second",
                "new",
                {"deps": {"first": "a", "second": "new"}},
            ),
            (
                '[deps]\nexisting = "branch"\n\n[other]\nkey = "value"\n',
                "newlib",
                "feat",
                {"deps": {"existing": "branch", "newlib": "feat"}, "other": {"key": "value"}},
            ),
            ('[deps] # my deps\nmylib = "old"\n', "mylib", "new", {"deps": {"mylib": "new"}}),
            ('  [deps]\nmylib = "old"\n', "mylib", "new", {"deps": {"mylib": "new"}}),
            ("", "feat/x", "branch", {"deps": {"feat/x": "branch"}}),
        ],
        ids=[
            "missing-file",
            "empty-file",
            "no-trailing-newline",
            "replaces-entry",
            "replaces-second-entry",
            "adds-before-next-table",
            "commented-header",
            "indented-header",
            "quoted-name",
        ],
    )
    def test_sets_one_entry_and_keeps_the_rest(
        self,
        tmp_path: Path,
        existing: str | None,
        dep_name: str,
        checkout: str,
        expected: dict[str, object],
    ) -> None:
        project_dir = _project(tmp_path)
        config_file = config_toml_file(project_dir, None)
        if existing is not None:
            config_file.parent.mkdir()
            config_file.write_text(existing, encoding="utf-8")

        update_dependency_config(
            project_dir=project_dir, dep_name=dep_name, dep_branch=checkout, config_branch=None
        )

        assert _parsed(config_file) == expected

    def test_keeps_comments_and_is_idempotent(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        config_file = config_toml_file(project_dir, None)
        config_file.parent.mkdir()
        config_file.write_text('# project settings\n[deps]\nmylib = "old"\n', encoding="utf-8")

        update_dependency_config(
            project_dir=project_dir, dep_name="mylib", dep_branch="new", config_branch=None
        )
        once = config_file.read_text(encoding="utf-8")
        update_dependency_config(
            project_dir=project_dir, dep_name="mylib", dep_branch="new", config_branch=None
        )

        assert once == '# project settings\n[deps]\nmylib = "new"\n'
        assert config_file.read_text(encoding="utf-8") == once

    @pytest.mark.parametrize("config_branch", ["feat", "feat/nested"])
    def test_creates_a_workspace_config_and_its_directories(
        self, tmp_path: Path, config_branch: str
    ) -> None:
        project_dir = _project(tmp_path)

        update_dependency_config(
            project_dir=project_dir,
            dep_name="mylib",
            dep_branch="feat",
            config_branch=config_branch,
        )

        assert read_deps_table(
            project_dir / "config" / "worktrees" / config_branch / "config.toml"
        ) == {"mylib": "feat"}
        assert not config_toml_file(project_dir, None).exists()

    def test_a_checkout_named_like_a_variable_reference_is_read_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOPIC", "expanded")
        project_dir = _project(tmp_path)

        update_dependency_config(
            project_dir=project_dir, dep_name="mylib", dep_branch="feat/$TOPIC", config_branch=None
        )

        assert read_deps_table(config_toml_file(project_dir, None)) == {"mylib": "feat/$TOPIC"}

    def test_an_entry_expands_environment_variables(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOPIC", "expanded")
        config_file = tmp_path / "config.toml"
        config_file.write_text('[deps]\nmylib = "feat/$TOPIC"\n', encoding="utf-8")

        assert read_deps_table(config_file) == {"mylib": "feat/expanded"}

    @pytest.mark.parametrize("content", ["deps = [", f'[deps]\nexisting = "{_LONE_SURROGATE}"\n'])
    def test_malformed_config_names_the_file_and_is_left_alone(
        self, tmp_path: Path, content: str
    ) -> None:
        project_dir = _project(tmp_path)
        config_file = config_toml_file(project_dir, None)
        config_file.parent.mkdir()
        config_file.write_text(content, encoding="utf-8")

        with pytest.raises(TomlFileError) as raised:
            update_dependency_config(
                project_dir=project_dir, dep_name="mylib", dep_branch="main", config_branch=None
            )

        assert raised.value.path == config_file
        assert config_file.read_text(encoding="utf-8") == content


class TestEnsureProjectNameInConfig:
    @pytest.mark.parametrize(
        ("existing", "expected"),
        [
            (None, {"project": {"name": "mine"}}),
            ('[deps]\nfoo = "bar"\n', {"deps": {"foo": "bar"}, "project": {"name": "mine"}}),
            ('[project]\nname = "old"\n', {"project": {"name": "old"}}),
            ("[project]\nname = 42\n", {"project": {"name": "mine"}}),
            (
                '[project]\nexisting = "yes"\n[deps]\nfoo = "bar"\n',
                {"project": {"existing": "yes", "name": "mine"}, "deps": {"foo": "bar"}},
            ),
        ],
        ids=[
            "missing-file",
            "other-table",
            "keeps-name",
            "replaces-unusable-name",
            "adds-before-next-table",
        ],
    )
    def test_sets_the_name_and_keeps_the_rest(
        self, tmp_path: Path, existing: str | None, expected: dict[str, object]
    ) -> None:
        project_dir = _project(tmp_path)
        config_file = config_toml_file(project_dir, None)
        config_file.parent.mkdir()
        if existing is not None:
            config_file.write_text(existing, encoding="utf-8")

        ensure_project_name_in_config(project_dir=project_dir, name="mine")

        assert _parsed(config_file) == expected

    def test_malformed_config_is_left_alone(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        config_file = config_toml_file(project_dir, None)
        config_file.parent.mkdir()
        content = f'[project]\nname = "{_LONE_SURROGATE}"\n'
        config_file.write_text(content, encoding="utf-8")

        with pytest.raises(TomlFileError):
            ensure_project_name_in_config(project_dir=project_dir, name="new")

        assert config_file.read_text(encoding="utf-8") == content


# ---------------------------------------------------------------------------
# workspace_dependencies / load_dependency_env
# ---------------------------------------------------------------------------


def _write_deps(project_dir: Path, config_branch: str | None, table: str) -> None:
    """Write *table* as the ``[deps]`` body of the main or *config_branch* config."""
    config_file = config_toml_file(project_dir, config_branch)
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(f"[deps]\n{table}", encoding="utf-8")


class TestWorkspaceDependencies:
    def test_main_workspace_has_the_main_configs_entries(self, tmp_path: Path) -> None:
        _write_deps(tmp_path, None, 'mylib = "main"\n')
        _write_deps(tmp_path, "feat", 'other = "feat"\n')
        assert workspace_dependencies(tmp_path, None) == {
            "mylib": WorkspaceDependency("main", inherited=False)
        }

    def test_branch_workspace_inherits_the_main_configs_entries(self, tmp_path: Path) -> None:
        _write_deps(tmp_path, None, 'mylib = "main"\nshared = "main"\n')
        _write_deps(tmp_path, "feat", 'shared = "feat"\nown = "dev"\n')
        _write_deps(tmp_path, "unrelated", 'theirs = "main"\n')
        assert workspace_dependencies(tmp_path, "feat") == {
            "mylib": WorkspaceDependency("main", inherited=True),
            "shared": WorkspaceDependency("feat", inherited=False),
            "own": WorkspaceDependency("dev", inherited=False),
        }

    def test_no_configs_declare_nothing(self, tmp_path: Path) -> None:
        assert workspace_dependencies(tmp_path, "feat") == {}


class TestLoadDependencyEnv:
    def test_sets_a_dir_variable_per_dependency_of_the_workspace(self, tmp_path: Path) -> None:
        _write_deps(tmp_path, None, '"my-dep" = "main"\nshared = "main"\n')
        _write_deps(tmp_path, "feat", 'shared = "feat"\n')
        _write_deps(tmp_path, "unrelated", 'theirs = "main"\n')
        env = {"EXISTING": "preserved"}
        result = load_dependency_env(project_dir=tmp_path, branch="feat", env=env)
        assert result == {
            "EXISTING": "preserved",
            "MY_DEP_DIR": str(tmp_path / "deps" / "my-dep" / "main"),
            "SHARED_DIR": str(tmp_path / "deps" / "shared" / "feat"),
        }
        assert env == {"EXISTING": "preserved"}


# ---------------------------------------------------------------------------
# update_dependency_configs: main config
# ---------------------------------------------------------------------------


def _declare(project_dir: Path, config_branch: str | None, **deps: str) -> None:
    """Write *deps* into the ``[deps]`` table of the main or *config_branch* config."""
    for dep_name, checkout in deps.items():
        update_dependency_config(
            project_dir=project_dir,
            dep_name=dep_name,
            dep_branch=checkout,
            config_branch=config_branch,
        )


class TestUpdateMainDependencyConfigs:
    def test_does_nothing_when_no_deps_dir(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        # No deps dir — should not raise
        update_dependency_configs(project_dir, None)
        config_file = project_dir / "config" / "config.toml"
        assert not config_file.exists()

    def test_does_not_declare_a_dependency_found_only_on_disk(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        update_dependency_configs(project_dir, None)
        assert not (project_dir / "config" / "config.toml").exists()

    def test_adopting_declares_the_dependencies_found_on_disk(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        for dep_name in ("liba", "libb"):
            init_repo(project_dir / "deps" / dep_name / "main", env)
        (project_dir / "deps" / "not-a-dependency").write_text("", encoding="utf-8")
        update_dependency_configs(project_dir, None, adopt=True)
        assert read_deps_table(config_toml_file(project_dir, None)) == {
            "liba": "main",
            "libb": "main",
        }

    @pytest.mark.parametrize("declaring_workspace", [None, "owner"])
    def test_adopting_declares_nothing_once_a_config_declares_a_dependency(
        self, tmp_path: Path, env: dict[str, str], declaring_workspace: str | None
    ) -> None:
        """Regression: re-running init declared a branch workspace's dependency for main."""
        project_dir = _project(tmp_path)
        for dep_name in ("declared", "undeclared"):
            init_repo(project_dir / "deps" / dep_name / "main", env)
        _declare(project_dir, declaring_workspace, declared="main")
        update_dependency_configs(project_dir, None, adopt=True)
        expected = {"declared": "main"} if declaring_workspace is None else {}
        assert read_deps_table(config_toml_file(project_dir, None)) == expected

    def test_leaves_a_declared_dependency_without_a_checkout(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        (project_dir / "deps" / "mylib").mkdir(parents=True)
        _declare(project_dir, None, mylib="gone")
        update_dependency_configs(project_dir, None)
        assert read_deps_table(config_toml_file(project_dir, None)) == {"mylib": "gone"}

    def test_a_missing_dependency_directory_does_not_stop_the_others(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "present" / "main", env)
        _declare(project_dir, None, absent="gone", present="gone")
        update_dependency_configs(project_dir, None)
        assert read_deps_table(config_toml_file(project_dir, None)) == {
            "absent": "gone",
            "present": "main",
        }


# ---------------------------------------------------------------------------
# update_dependency_configs: workspace config
# ---------------------------------------------------------------------------


class TestUpdateDependencyConfigsForBranch:
    def test_does_nothing_when_no_deps_dir(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        # Should not raise
        update_dependency_configs(project_dir, "feat")
        config_file = project_dir / "config" / "worktrees" / "feat" / "config.toml"
        assert not config_file.exists()

    @pytest.mark.parametrize(
        ("branch_checkout", "selected"),
        [("repo", "feat"), (None, "main"), ("directory", "main")],
        ids=["branch-checkout", "no-branch-checkout", "branch-directory-not-a-repo"],
    )
    def test_selects_the_default_checkout_of_a_dependency_the_main_config_declares(
        self, tmp_path: Path, env: dict[str, str], branch_checkout: str | None, selected: str
    ) -> None:
        """The checkout named after the branch when it is a repository, else the main checkout."""
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        if branch_checkout == "repo":
            init_repo(project_dir / "deps" / "mylib" / "feat", env)
        elif branch_checkout == "directory":
            (project_dir / "deps" / "mylib" / "feat").mkdir()
        _declare(project_dir, None, mylib="main")
        update_dependency_configs(project_dir, "feat")
        assert read_deps_table(config_toml_file(project_dir, "feat")) == {"mylib": selected}

    def test_does_not_declare_a_dependency_only_another_workspace_declares(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        _declare(project_dir, "owner", mylib="main")
        update_dependency_configs(project_dir, "feat")
        assert not (project_dir / "config" / "worktrees" / "feat" / "config.toml").exists()


# ---------------------------------------------------------------------------
# ensure_dependency_configs_for_branch
# ---------------------------------------------------------------------------


class TestEnsureDependencyConfigsForBranch:
    def test_does_nothing_when_no_deps_dir(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        _declare(project_dir, None, mylib="main")

        ensure_dependency_configs_for_branch(project_dir=project_dir, branch="feat")

        assert not (project_dir / "config" / "worktrees" / "feat").exists()

    def test_fills_missing_inherited_entries_and_preserves_existing(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        for dep_name in ("liba", "libb"):
            init_repo(project_dir / "deps" / dep_name / "main", env)
        _declare(project_dir, None, liba="main", libb="main")
        _declare(project_dir, "feat", liba="custom-branch")

        ensure_dependency_configs_for_branch(project_dir=project_dir, branch="feat")

        assert read_deps_table(config_toml_file(project_dir, "feat")) == {
            "liba": "custom-branch",
            "libb": "main",
        }

    @pytest.mark.parametrize("declared", [False, True], ids=["no-checkout-dir", "no-repo"])
    def test_skips_an_inherited_dependency_without_a_checkout(
        self, tmp_path: Path, declared: bool
    ) -> None:
        project_dir = _project(tmp_path)
        (project_dir / "deps").mkdir()
        if declared:
            (project_dir / "deps" / "missing" / "main").mkdir(parents=True)
        _declare(project_dir, None, missing="main")

        ensure_dependency_configs_for_branch(project_dir=project_dir, branch="feat")

        assert not config_toml_file(project_dir, "feat").exists()

    def test_no_parent_branch_uses_main_config_not_deps_filesystem(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)

        ensure_dependency_configs_for_branch(project_dir=project_dir, branch="feat")

        assert not config_toml_file(project_dir, "feat").exists()

    def test_parent_branch_seeds_every_config_file_but_not_subdirectories(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        for dep_name in ("declared", "undeclared"):
            init_repo(project_dir / "deps" / dep_name / "main", env)
        parent = project_dir / "config" / "worktrees" / "parent"
        (parent / "subdir").mkdir(parents=True)
        (parent / "config.toml").write_text('[deps]\ndeclared = "dev"\n', encoding="utf-8")
        (parent / ".env").write_text("FOO=bar\n", encoding="utf-8")
        (parent / ".env.local").write_text("BAZ=qux\n", encoding="utf-8")

        ensure_dependency_configs_for_branch(
            project_dir=project_dir, branch="child", parent_branch="parent"
        )

        child = project_dir / "config" / "worktrees" / "child"
        assert sorted(path.name for path in child.iterdir()) == [
            ".env",
            ".env.local",
            "config.toml",
        ]
        assert (child / ".env").read_text(encoding="utf-8") == "FOO=bar\n"
        assert (child / ".env.local").read_text(encoding="utf-8") == "BAZ=qux\n"
        assert read_deps_table(child / "config.toml") == {"declared": "dev"}

    def test_parent_branch_seeds_an_existing_empty_child_directory(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        (project_dir / "deps").mkdir()
        _declare(project_dir, "parent", lib="dev")
        (project_dir / "config" / "worktrees" / "child").mkdir(parents=True)

        ensure_dependency_configs_for_branch(
            project_dir=project_dir, branch="child", parent_branch="parent"
        )

        assert read_deps_table(config_toml_file(project_dir, "child")) == {"lib": "dev"}

    def test_parent_branch_does_not_overwrite_a_populated_child_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        _declare(project_dir, "parent", mylib="dev")
        (project_dir / "config" / "worktrees" / "parent" / ".env").write_text(
            "FOO=bar\n", encoding="utf-8"
        )
        _declare(project_dir, "child", mylib="custom")

        ensure_dependency_configs_for_branch(
            project_dir=project_dir, branch="child", parent_branch="parent"
        )

        assert read_deps_table(config_toml_file(project_dir, "child")) == {"mylib": "custom"}
        assert not (project_dir / "config" / "worktrees" / "child" / ".env").exists()

    def test_a_missing_parent_config_seeds_only_the_main_dependencies(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        _declare(project_dir, None, mylib="main")

        ensure_dependency_configs_for_branch(
            project_dir=project_dir, branch="child", parent_branch="absent"
        )

        child = project_dir / "config" / "worktrees" / "child"
        assert [path.name for path in child.iterdir()] == ["config.toml"]
        assert read_deps_table(child / "config.toml") == {"mylib": "main"}

    def test_parent_branch_child_also_gets_the_main_workspaces_dependencies(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """The child has its parent's dependencies, which include the main workspace's."""
        project_dir = _project(tmp_path)
        for dep_name in ("from-main", "from-parent"):
            init_repo(project_dir / "deps" / dep_name / "main", env)
        _declare(project_dir, None, **{"from-main": "main"})
        _declare(project_dir, "parent", **{"from-parent": "main"})

        ensure_dependency_configs_for_branch(
            project_dir=project_dir, branch="child", parent_branch="parent"
        )

        assert read_deps_table(config_toml_file(project_dir, "child")) == {
            "from-main": "main",
            "from-parent": "main",
        }


class TestDefaultCheckout:
    """The checkout a branch workspace selects for a dependency it inherits."""

    def _selected(self, project_dir: Path) -> dict[str, str]:
        _declare(project_dir, None, lib="main")
        ensure_dependency_configs_for_branch(project_dir=project_dir, branch="unknown")
        return read_deps_table(config_toml_file(project_dir, "unknown"))

    def test_dependency_root_can_be_the_main_checkout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "lib", env)

        assert self._selected(project_dir) == {"lib": "."}

    def test_linked_worktree_does_not_outrank_main_checkout(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        dep_dir = project_dir / "deps" / "lib"
        main = init_repo(dep_dir / "main", env)
        add_linked_worktree(main, dep_dir / "aaa-feature", env, branch="feature")

        assert self._selected(project_dir) == {"lib": "main"}

    def test_shallowest_checkout_wins_over_a_deeper_one(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        """Depth beats name: a nested checkout never outranks a top-level one."""
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "lib" / "zzz", env)
        init_repo(project_dir / "deps" / "lib" / "aaa" / "nested", env)

        assert self._selected(project_dir) == {"lib": "zzz"}

    def test_deeper_checkout_is_used_when_it_is_the_only_one(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = _project(tmp_path)
        init_repo(project_dir / "deps" / "lib" / "aaa" / "nested", env)

        assert self._selected(project_dir) == {"lib": "aaa/nested"}


# ---------------------------------------------------------------------------
# update_all_project_dependency_configs
# ---------------------------------------------------------------------------


class TestUpdateAllProjectDependencyConfigs:
    def _project_repo(self, tmp_path: Path, env: dict[str, str]) -> Path:
        project_dir = tmp_path / "proj"
        init_repo(project_dir / "repo", env)
        init_repo(project_dir / "deps" / "mylib" / "main", env)
        return project_dir

    def test_creates_configs_for_the_main_and_each_project_worktree(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = self._project_repo(tmp_path, env)
        repo = project_dir / "repo"
        worktrees = project_dir / "worktrees"
        add_linked_worktree(repo, worktrees / "feat", env, branch="feat")
        add_linked_worktree(repo, worktrees / "nested", env, branch="team/nested")
        add_linked_worktree(repo, tmp_path / "outside", env, branch="outside")
        git_run(repo, ["worktree", "add", "-q", "--detach", str(worktrees / "detached")], env)
        _declare(project_dir, None, mylib="main")

        update_all_project_dependency_configs(project_dir, env=env)

        configs = sorted(
            str(path.relative_to(project_dir / "config"))
            for path in (project_dir / "config").rglob("config.toml")
        )
        assert configs == [
            "config.toml",
            "worktrees/feat/config.toml",
            "worktrees/team/nested/config.toml",
        ]
        assert read_deps_table(config_toml_file(project_dir, None)) == {"mylib": "main"}
        assert read_deps_table(config_toml_file(project_dir, "feat")) == {"mylib": "main"}

    def test_a_worktree_nested_in_a_branch_workspace_gets_no_workspace_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = self._project_repo(tmp_path, env)
        repo = project_dir / "repo"
        feat = add_linked_worktree(repo, project_dir / "worktrees" / "feat", env, branch="feat")
        add_linked_worktree(repo, feat / ".agent-files" / "task", env, branch="task")

        update_all_project_dependency_configs(project_dir, env=env)

        configs = sorted(
            str(path.relative_to(project_dir / "config"))
            for path in (project_dir / "config").rglob("config.toml")
        )
        assert configs == ["config.toml", "worktrees/feat/config.toml"]

    def test_a_worktree_on_the_main_branch_gets_no_workspace_config(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = self._project_repo(tmp_path, env)
        worktree = project_dir / "worktrees" / "main"
        git_run(project_dir / "repo", ["worktree", "add", "-q", "-f", str(worktree), "main"], env)

        update_all_project_dependency_configs(project_dir, env=env)

        assert sorted((project_dir / "config").iterdir()) == [config_toml_file(project_dir, None)]

    def test_creates_an_empty_main_config_and_keeps_an_existing_one(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        project_dir = tmp_path / "proj"
        init_repo(project_dir / "repo", env)

        update_all_project_dependency_configs(project_dir, env=env)
        created = config_toml_file(project_dir, None).read_text(encoding="utf-8")
        config_toml_file(project_dir, None).write_text('[project]\nname = "p"\n', encoding="utf-8")
        update_all_project_dependency_configs(project_dir, env=env)

        assert created == ""
        assert config_toml_file(project_dir, None).read_text(encoding="utf-8") == (
            '[project]\nname = "p"\n'
        )


class TestUpdateDependencyConfigsWithExistingEntry:
    @pytest.mark.parametrize("config_branch", [None, "feat"], ids=["main", "workspace"])
    @pytest.mark.parametrize(
        ("entry", "kept"),
        [("other", True), ("gone", False), ("../otherlib/main", False)],
        ids=["checkout", "dangling", "outside"],
    )
    def test_keeps_only_an_entry_naming_a_checkout_of_the_dependency(
        self,
        tmp_path: Path,
        env: dict[str, str],
        config_branch: str | None,
        entry: str,
        kept: bool,
    ) -> None:
        project_dir = tmp_path / "proj"
        (project_dir / "repo").mkdir(parents=True)
        deps_dir = project_dir / "deps"
        mylib = init_repo(deps_dir / "mylib" / "main", env)
        for branch in ("feat", "other"):
            add_linked_worktree(mylib, mylib.parent / branch, env, branch=branch)
        init_repo(deps_dir / "otherlib" / "main", env)
        update_dependency_config(
            project_dir=project_dir, dep_name="mylib", dep_branch=entry, config_branch=config_branch
        )

        update_dependency_configs(project_dir, config_branch)

        default = "main" if config_branch is None else "feat"
        assert read_deps_table(config_toml_file(project_dir, config_branch)) == {
            "mylib": entry if kept else default
        }


class TestUpdateDependencyConfigsForBranchNoCheckout:
    def test_skips_dep_with_no_matching_checkout(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        (project_dir / "deps" / "orphan").mkdir(parents=True)
        _declare(project_dir, None, orphan="main")

        update_dependency_configs(project_dir, "feat")

        assert not config_toml_file(project_dir, "feat").exists()


# ---------------------------------------------------------------------------
# remove_dependency_entries / reselect_dependency_checkout
# ---------------------------------------------------------------------------


class TestDependencyEntriesOfRemovedCheckouts:
    def _declare_everywhere(self, project_dir: Path) -> None:
        _write_deps(project_dir, None, 'mylib = "main"\nother = "main"\n')
        _write_deps(project_dir, "feat/a", 'mylib = "./feat"\n')
        _write_deps(project_dir, "feat/b", 'other = "feat"\n')
        _write_deps(project_dir, "feat/c", "")

    def test_removing_a_dependency_deletes_its_entry_from_every_config(
        self, tmp_path: Path
    ) -> None:
        self._declare_everywhere(tmp_path)

        changed = remove_dependency_entries(tmp_path, "mylib")

        assert changed == [config_toml_file(tmp_path, None), config_toml_file(tmp_path, "feat/a")]
        assert read_deps_table(config_toml_file(tmp_path, None)) == {"other": "main"}
        assert read_deps_table(config_toml_file(tmp_path, "feat/a")) == {}
        assert read_deps_table(config_toml_file(tmp_path, "feat/b")) == {"other": "feat"}

    def test_reselecting_points_only_the_entries_of_the_removed_checkout_elsewhere(
        self, tmp_path: Path
    ) -> None:
        self._declare_everywhere(tmp_path)

        changed = reselect_dependency_checkout(
            tmp_path, "mylib", tmp_path / "deps" / "mylib" / "feat", "main"
        )

        assert changed == [config_toml_file(tmp_path, "feat/a")]
        assert read_deps_table(config_toml_file(tmp_path, "feat/a")) == {"mylib": "main"}
        assert read_deps_table(config_toml_file(tmp_path, "feat/b")) == {"other": "feat"}
