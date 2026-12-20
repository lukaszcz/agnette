"""Environment helpers for AgM workspaces."""

from __future__ import annotations

from pathlib import Path

from agnette.agm.project.dependency_env import load_dependency_env
from agnette.agm.project.layout import (
    CurrentWorkspace,
    current_workspace,
    project_config_dir,
    project_repo_dir,
    require_current_project_dir,
    workspace_config_dir,
)
from agnette.core.env import clone_env, load_config_dotenv_files, source_env_file


def load_workspace_env(
    project_dir: Path,
    branch: str | None,
    *,
    workspace_dir: Path,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return *env* refreshed from the project and *branch* workspace config files."""

    resolved_env = clone_env(env)
    resolved_env["PROJ_DIR"] = str(project_dir)
    resolved_env["REPO_DIR"] = str(workspace_dir)
    config_dirs = [project_config_dir(project_dir)]
    if branch is not None:
        config_dirs.append(workspace_config_dir(project_dir, branch))

    resolved_env = load_dependency_env(project_dir=project_dir, branch=branch, env=resolved_env)
    for env_dir in config_dirs:
        resolved_env = load_config_dotenv_files([env_dir], resolved_env)
        resolved_env = source_env_file(env_dir / "env.sh", resolved_env, cwd=workspace_dir)
    return resolved_env


def current_project_workspace(
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[Path, CurrentWorkspace]:
    """Return the current project and its current workspace, the main one outside any."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    project_dir = require_current_project_dir(current)
    workspace = current_workspace(project_dir, cwd=cwd, env=env)
    if workspace is None:
        repo_dir = project_repo_dir(project_dir)
        workspace = CurrentWorkspace(
            workspace_dir=repo_dir if repo_dir.is_dir() else current, branch=None
        )
    return project_dir, workspace


def load_current_workspace_env(
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return the config-refreshed environment for the current AgM workspace."""

    project_dir, workspace = current_project_workspace(cwd=cwd, env=env)
    return load_workspace_env(
        project_dir, workspace.branch, workspace_dir=workspace.workspace_dir, env=env
    )
