"""Tests for project discovery from a working directory and workspace environments."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agnette.agm.project.dependency_env import current_config_branch
from agnette.agm.project.layout import current_workspace, discover_current_project_dir
from agnette.agm.project.workspace_env import load_current_workspace_env, load_workspace_env
from tests._git_helpers import add_linked_worktree, init_repo


@pytest.mark.parametrize("relative_cwd", ["", "repo", "repo/src", "worktrees/feat/branch"])
def test_current_project_dir_from_any_split_project_location(
    tmp_path: Path, env: dict[str, str], relative_cwd: str
) -> None:
    project = tmp_path / "proj"
    init_repo(project / "repo", env)
    cwd = project / relative_cwd
    cwd.mkdir(parents=True, exist_ok=True)

    assert discover_current_project_dir(cwd) == project


def _branch_workspace_of_other_project(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Return a project and a ``feat`` workspace of another project."""
    project = tmp_path / "proj"
    init_repo(project / "repo", env)
    other = tmp_path / "other"
    other_repo = init_repo(other / "repo", env)
    workspace = add_linked_worktree(other_repo, other / "worktrees" / "feat", env, branch="feat")
    monkeypatch.delenv("REPO_DIR", raising=False)
    monkeypatch.delenv("PROJ_DIR", raising=False)
    return project, workspace


