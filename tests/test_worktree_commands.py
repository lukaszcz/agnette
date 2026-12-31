"""`agm worktree` over real repositories, through the in-process CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._agm_helpers import invoke_agm
from tests._git_helpers import (
    add_linked_worktree,
    clone_local_remote,
    commit_file,
    git_output,
    git_run,
    init_repo,
)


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

    result = invoke_agm("worktree", "new", "-d", str(tmp_path / "elsewhere"), "topic")

    assert result.exit_code == 0
    assert (tmp_path / "elsewhere" / "topic" / "README.md").is_file()
    assert git_output(config, ["status", "--porcelain"], env) == ""
    assert git_output(config, ["ls-files", "worktrees/topic"], env) != ""


@pytest.mark.parametrize("fetch", [True, False])
def test_new_finds_a_branch_published_since_the_last_fetch_only_when_told_to_fetch(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, fetch: bool
) -> None:
    source, repo = clone_local_remote(
        tmp_path, env, source_name="source", clone_name="project/repo"
    )
    (tmp_path / "project" / "worktrees").mkdir()
    git_run(source, ["checkout", "-q", "-b", "topic"], env)
    commit_file(source, env, name="topic.txt", content="topic\n")
    monkeypatch.chdir(repo)

    result = invoke_agm("worktree", "new", *(["--fetch"] if fetch else []), "topic")

    assert result.exit_code == 0
    worktree = tmp_path / "project" / "worktrees" / "topic"
    assert git_output(worktree, ["branch", "--show-current"], env) == "topic"
    assert (worktree / "topic.txt").exists() is fetch


def test_new_in_a_plain_repository_keeps_its_worktrees_inside(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "plain", env)
    monkeypatch.chdir(repo)

    result = invoke_agm("worktree", "new", "topic")

    assert result.exit_code == 0
    assert git_output(repo / "worktrees" / "topic", ["branch", "--show-current"], env) == "topic"


def test_new_run_in_a_worktree_keeps_the_existing_worktree_of_its_branch(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = project / "worktrees" / "feature"
    monkeypatch.chdir(worktree)

    result = invoke_agm("worktree", "new", "feature")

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

    result = invoke_agm("worktree", "remove", "feature")

    assert result.exit_code == 0
    assert not worktree.exists()
    assert git_output(repo, ["branch", "--format=%(refname:short)"], env) == "main"


def test_remove_run_in_a_worktree_rejects_the_main_workspace(
    project: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project / "worktrees" / "feature")

    result = invoke_agm("worktree", "remove", "main")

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

    assert invoke_agm("worktree", "remove", "feature").exit_code != 0
    assert (worktree / "README.md").is_file()

    assert invoke_agm("worktree", "remove", "-f", "feature").exit_code == 0
    assert not worktree.exists()
    assert _branches(project, env) == ["main"]
