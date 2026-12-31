"""agm dep rm."""

from __future__ import annotations

import sys
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.agm.cli_support.args import DepRemoveArgs
from agnette.agm.project.config_git import commit_config_dir_changes
from agnette.agm.project.dependency_checkout import checkout_name, main_dep_repo, require_dep_dir
from agnette.agm.project.dependency_env import (
    remove_dependency_entries,
    reselect_dependency_checkout,
)
from agnette.agm.project.layout import project_deps_dir, require_current_project_dir
from agnette.core import dry_run
from agnette.core.fs import rmtree
from agnette.core.path import display_path, is_portable_relative_path
from agnette.util.text import name_clause


def _parse_target(target: str, *, remove_all: bool) -> tuple[str, str | None]:
    dep, sep, ref = target.partition("/")
    if remove_all and dep and sep:
        problem = f"--all expects DEP, not DEP/BRANCH: use '--all {dep}'"
    elif not remove_all and dep and not ref:
        problem = (
            f"expected DEP/BRANCH, got '{target}'; "
            f"to remove the whole dependency, use 'agm dep rm --all {dep}'"
        )
    elif not is_portable_relative_path(target):
        form = "DEP" if remove_all else "DEP/BRANCH"
        problem = (
            f"invalid dependency target '{target}': expected {form}, as 'agm dep list --all' shows"
        )
    else:
        return dep, ref or None
    print(f"error: {problem}", file=sys.stderr)
    raise SystemExit(1)


