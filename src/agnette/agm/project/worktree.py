"""Bare Git worktree orchestration built on top of git helpers."""

from __future__ import annotations

import sys
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.agm.project.dependency_env import ensure_dependency_configs_for_branch
from agnette.agm.project.layout import (
    copy_config,
    default_worktrees_dir,
    discover_current_project_dir,
    exit_if_main_workspace_branch,
    expected_branch_worktree_path,
    project_repo_dir,
)
from agnette.core import dry_run
from agnette.core.path import display_path
from agnette.util.text import name_clause


def sync_remote_tracking_branches(repo_dir: Path, *, env: dict[str, str] | None = None) -> None:
    """Create local tracking branches not merged into origin's default branch."""

    default_branch_ref = git_helpers.default_remote_branch_ref(repo_dir, env=env)

    for remote_branch in git_helpers.remote_unmerged_branches(
        repo_dir, base_ref=default_branch_ref, env=env
    ):
        local_branch = remote_branch.removeprefix("origin/")
        if not git_helpers.local_branch_exists(repo_dir, local_branch, env=env):
            # A local branch may be named like the remote one, so name the latter in full.
            git_helpers.create_tracking_branch(
                repo_dir, local_branch, f"refs/remotes/{remote_branch}", env=env
            )


def has_expected_worktree(
    project_dir: Path, branch: str, *, env: dict[str, str] | None = None
) -> bool:
    """Return whether *branch* is checked out at the expected project path."""

    repo_dir = project_repo_dir(project_dir)
    expected_path = expected_branch_worktree_path(project_dir, branch)
    for worktree in git_helpers.worktree_list(repo_dir, env=env):
        if worktree.branch == branch and worktree.path.resolve(strict=False) == expected_path:
            return True
    return False


def branch_exists(repo_dir: Path, branch: str, *, env: dict[str, str] | None = None) -> bool:
    """Return whether *branch* exists locally or on exactly one remote.

    A branch name carried by several remotes identifies no single branch, so it
    is rejected here rather than resolved to one of them.
    """

    if git_helpers.local_branch_exists(repo_dir, branch, env=env):
        return True
    return git_helpers.unique_remote_branch_ref(repo_dir, branch, env=env) is not None


def _project_managing_branch(cwd: Path, branch: str, *, env: dict[str, str] | None) -> Path | None:
    """Return the project of *cwd*, warning without one; exit if *branch* is its main workspace."""

    project_dir = discover_current_project_dir(cwd, env=env)
    if project_dir is None:
        print(
            "warning: no AgM project found; running git worktree operation only",
            file=sys.stderr,
        )
        return None
    repo_branch = git_helpers.current_branch(project_repo_dir(project_dir), env=env)
    exit_if_main_workspace_branch(project_dir, branch, repo_branch=repo_branch)
    return project_dir


def ensure_worktree(
    *,
    new_branch: str | None,
    worktrees_dir: str | None,
    branch: str | None,
    existing_ok: bool = False,
    reuse_existing_branch: bool = False,
    start_point: str | None = None,
    fetch: bool = True,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Create a worktree if needed and return its path, fetching remote refs when requested."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    create_branch = new_branch is not None
    branch_name = new_branch if create_branch else branch
    if branch_name is None:
        raise SystemExit(1)

    repo_dir = git_helpers.checkout_root(current)
    project_dir = _project_managing_branch(current, branch_name, env=env)
    worktrees_path = (
        default_worktrees_dir(project_dir) if project_dir is not None else repo_dir / "worktrees"
    )
    if worktrees_dir is not None:
        worktrees_path = Path(worktrees_dir)
    if not worktrees_path.is_absolute():
        worktrees_path = current / worktrees_path
    dirname = worktrees_path / branch_name
    resolved_dirname = dirname.resolve(strict=False)

    if fetch:
        git_helpers.fetch(repo_dir, env=env)
    if create_branch and reuse_existing_branch:
        existing_branch = branch_exists(repo_dir, branch_name, env=env)
        if existing_branch:
            create_branch = False
            existing_ok = True
    existing_worktrees = git_helpers.worktree_list(repo_dir, env=env)
    for worktree in existing_worktrees:
        if (
            worktree.branch == branch_name
            and worktree.path.resolve(strict=False) == resolved_dirname
        ):
            if not existing_ok:
                print(
                    f"error: branch '{branch_name}' already has a worktree at "
                    f"{display_path(worktree.path)}",
                    file=sys.stderr,
                )
                raise SystemExit(1)
            return dirname

    track_remote = False
    if not create_branch and not git_helpers.local_branch_exists(repo_dir, branch_name, env=env):
        # The branch only exists on a remote: create it as a tracking branch of
        # that remote, whichever remote that is.
        remote_ref = git_helpers.unique_remote_branch_ref(repo_dir, branch_name, env=env)
        if remote_ref is not None:
            create_branch = True
            track_remote = True
            start_point = f"refs/remotes/{remote_ref}"

    git_helpers.worktree_add(
        repo_dir,
        dirname,
        branch_name,
        create=create_branch,
        track=track_remote,
        start_point=start_point,
        env=env,
    )
    if project_dir is not None:
        ensure_dependency_configs_for_branch(project_dir=project_dir, branch=branch_name)
        copy_config(project_dir=project_dir, target=dirname, branch=branch_name, cwd=current)
    return dirname


def remove_worktree(
    *,
    repo_dir: Path,
    force: bool,
    branch: str,
    env: dict[str, str] | None = None,
) -> None:
    """Remove *branch*'s worktree and delete the branch; *force* overrides changes and a lock.

    *repo_dir* is any worktree of the repository, even the one to remove.
    """

    _project_managing_branch(repo_dir, branch, env=env)

    worktree_path: Path | None = None
    worktrees = git_helpers.worktree_list(repo_dir, env=env)
    for worktree in worktrees:
        if worktree.branch == branch:
            worktree_path = worktree.path
            break
    if worktree_path is None:
        # The first worktree is the main one, which cannot be removed.
        removable = [wt.branch for wt in worktrees[1:] if wt.branch is not None]
        known = name_clause(branch, removable, "branches with worktrees") or "no branch has one"
        print(f"error: no worktree for branch '{branch}'; {known}", file=sys.stderr)
        raise SystemExit(1)

    remove_worktree_at(
        # The main worktree, since *repo_dir* may be the one removed.
        repo_dir=worktrees[0].path,
        worktree_path=worktree_path,
        branch=branch,
        force=force,
        override_lock=force,
        env=env,
    )


def remove_worktree_at(
    *,
    repo_dir: Path,
    worktree_path: Path,
    branch: str,
    force: bool,
    override_lock: bool = False,
    force_delete: bool = False,
    delete_branch: bool = True,
    env: dict[str, str] | None = None,
) -> None:
    """Remove the worktree at *worktree_path* and optionally delete *branch*."""

    git_helpers.worktree_remove(
        repo_dir, worktree_path, force=force, override_lock=override_lock, env=env
    )
    dry_run.print_result(f"Removed worktree for branch '{branch}': {display_path(worktree_path)}")
    if delete_branch:
        git_helpers.branch_delete(repo_dir, branch, force=force_delete, env=env)
