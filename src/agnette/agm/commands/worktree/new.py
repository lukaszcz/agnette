"""agm worktree new."""

from __future__ import annotations

from agnette.agm.cli_support.args import WorktreeNewArgs
from agnette.agm.project.config_git import commit_config_dir_changes
from agnette.agm.project.layout import discover_current_project_dir, workspace_config_dir
from agnette.agm.project.worktree import ensure_worktree


def run(args: WorktreeNewArgs) -> None:
    ensure_worktree(
        new_branch=args.branch,
        worktrees_dir=args.worktrees_dir,
        branch=None,
        reuse_existing_branch=True,
        fetch=not args.no_fetch,
    )
    project_dir = discover_current_project_dir()
    if project_dir is not None:
        commit_config_dir_changes(
            project_dir,
            f"chore: add config for {args.branch}",
            add_paths=[workspace_config_dir(project_dir, args.branch)],
        )
