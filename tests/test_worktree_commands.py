"""`agm worktree` over real repositories, through the in-process CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

from agnette.agm.cli import app
from tests._git_helpers import add_linked_worktree, commit_file, git_output, git_run, init_repo


def _worktree(*argv: str) -> Result:
    return CliRunner().invoke(get_command(app), ["worktree", *argv], prog_name="agm")


@pytest.fixture
def project(tmp_path: Path, env: dict[str, str]) -> Path:
    """A split project with a versioned config and a ``feature`` branch workspace."""
    root = tmp_path / "project"
    repo = init_repo(root / "repo", env)
    init_repo(root / "config", env)
    add_linked_worktree(repo, root / "worktrees" / "feature", env, branch="feature")
    return root


def _branches(project: Path, env: dict[str, str]) -> list[str]:
    listing = git_output(project / "repo", ["branch", "--format=%(refname:short)"], env)
    return listing.splitlines()


def test_new_commits_the_workspace_config_of_a_worktree_outside_the_project(
    project: Path, tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project / "config"
    init_repo(project / "deps" / "mylib" / "main", env)
    commit_file(config, env, name="config.toml", content='[deps]\nmylib = "main"\n')
    monkeypatch.chdir(project)

    result = _worktree("new", "-d", str(tmp_path / "elsewhere"), "topic")

    assert result.exit_code == 0
    assert (tmp_path / "elsewhere" / "topic" / "README.md").is_file()
    assert git_output(config, ["status", "--porcelain"], env) == ""
    assert git_output(config, ["ls-files", "worktrees/topic"], env) != ""


def test_new_run_in_a_worktree_keeps_the_existing_worktree_of_its_branch(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = project / "worktrees" / "feature"
    monkeypatch.chdir(worktree)

    result = _worktree("new", "feature")

    assert result.exit_code == 0
    assert git_output(worktree, ["branch", "--show-current"], env) == "feature"


@pytest.mark.parametrize("in_project", [True, False])
def test_remove_run_in_the_worktree_removes_it_and_its_branch(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, in_project: bool
) -> None:
    if not in_project:
        project = project.rename(project.with_name("worktrees-only"))
        plain = project / "plain"
        (project / "repo").rename(plain)
        git_run(plain, ["worktree", "repair", str(project / "worktrees" / "feature")], env)
        (project / "worktrees").rename(project / "checkouts")
        git_run(plain, ["worktree", "repair", str(project / "checkouts" / "feature")], env)
    repo = project / ("repo" if in_project else "plain")
    worktree = project / ("worktrees" if in_project else "checkouts") / "feature"
    monkeypatch.chdir(worktree)

    result = _worktree("remove", "feature")

    assert result.exit_code == 0
    assert not worktree.exists()
    assert git_output(repo, ["branch", "--format=%(refname:short)"], env) == "main"


def test_remove_run_in_a_worktree_rejects_the_main_workspace(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project / "worktrees" / "feature")

    result = _worktree("remove", "main")

    assert result.exit_code == 1
    assert "main workspace" in result.stderr
    assert (project / "repo" / "README.md").is_file()
    assert _branches(project, env) == ["feature", "main"]


def test_only_a_forced_remove_overrides_a_lock(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = project / "worktrees" / "feature"
    git_run(project / "repo", ["worktree", "lock", str(worktree)], env)
    monkeypatch.chdir(project)

    assert _worktree("remove", "feature").exit_code != 0
    assert (worktree / "README.md").is_file()

    assert _worktree("remove", "-f", "feature").exit_code == 0
    assert not worktree.exists()
    assert _branches(project, env) == ["main"]
