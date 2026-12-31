"""agm dep switch."""

from __future__ import annotations

import sys
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.agm.cli_support.args import DepSwitchArgs
from agnette.agm.project.config_git import commit_config_dir_changes
from agnette.agm.project.dependency_checkout import checkout_name, main_dep_repo, require_dep_dir
from agnette.agm.project.dependency_env import (
    config_toml_file,
    current_config_branch,
    update_dependency_config,
)
from agnette.agm.project.layout import project_deps_dir, require_current_project_dir
from agnette.core.fs import exists
from agnette.core.path import display_path


def _existing_checkout_name(
    *,
    dep_dir: Path,
    repo_path: Path,
    target: str,
) -> str | None:
    target_path = (dep_dir / target).resolve(strict=False)
    branch_match: str | None = None
    for worktree in git_helpers.worktree_list(repo_path):
        name = checkout_name(dep_dir, worktree.path)
        if name is None:
            continue
        if worktree.path.resolve(strict=False) == target_path:
            return name
        if worktree.branch == target:
            branch_match = name
    return branch_match


def _check_out(args: DepSwitchArgs, repo_path: Path, target_dir: Path) -> None:
    """Check out ``args.branch`` at *target_dir*, hinting what helps if there is no such branch."""

    try:
        git_helpers.worktree_add(repo_path, target_dir, args.branch)
    except SystemExit:
        if not git_helpers.names_commit(repo_path, args.branch) and not (
            git_helpers.remotes_with_branch(repo_path, args.branch)
        ):
            fetch = "--fetch refreshes its remote branches, and " if args.no_fetch else ""
            print(
                f"hint: dependency '{args.dep}' has no branch '{args.branch}'; "
                f"{fetch}-b creates it",
                file=sys.stderr,
            )
        raise


def run(args: DepSwitchArgs) -> None:
    project_dir = require_current_project_dir()
    deps_dir = project_deps_dir(project_dir)
    dep_dir = deps_dir / args.dep
    require_dep_dir(deps_dir, args.dep, dep_dir)

    repo_path = main_dep_repo(dep_dir)
    existing = _existing_checkout_name(
        dep_dir=dep_dir,
        repo_path=repo_path,
        target=args.branch,
    )
    if existing is not None:
        config_branch = current_config_branch(project_dir)
        update_dependency_config(
            project_dir=project_dir,
            dep_name=args.dep,
            dep_branch=existing,
            config_branch=config_branch,
        )
        commit_config_dir_changes(
            project_dir,
            f"chore: switch dependency {args.dep}",
            add_paths=[config_toml_file(project_dir, config_branch)],
        )
        return

    target_dir = dep_dir / args.branch
    if exists(target_dir):
        print(
            f"error: cannot check out '{args.branch}': {display_path(target_dir)} already exists "
            f"but is not a checkout of dependency '{args.dep}'",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # git creates the target's leading directories, and none when the add fails.
    if not args.no_fetch:
        git_helpers.fetch(repo_path)
    if args.create_branch:
        default_branch = git_helpers.default_branch_from_repo(repo_path)
        git_helpers.worktree_add(
            repo_path,
            target_dir,
            args.branch,
            create=True,
            start_point=default_branch,
        )
    else:
        _check_out(args, repo_path, target_dir)
    config_branch = current_config_branch(project_dir)
    update_dependency_config(
        project_dir=project_dir,
        dep_name=args.dep,
        dep_branch=args.branch,
        config_branch=config_branch,
    )
    commit_config_dir_changes(
        project_dir,
        f"chore: switch dependency {args.dep}",
        add_paths=[config_toml_file(project_dir, config_branch)],
    )
