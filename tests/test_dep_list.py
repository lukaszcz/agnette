"""Tests for agnette.agm.commands.dep.list."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.cli as cli
import agnette.agm.commands.dep.list as dep_list_cmd
from agnette.agm.project.dependency_env import read_deps_table
from agnette.core.toml import TomlFileError
from tests._git_helpers import add_linked_worktree, init_repo


def _invoke(runner: CliRunner, argv: list[str]) -> Result:
    return runner.invoke(get_command(cli.app), argv, prog_name="agm")


# ---------------------------------------------------------------------------
# read_deps_table (imported from dependency_env)
# ---------------------------------------------------------------------------


class TestReadDepsFromToml:
    def test_reads_valid_toml(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "[deps]" + "\n" + 'mylib = "main"' + "\n" + 'other = "develop"' + "\n",
            encoding="utf-8",
        )
        result = read_deps_table(config_file)
        assert result == {"mylib": "main", "other": "develop"}

    def test_returns_empty_for_missing_file(self, tmp_path: Path) -> None:
        config_file = tmp_path / "missing.toml"
        result = read_deps_table(config_file)
        assert result == {}

    def test_returns_empty_when_no_deps_table(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "[run]" + "\n" + 'runner = "echo"' + "\n",
            encoding="utf-8",
        )
        result = read_deps_table(config_file)
        assert result == {}

    def test_skips_non_string_values(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "[deps]" + "\n" + 'mylib = "main"' + "\n" + "count = 42" + "\n",
            encoding="utf-8",
        )
        result = read_deps_table(config_file)
        assert result == {"mylib": "main"}

    def test_skips_empty_string_values(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "[deps]" + "\n" + 'mylib = ""' + "\n" + 'other = "dev"' + "\n",
            encoding="utf-8",
        )
        result = read_deps_table(config_file)
        assert result == {"other": "dev"}

    def test_raises_on_corrupt_toml(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.toml"
        config_file.write_text("this is not valid toml {{{", encoding="utf-8")
        with pytest.raises(TomlFileError) as raised:
            read_deps_table(config_file)
        assert raised.value.path == config_file


# ---------------------------------------------------------------------------
# list_deps over a real split project
# ---------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path, env: dict[str, str]) -> Path:
    """A split-layout project whose ``repo/`` is a real repository."""
    project_dir = tmp_path / "project"
    init_repo(project_dir / "repo", env)
    (project_dir / "config").mkdir()
    return project_dir


def _branch_workspace(project: Path, env: dict[str, str], branch: str) -> Path:
    return add_linked_worktree(project / "repo", project / "worktrees" / branch, env, branch=branch)


def _list(
    capsys: pytest.CaptureFixture[str], *, verbose: bool = False, all_checkouts: bool = False
) -> list[str]:
    dep_list_cmd.run(verbose=verbose, all_checkouts=all_checkouts)
    return capsys.readouterr().out.splitlines()


class TestListDepsCurrentWorkspace:
    @pytest.mark.parametrize(
        ("verbose", "expected"),
        [
            (False, ["mylib/main", "other/v2"]),
            (True, ["mylib/main  {deps}/mylib/main", "other/v2  {deps}/other/v2"]),
        ],
    )
    def test_lists_the_main_workspace_dependencies(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        verbose: bool,
        expected: list[str],
    ) -> None:
        (project / "config" / "config.toml").write_text(
            '[deps]\nother = "v2"\nmylib = "main"\n', encoding="utf-8"
        )
        monkeypatch.chdir(project / "repo")

        deps = str(project / "deps")
        assert _list(capsys, verbose=verbose) == [line.format(deps=deps) for line in expected]

    @pytest.mark.parametrize(
        ("verbose", "expected"),
        [
            (False, ["inherited/main", "own/feature", "shared/feature"]),
            (
                True,
                [
                    "inherited/main  {deps}/inherited/main  (inherited)",
                    "own/feature  {deps}/own/feature",
                    "shared/feature  {deps}/shared/feature",
                ],
            ),
        ],
    )
    def test_branch_workspace_lists_the_main_workspaces_dependencies_too(
        self,
        project: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        verbose: bool,
        expected: list[str],
    ) -> None:
        """Regression: only the workspace's own entries were listed, unlike its environment."""
        (project / "config" / "worktrees" / "feature").mkdir(parents=True)
        (project / "config" / "config.toml").write_text(
            '[deps]\ninherited = "main"\nshared = "main"\n', encoding="utf-8"
        )
        (project / "config" / "worktrees" / "feature" / "config.toml").write_text(
            '[deps]\nown = "feature"\nshared = "feature"\n', encoding="utf-8"
        )
        monkeypatch.chdir(_branch_workspace(project, env, "feature"))

        deps = str(project / "deps")
        assert _list(capsys, verbose=verbose) == [line.format(deps=deps) for line in expected]

    def test_no_dependencies_print_nothing(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (project / "config" / "config.toml").write_text("", encoding="utf-8")
        monkeypatch.chdir(project / "repo")

        assert _list(capsys) == []


class TestListDepsAll:
    def test_lists_every_checkout_on_disk_sorted_by_dependency_and_depth(
        self,
        project: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        deps = project / "deps"
        for checkout in ("mylib/main", "mylib/feature", "mylib/sub/deep", "other/develop"):
            init_repo(deps / checkout, env)
        init_repo(deps / "rooted", env)  # a dependency directory that is itself a repo
        (deps / "readme.txt").write_text("not a dependency", encoding="utf-8")
        (deps / "mylib" / "notes.txt").write_text("not a checkout", encoding="utf-8")
        (deps / "mylib" / "plain").mkdir()
        (deps / "empty" / "plain").mkdir(parents=True)
        (project / "config" / "config.toml").write_text(
            '[deps]\nundeclared-elsewhere = "main"\n', encoding="utf-8"
        )
        monkeypatch.chdir(project / "repo")

        assert _list(capsys, all_checkouts=True) == [
            "mylib/feature",
            "mylib/main",
            "mylib/sub/deep",
            "other/develop",
        ]

    def test_verbose_appends_each_checkout_path(
        self,
        project: Path,
        env: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        init_repo(project / "deps" / "mylib" / "main", env)
        monkeypatch.chdir(project)

        assert _list(capsys, verbose=True, all_checkouts=True) == [
            f"mylib/main  {Path('deps') / 'mylib' / 'main'}"
        ]

    @pytest.mark.parametrize("deps_dir_exists", [False, True])
    def test_no_checkouts_print_nothing(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        deps_dir_exists: bool,
    ) -> None:
        if deps_dir_exists:
            (project / "deps").mkdir()
        monkeypatch.chdir(project / "repo")

        assert _list(capsys, all_checkouts=True) == []


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


class TestDepListViaCli:
    @pytest.mark.parametrize(
        "argv, verbose, all_checkouts",
        [
            pytest.param(["dep", "list"], False, False, id="default"),
            pytest.param(["dep", "list", "-v"], True, False, id="verbose"),
            pytest.param(["dep", "list", "--all"], False, True, id="all"),
            pytest.param(["dep", "list", "-v", "--all"], True, True, id="verbose_and_all"),
        ],
    )
    def test_dep_list_via_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        verbose: bool,
        all_checkouts: bool,
    ) -> None:
        runner = CliRunner()
        calls: list[dict[str, bool]] = []

        def record(*, verbose: bool = False, all_checkouts: bool = False) -> None:
            calls.append({"verbose": verbose, "all_checkouts": all_checkouts})

        monkeypatch.setattr(dep_list_cmd, "run", record)
        result = _invoke(runner, argv)
        assert result.exit_code == 0
        assert len(calls) == 1
        assert calls[0]["verbose"] is verbose
        assert calls[0]["all_checkouts"] is all_checkouts
