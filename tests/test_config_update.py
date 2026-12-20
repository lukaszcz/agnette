"""CLI state and history tests for ``agm config update``."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agnette.agm.cli import app
from tests._git_helpers import add_linked_worktree, git_output, git_run, init_repo


@pytest.mark.parametrize("versioned", [False, True], ids=["unversioned", "versioned"])
def test_config_update_refreshes_checkouts_and_preserves_unrelated_files(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, versioned: bool
) -> None:
    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    add_linked_worktree(repo, project / "worktrees" / "feat" / "app", env, branch="feat/app")
    git_run(repo, ["branch", "not-checked-out"], env)
    dep = init_repo(project / "deps" / "mylib" / "main", env)
    add_linked_worktree(dep, dep.parent / "feat" / "app", env, branch="feat/app")
    config = project / "config"
    if versioned:
        init_repo(config, env)
    else:
        config.mkdir()
    local = config / "local.txt"
    local.write_text("keep unstaged\n", encoding="utf-8")
    main_config = config / "config.toml"
    main_config.write_text('# keep this comment\n[deps]\nmylib = "stale"\n', encoding="utf-8")
    before = git_output(config, ["rev-parse", "HEAD"], env) if versioned else None
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["config", "update"], env=env, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    workspace_config = config / "worktrees" / "feat" / "app" / "config.toml"
    assert tomllib.loads(main_config.read_text())["deps"] == {"mylib": "main"}
    assert tomllib.loads(workspace_config.read_text())["deps"] == {"mylib": "feat/app"}
    assert main_config.read_text().startswith("# keep this comment\n")
    assert not (config / "worktrees" / "not-checked-out" / "config.toml").exists()
    assert local.read_text() == "keep unstaged\n"
    if versioned:
        after = git_output(config, ["rev-parse", "HEAD"], env)
        assert after != before
        assert set(
            git_output(config, ["show", "--pretty=", "--name-only", "HEAD"], env).splitlines()
        ) == {
            "config.toml",
            "worktrees/feat/app/config.toml",
        }
        assert git_output(config, ["status", "--short"], env) == "?? local.txt"
        assert (
            git_output(config, ["show", "HEAD:worktrees/feat/app/config.toml"], env)
            == workspace_config.read_text().strip()
        )

        repeated = CliRunner().invoke(app, ["config", "update"], env=env, catch_exceptions=False)

        assert repeated.exit_code == 0, repeated.output
        assert git_output(config, ["rev-parse", "HEAD"], env) == after


def test_config_update_keeps_a_switched_dependency_checkout(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: every ``[deps]`` entry was reset, discarding ``agm dep switch`` selections."""

    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    worktree = project / "worktrees" / "feat" / "app"
    add_linked_worktree(repo, worktree, env, branch="feat/app")
    dep = init_repo(project / "deps" / "mylib" / "main", env)
    add_linked_worktree(dep, dep.parent / "feat" / "app", env, branch="feat/app")
    add_linked_worktree(dep, dep.parent / "other", env, branch="other")
    config = project / "config"
    config.mkdir()
    runner = CliRunner()
    for workspace in (repo, worktree):
        monkeypatch.chdir(workspace)
        switched = runner.invoke(app, ["dep", "switch", "mylib", "other"], env=env)
        assert switched.exit_code == 0, switched.output

    result = runner.invoke(app, ["config", "update"], env=env, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    for config_file in (
        config / "config.toml",
        config / "worktrees" / "feat" / "app" / "config.toml",
    ):
        assert tomllib.loads(config_file.read_text())["deps"] == {"mylib": "other"}


def test_config_update_declares_no_dependency_for_a_workspace(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: every dependency directory on disk was added to every workspace config."""

    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    for branch in ("owner", "unrelated"):
        add_linked_worktree(repo, project / "worktrees" / branch, env, branch=branch)
    for dep in ("shared", "owned", "orphan"):
        init_repo(project / "deps" / dep / "main", env)
    config = project / "config"
    (config / "worktrees" / "owner").mkdir(parents=True)
    (config / "config.toml").write_text('[deps]\nshared = "main"\n', encoding="utf-8")
    (config / "worktrees" / "owner" / "config.toml").write_text(
        '[deps]\nowned = "main"\n', encoding="utf-8"
    )
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["config", "update"], env=env, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    selected = {
        workspace: tomllib.loads((config / workspace / "config.toml").read_text()).get("deps")
        for workspace in ("", "worktrees/owner", "worktrees/unrelated")
    }
    assert selected == {
        "": {"shared": "main"},
        "worktrees/owner": {"owned": "main", "shared": "main"},
        "worktrees/unrelated": {"shared": "main"},
    }


def test_config_update_outside_a_project_fails_without_writing(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    result = CliRunner().invoke(app, ["config", "update"], env=env)

    assert result.exit_code == 1
    assert list(outside.iterdir()) == []
