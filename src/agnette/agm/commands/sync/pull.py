"""agm sync pull."""

from __future__ import annotations

from pathlib import Path

import agnette.agm.commands.sync.fetch as fetch_command
import agnette.vcs.git as git_helpers
from agnette.agm.project.layout import project_workspaces, require_current_project_dir
from agnette.core import dry_run
from agnette.core.path import display_path


def _merge_worktree(project_dir: Path, worktree_path: Path) -> None:
    del project_dir
    if git_helpers.branch_upstream(worktree_path) is None:
        dry_run.print_status(f"Skipping {display_path(worktree_path)}: no upstream branch")
        return
    dry_run.print_status(f"Merging {display_path(worktree_path)}")
    git_helpers.merge(worktree_path)


def run(args: object) -> None:
    del args
    project_dir = require_current_project_dir()
    repos = fetch_command.project_git_repos(project_dir)
    fetch_command.fetch_project_repos(project_dir, repos)
    for workspace in project_workspaces(project_dir):
        _merge_worktree(project_dir, workspace.path)
    for dep_repo in repos[1:]:  # repos[0] is the main repo
        for worktree in git_helpers.worktree_list(dep_repo):
            _merge_worktree(project_dir, worktree.path)