def _require_descendant(parent: Path, path: Path, *, description: str) -> Path:
    """Resolve *path* and require it to be a strict descendant of *parent*."""

    resolved_parent = parent.resolve(strict=False)
    resolved_path = path.resolve(strict=False)
    if resolved_path == resolved_parent or not resolved_path.is_relative_to(resolved_parent):
        print(
            f"error: {description} {display_path(resolved_path)} lies outside "
            f"{display_path(parent)}, so it is not removed",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return resolved_path


def _resolve_dependency_path(parent: Path, relative: str) -> Path:
    """Resolve a relative dependency path beneath *parent*."""

    return _require_descendant(
        parent,
        parent.resolve(strict=False) / relative,
        description="dependency target",
    )


def _linked_worktrees(
    *,
    repo_path: Path,
) -> list[git_helpers.WorktreeInfo]:
    resolved_repo_path = repo_path.resolve(strict=False)
    return [
        worktree
        for worktree in git_helpers.worktree_list(repo_path)
        if worktree.path.resolve(strict=False) != resolved_repo_path
    ]


def _worktree_at_path(
    worktrees: list[git_helpers.WorktreeInfo],
    path: Path,
) -> git_helpers.WorktreeInfo | None:
    resolved_path = path.resolve(strict=False)
    for worktree in worktrees:
        if worktree.path.resolve(strict=False) == resolved_path:
            return worktree
    return None


def _worktree_for_branch(
    worktrees: list[git_helpers.WorktreeInfo],
    branch: str,
) -> git_helpers.WorktreeInfo | None:
    for worktree in worktrees:
        if worktree.branch == branch:
            return worktree
    return None


def _require_removable(repo_path: Path, worktrees: list[git_helpers.WorktreeInfo]) -> None:
    """Exit unless each of *worktrees* and its branch can go, before any is removed."""

    for worktree in worktrees:
        reason = None
        if worktree.locked:
            unlock = f"git -C {display_path(worktree.path)} worktree unlock ."
            reason = f"it is locked; to unlock it, use '{unlock}'"
        elif not git_helpers.worktree_is_clean(worktree.path):
            reason = "it has uncommitted or untracked files"
        elif git_helpers.worktree_has_submodules(worktree.path):
            reason = "it has initialized submodules (use 'git worktree remove --force')"
        elif worktree.branch is not None and not git_helpers.branch_can_delete(
            repo_path, worktree.branch
        ):
            reason = f"its branch '{worktree.branch}' is not fully merged"
        if reason is not None:
            path = display_path(worktree.path)
            print(f"error: cannot remove dependency worktree {path}: {reason}", file=sys.stderr)
            raise SystemExit(1)


def _remove_dep_worktree_by_path(
    *,
    repo_path: Path,
    worktree: git_helpers.WorktreeInfo,
) -> None:
    git_helpers.worktree_remove(repo_path, worktree.path)
    dry_run.print_result(f"Removed dependency worktree: {display_path(worktree.path)}")
    if worktree.branch is not None:
        git_helpers.branch_delete(repo_path, worktree.branch)


def _commit_config_changes(
    project_dir: Path, changed: list[Path], *, done: str, planned: str, message: str
) -> None:
    """Report each changed config file, *done* and *planned* naming it, and commit them."""

    for config_file in changed:
        path = display_path(config_file)
        dry_run.print_result(f"{done} in {path}", f"{planned} in {path}")
    commit_config_dir_changes(project_dir, message, add_paths=changed)


def _remove_dependency(project_dir: Path, dep: str, dep_dir: Path) -> None:
    """Remove *dep_dir* and every config entry declaring *dep*."""

    rmtree(dep_dir)
    _commit_config_changes(
        project_dir,
        remove_dependency_entries(project_dir, dep),
        done=f"Removed {dep} from [deps]",
        planned=f"would remove {dep} from [deps]",
        message=f"chore: remove dependency {dep}",
    )


def run(args: DepRemoveArgs) -> None:
    dep, ref = _parse_target(args.target, remove_all=args.all)
    project_dir = require_current_project_dir()
    deps_dir = project_deps_dir(project_dir)
    dep_dir = _resolve_dependency_path(deps_dir, dep)
    require_dep_dir(deps_dir, dep, dep_dir)

    repo_path = main_dep_repo(dep_dir)
    linked_worktrees = _linked_worktrees(repo_path=repo_path)
    if ref is None:
        for worktree in linked_worktrees:
            _require_descendant(
                dep_dir,
                worktree.path,
                description="dependency worktree",
            )
            if worktree.branch is None:
                path = display_path(worktree.path)
                print(
                    f"error: cannot remove dependency '{dep}': the HEAD of its checkout {path} is "
                    "detached, so commits on no branch would be lost; to give them up, first use "
                    f"'agm dep rm {dep}/{checkout_name(dep_dir, worktree.path)}'",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        _require_removable(repo_path, linked_worktrees)
        for worktree in linked_worktrees:
            _remove_dep_worktree_by_path(repo_path=repo_path, worktree=worktree)
        _remove_dependency(project_dir, dep, dep_dir)
        return

    target_path = _resolve_dependency_path(dep_dir, ref)
    if ref == "repo" or target_path.resolve(strict=False) == repo_path.resolve(strict=False):
        if linked_worktrees:
            print(
                f"error: cannot remove {dep}/{ref}, the main checkout of '{dep}', while others "
                f"exist: {', '.join(display_path(wt.path) for wt in linked_worktrees)}; "
                f"to remove the whole dependency, use 'agm dep rm --all {dep}'",
                file=sys.stderr,
            )
            raise SystemExit(1)
        _remove_dependency(project_dir, dep, dep_dir)
        return

    selected_worktree = _worktree_at_path(linked_worktrees, target_path)
    if selected_worktree is None:
        selected_worktree = _worktree_for_branch(linked_worktrees, ref)
    if selected_worktree is None:
        checkouts = [
            name
            for path in (repo_path, *(worktree.path for worktree in linked_worktrees))
            if (name := checkout_name(dep_dir, path)) is not None
        ]
        print(
            f"error: dependency '{dep}' has no checkout '{ref}'; "
            f"{name_clause(ref, checkouts, 'checkouts')}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    _require_descendant(
        dep_dir,
        selected_worktree.path,
        description="dependency worktree",
    )
    _require_removable(repo_path, [selected_worktree])
    _remove_dep_worktree_by_path(repo_path=repo_path, worktree=selected_worktree)
    main_checkout = repo_path.relative_to(dep_dir).as_posix()
    _commit_config_changes(
        project_dir,
        reselect_dependency_checkout(project_dir, dep, selected_worktree.path, main_checkout),
        done=f"Selected {dep}/{main_checkout}",
        planned=f"would select {dep}/{main_checkout}",
        message=f"chore: remove dependency checkout {dep}/{ref}",
    )
