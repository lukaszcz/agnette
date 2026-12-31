"""`agm workspace list` over real repositories, through the in-process CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._agm_helpers import invoke_agm
from tests._git_helpers import add_linked_worktree, git_run, init_repo


@pytest.fixture
def project(tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Path:
    """Split project with `fix` and `feat` workspaces, the current directory."""

    project_dir = tmp_path / "proj"
    repo_dir = init_repo(project_dir / "repo", env)
    add_linked_worktree(repo_dir, project_dir / "worktrees" / "fix", env, branch="fix")
    add_linked_worktree(repo_dir, project_dir / "worktrees" / "feat", env, branch="feat")
    monkeypatch.chdir(project_dir)
    return project_dir


def _list(*flags: str) -> list[str]:
    result = invoke_agm("workspace", "list", *flags)
    assert (result.exit_code, result.stderr) == (0, "")
    return result.stdout.splitlines()


def test_verbose_shows_workspace_directories(project: Path) -> None:
    lines = _list("-v")

    assert [line[2:].split()[0] for line in lines] == ["main", "feat", "fix"]
    assert lines[0].endswith("repo")
    assert lines[1].endswith(str(Path("worktrees") / "feat"))


@pytest.mark.parametrize(
    ("directory", "expected"),
    [
        (".", ["* main", "  feat", "  fix"]),
        ("repo", ["* main", "  feat", "  fix"]),
        ("worktrees", ["  main", "  feat", "  fix"]),
        ("worktrees/feat", ["  main", "* feat", "  fix"]),
        ("worktrees/fix", ["  main", "  feat", "* fix"]),
    ],
)
def test_lists_the_main_workspace_first_and_marks_the_current_one(
    project: Path, monkeypatch: pytest.MonkeyPatch, directory: str, expected: list[str]
) -> None:
    monkeypatch.chdir(project / directory)

    assert _list() == expected


def test_ignores_git_worktrees_that_are_not_workspaces(
    project: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    repo_dir = project / "repo"
    add_linked_worktree(repo_dir, tmp_path / "elsewhere", env, branch="outside")
    git_run(repo_dir, ["worktree", "add", "-q", "--detach", str(tmp_path / "detached")], env)

    assert _list() == ["* main", "  feat", "  fix"]


def test_shows_detached_and_switched_workspace_state(project: Path, env: dict[str, str]) -> None:
    git_run(project / "repo", ["checkout", "-q", "--detach"], env)
    git_run(project / "worktrees" / "feat", ["checkout", "-q", "--detach"], env)
    git_run(project / "worktrees" / "fix", ["checkout", "-q", "-b", "other"], env)

    assert _list() == ["* (detached)", "  feat (detached)", "  fix (on other)"]


def test_embedded_layout_lists_agm_worktrees(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = init_repo(tmp_path / "proj", env)
    (repo_dir / ".agm" / "worktrees").mkdir(parents=True)
    add_linked_worktree(repo_dir, repo_dir / ".agm" / "worktrees" / "feat", env, branch="feat")
    monkeypatch.chdir(repo_dir)

    assert _list() == ["* main", "  feat"]


def test_outside_a_project_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    result = invoke_agm("workspace", "list")

    assert (result.exit_code, result.stdout) == (1, "")
    assert str(tmp_path) in result.stderr
