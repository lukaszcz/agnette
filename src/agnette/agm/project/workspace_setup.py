"""Setup helpers for AgM workspaces."""

from __future__ import annotations

import os
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.agm.project.layout import branch_session_name, project_config_dir, project_repo_dir
from agnette.agm.project.workspace_env import current_project_workspace, load_workspace_env
from agnette.core import dry_run
from agnette.core.process import require_success


def run_setup(*, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    """Run all configured setup scripts for the current AgM workspace."""

    project_dir, workspace = current_project_workspace(cwd=cwd, env=env)
    workspace_dir = workspace.workspace_dir
    branch = workspace.branch
    if branch is None:
        branch_name = git_helpers.current_branch(project_repo_dir(project_dir), env=env)
    else:
        branch_name = branch
    target_name = branch_session_name(project_dir, branch_name)
    setup_env = load_workspace_env(project_dir, branch, workspace_dir=workspace_dir, env=env)
    config_dir = project_config_dir(project_dir)

    setup_paths = [
        config_dir / "setup.sh",
        workspace_dir / ".config" / "setup.sh",
        workspace_dir / ".setup.sh",
    ]
    runnable_paths = [
        setup_path
        for setup_path in setup_paths
        if setup_path.is_file() and os.access(setup_path, os.X_OK)
    ]
    if not runnable_paths:
        dry_run.print_status(f"No setup scripts found for {target_name}.")
        return

    dry_run.print_status(f"Running setup for {target_name}...")
    for setup_path in runnable_paths:
        # Workspace scripts lie in *workspace_dir*, the project one in *project_dir*.
        setup_label = setup_path.relative_to(
            workspace_dir if setup_path.is_relative_to(workspace_dir) else project_dir
        )
        dry_run.print_status(f"Running {setup_label}...")
        require_success(["bash", str(setup_path)], cwd=workspace_dir, env=setup_env)
    dry_run.print_result(f"Setup complete for {target_name}.")
