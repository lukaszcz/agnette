"""agm workspace close."""

from __future__ import annotations

import sys
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.agm.cli_support.args import CloseArgs
from agnette.agm.project.config_git import commit_config_dir_changes
from agnette.agm.project.layout import (
    branch_session_name,
    is_main_workspace_branch,
    project_repo_dir,
    project_workspaces,
    require_current_project_dir,
    workspace_config_dir,
)
from agnette.agm.project.workspace_env import load_workspace_env
from agnette.agm.project.workspace_shell import remove_workspace_shell
from agnette.agm.project.worktree import remove_worktree_at
from agnette.agm.tmux.session import close_tmux_session, session_running
from agnette.core import dry_run, fs
from agnette.core.path import display_path
from agnette.util.text import name_clause


def _remove_workspace_config(*, proj_dir: Path, branch: str, env: dict[str, str]) -> None:
    config_dir = workspace_config_dir(proj_dir, branch)
    if not config_dir.exists():
        return

    if config_dir.is_dir():
        fs.rmtree(config_dir)
    else:
        fs.unlink(config_dir)

    commit_config_dir_changes(
        proj_dir,
        f"chore: remove config for {branch}",
        add_paths=[config_dir],
        env=env,
    )


def close_workspace(
    *,
    branch: str,
    force: bool = False,
    force_delete: bool = False,
    keep_branch: bool = False,
    keep_workspace: bool = False,
    cwd: Path | None = None,
) -> None:
    current = Path.cwd() if cwd is None else cwd.resolve()
    proj_dir = require_current_project_dir(current)
    repo_dir = project_repo_dir(proj_dir)
    repo_branch = git_helpers.current_branch(repo_dir)
    if is_main_workspace_branch(branch, repo_branch=repo_branch):
        print(
            (
                f"error: '{branch}' is the main workspace at "
                f"{display_path(repo_dir, cwd=current)}, which cannot be closed; to close only its "
                f"tmux session, use 'agm tmux close {branch_session_name(proj_dir, branch)}'"
            ),
            file=sys.stderr,
        )
        raise SystemExit(1)

    # --force implies force_delete as well (git branch -D semantics).
    effective_force_delete = force or force_delete

    workspaces = {ws.name: ws for ws in project_workspaces(proj_dir) if not ws.main}
    workspace = workspaces.get(branch)
    if workspace is None:
        known = name_clause(branch, workspaces, "workspaces") or "there is only the main one"
        print(f"error: no workspace named '{branch}'; {known}", file=sys.stderr)
        raise SystemExit(1)

    if not keep_workspace:
        # Pre-check: verify the branch can be deleted before removing the Git worktree.
        # Uses default environment; project-specific env is not needed for git checks.
        if not keep_branch and not git_helpers.branch_can_delete(
            repo_dir, branch, force=effective_force_delete
        ):
            if not git_helpers.local_branch_exists(repo_dir, branch):
                print(
                    f"error: branch '{branch}' does not exist; use --keep-branch to close its "
                    "workspace without deleting a branch",
                    file=sys.stderr,
                )
            else:
                print(
                    f"error: branch '{branch}' is not fully merged; use --keep-branch to keep it, "
                    "or -D to delete it with its unmerged commits",
                    file=sys.stderr,
                )
            raise SystemExit(1)

        remove_worktree_at(
            repo_dir=repo_dir,
            worktree_path=workspace.path,
            force=force,
            branch=branch,
            force_delete=effective_force_delete,
            delete_branch=not keep_branch,
        )
    env = load_workspace_env(proj_dir, None, workspace_dir=repo_dir)
    if not keep_workspace:
        _remove_workspace_config(proj_dir=proj_dir, branch=branch, env=env)
    session_name = branch_session_name(proj_dir, branch)
    # A workspace need not have a running session; a dry run plans without consulting tmux.
    if dry_run.enabled() or session_running(session_name, cwd=repo_dir, env=env):
        close_tmux_session(session_name=session_name, cwd=repo_dir, env=env)
    remove_workspace_shell(session_name)


def run(args: CloseArgs) -> None:
    close_workspace(
        branch=args.branch,
        force=args.force,
        force_delete=args.force_delete,
        keep_branch=args.keep_branch,
        keep_workspace=args.keep_workspace,
    )