def test_load_workspace_env_exposes_repo_dir_to_sourced_scripts(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "proj"
    config_dir = project / "config"
    config_dir.mkdir(parents=True)
    workspace_dir = project / "worktrees" / "feat"
    workspace_dir.mkdir(parents=True)
    (config_dir / "env.sh").write_text(
        'export CAPTURE_PROJ_DIR="$PROJ_DIR"\nexport CAPTURE_REPO_DIR="$REPO_DIR"\n',
        encoding="utf-8",
    )

    loaded_env = load_workspace_env(project, "feat", workspace_dir=workspace_dir, env=env)

    assert loaded_env["PROJ_DIR"] == str(project)
    assert loaded_env["REPO_DIR"] == str(workspace_dir)
    assert loaded_env["CAPTURE_PROJ_DIR"] == str(project)
    assert loaded_env["CAPTURE_REPO_DIR"] == str(workspace_dir)


def test_load_workspace_env_overrides_existing_env_from_env_sh(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "proj"
    config_dir = project / "config"
    config_dir.mkdir(parents=True)
    workspace_dir = project / "repo"
    workspace_dir.mkdir()
    env["HOLDIR"] = "/before"
    (config_dir / "env.sh").write_text(
        'export HOLDIR="$PROJ_DIR/hold"\n',
        encoding="utf-8",
    )

    loaded_env = load_workspace_env(project, None, workspace_dir=workspace_dir, env=env)

    assert loaded_env["HOLDIR"] == f"{project}/hold"


def test_workspace_dotenv_interpolation_uses_current_paths_and_shell_layers(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    config_dir = project / "config"
    branch_config_dir = config_dir / "worktrees" / "feat"
    branch_config_dir.mkdir(parents=True)
    workspace_dir = project / "worktrees" / "feat"
    workspace_dir.mkdir(parents=True)
    monkeypatch.setenv("PROJ_DIR", "/previous-project")
    monkeypatch.setenv("REPO_DIR", "/previous-workspace")
    (config_dir / ".env").write_text("PROJECT_CACHE=${PROJ_DIR}/cache\n")
    (config_dir / "env.sh").write_text('export SHELL_CACHE="$PROJECT_CACHE/shell"\n')
    (branch_config_dir / ".env").write_text(
        "WORKSPACE_CACHE=${REPO_DIR}/cache\nINHERITED_CACHE=${SHELL_CACHE}/branch\n"
    )

    loaded_env = load_workspace_env(project, "feat", workspace_dir=workspace_dir, env=env)

    assert loaded_env["PROJECT_CACHE"] == f"{project}/cache"
    assert loaded_env["WORKSPACE_CACHE"] == f"{workspace_dir}/cache"
    assert loaded_env["INHERITED_CACHE"] == f"{project}/cache/shell/branch"


def test_current_config_branch_ignores_cwd_from_other_project(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, other_workspace = _branch_workspace_of_other_project(tmp_path, env, monkeypatch)

    assert current_config_branch(other_workspace.parent.parent, cwd=other_workspace) == "feat"
    assert current_config_branch(project, cwd=other_workspace) is None


def test_load_workspace_env_applies_dotenv_precedence_before_env_sh(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "proj"
    config_dir = project / "config"
    workspace_config_dir = config_dir / "worktrees" / "feat"
    workspace_config_dir.mkdir(parents=True)
    workspace_dir = project / "worktrees" / "feat"
    workspace_dir.mkdir(parents=True)

    (config_dir / ".env").write_text("SHARED=project-dotenv\nPROJECT_ONLY=1\n", encoding="utf-8")
    (config_dir / ".env.local").write_text(
        "SHARED=project-local\nPROJECT_LOCAL_ONLY=1\n",
        encoding="utf-8",
    )
    (config_dir / "env.sh").write_text(
        'export PROJECT_ENV_SH="$SHARED"\nexport SHARED="project-env-sh"\n',
        encoding="utf-8",
    )

    (workspace_config_dir / ".env").write_text(
        "SHARED=branch-dotenv\nBRANCH_ONLY=1\n",
        encoding="utf-8",
    )
    (workspace_config_dir / ".env.local").write_text(
        "SHARED=branch-local\nBRANCH_LOCAL_ONLY=1\n",
        encoding="utf-8",
    )
    (workspace_config_dir / "env.sh").write_text(
        'export BRANCH_ENV_SH="$SHARED"\nexport SHARED="branch-env-sh"\n',
        encoding="utf-8",
    )

    loaded_env = load_workspace_env(project, "feat", workspace_dir=workspace_dir, env=env)

    assert loaded_env["PROJECT_ONLY"] == "1"
    assert loaded_env["PROJECT_LOCAL_ONLY"] == "1"
    assert loaded_env["BRANCH_ONLY"] == "1"
    assert loaded_env["BRANCH_LOCAL_ONLY"] == "1"
    assert loaded_env["PROJECT_ENV_SH"] == "project-local"
    assert loaded_env["BRANCH_ENV_SH"] == "branch-local"
    assert loaded_env["SHARED"] == "branch-env-sh"


def test_load_current_workspace_env_uses_current_project_workspace(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "proj"
    repo_dir = project / "repo"
    config_dir = project / "config"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True)
    config_dir.mkdir(parents=True)
    (project / "worktrees").mkdir()
    (config_dir / ".env").write_text("FROM_DOTENV=1\n", encoding="utf-8")
    (config_dir / "env.sh").write_text(
        'export FROM_ENV_SH="$FROM_DOTENV:$REPO_DIR"\n',
        encoding="utf-8",
    )

    loaded_env = load_current_workspace_env(cwd=project, env=env)

    assert loaded_env["PROJ_DIR"] == str(project)
    assert loaded_env["REPO_DIR"] == str(repo_dir)
    assert loaded_env["FROM_DOTENV"] == "1"
    assert loaded_env["FROM_ENV_SH"] == f"1:{repo_dir}"


# --- current_workspace ---


def test_current_workspace_returns_none_for_cwd_outside_project(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, other_workspace = _branch_workspace_of_other_project(tmp_path, env, monkeypatch)

    assert current_workspace(project, cwd=other_workspace) is None


def test_current_workspace_ignores_repo_dir_outside_project(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = tmp_path / "proj"
    repo_dir = project / "repo"
    repo_dir.mkdir(parents=True)
    (project / "worktrees").mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True)
    # REPO_DIR points outside the project — should be ignored
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=outside_dir, env=env, check=True)
    env_with_outside = {**env, "REPO_DIR": str(outside_dir)}

    result = current_workspace(project, cwd=repo_dir, env=env_with_outside)

    assert result is not None
    assert result.branch is None
    # Falls back to cwd-based detection instead of REPO_DIR
    assert result.workspace_dir == repo_dir


def test_current_workspace_ignores_missing_repo_dir(tmp_path: Path, env: dict[str, str]) -> None:
    project = tmp_path / "proj"
    repo_dir = project / "repo"
    repo_dir.mkdir(parents=True)
    (project / "worktrees").mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True)
    env_with_bad = {**env, "REPO_DIR": "/nonexistent/path"}

    result = current_workspace(project, cwd=repo_dir, env=env_with_bad)

    assert result is not None
    assert result.branch is None
    assert result.workspace_dir == repo_dir


def test_current_workspace_ignores_non_git_repo_dir(tmp_path: Path, env: dict[str, str]) -> None:
    project = tmp_path / "proj"
    repo_dir = project / "repo"
    repo_dir.mkdir(parents=True)
    (project / "worktrees").mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True)
    # REPO_DIR points to a non-git dir inside the project
    non_git = project / "some-dir"
    non_git.mkdir()
    env_with_non_git = {**env, "REPO_DIR": str(non_git)}

    result = current_workspace(project, cwd=repo_dir, env=env_with_non_git)

    assert result is not None
    assert result.branch is None
    assert result.workspace_dir == repo_dir
