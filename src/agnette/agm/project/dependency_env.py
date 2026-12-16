"""Dependency environment variable management."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import cast

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import InlineTable, Table

import agnette.vcs.git as git_helpers
from agnette.agm.project.dependency_checkout import find_main_dep_repo
from agnette.agm.project.layout import (
    current_workspace,
    default_worktrees_dir,
    project_config_dir,
    project_deps_dir,
    project_repo_dir,
)
from agnette.core.fs import exists, is_dir, is_file, iterdir, mkdir, read_text, rglob, write_text
from agnette.core.toml import (
    load_toml_doc,
    load_toml_file,
    parse_toml_doc,
    set_toml_table_value,
    toml_dict,
    toml_file_error,
)


def current_config_branch(
    project_dir: Path,
    *,
    cwd: Path | None = None,
) -> str | None:
    """Return the current workspace config name, or ``None`` for the main workspace."""

    result = current_workspace(project_dir, cwd=cwd)
    return result.branch if result is not None else None


def dep_env_var_name(dep_name: str) -> str:
    """Return the dependency directory environment variable name for *dep_name*."""

    name = re.sub(r"[^A-Za-z0-9]+", "_", dep_name).strip("_").upper()
    if not name:
        name = "DEP"
    if name[0].isdigit():
        name = f"_{name}"
    return f"{name}_DIR"


def config_toml_file(project_dir: Path, branch: str | None) -> Path:
    """Return the config TOML file for the main repo or *branch*."""

    config_dir = project_config_dir(project_dir)
    if branch is None:
        return config_dir / "config.toml"
    return config_dir / branch / "config.toml"


def read_deps_table(config_file: Path) -> dict[str, str]:
    """Read the [deps] table from a config TOML file.

    Returns a dict mapping dep name to dep branch (checkout name).
    Returns an empty dict if the file does not exist or has no [deps] table.
    Raises ``OSError`` or :exc:`~agnette.core.toml.TomlFileError` if the file is
    unreadable or malformed, consistent with ``load_dependency_toml_env``.
    """
    if not config_file.is_file():
        return {}
    deps_table = toml_dict(load_toml_file(config_file).get("deps"))
    result: dict[str, str] = {}
    for dep_name, dep_branch in deps_table.items():
        if isinstance(dep_branch, str) and dep_branch:
            result[dep_name] = dep_branch
    return result


@dataclass(frozen=True)
class WorkspaceDependency:
    """A workspace's selected checkout of a dependency."""

    checkout: str
    # Declared by the main config only, not by the branch workspace's own.
    inherited: bool


def workspace_dependencies(project_dir: Path, branch: str | None) -> dict[str, WorkspaceDependency]:
    """Return the dependencies of the main or *branch* workspace, by name.

    Only ``[deps]`` tables declare dependencies. A branch workspace has its own
    entries and the main config's, its own overriding them.
    """

    dependencies: dict[str, WorkspaceDependency] = {}
    if branch is not None:
        for dep_name, checkout in read_deps_table(config_toml_file(project_dir, None)).items():
            dependencies[dep_name] = WorkspaceDependency(checkout, inherited=True)
    for dep_name, checkout in read_deps_table(config_toml_file(project_dir, branch)).items():
        dependencies[dep_name] = WorkspaceDependency(checkout, inherited=False)
    return dependencies


def load_dependency_env(
    *,
    project_dir: Path,
    branch: str | None,
    env: dict[str, str],
) -> dict[str, str]:
    """Return *env* with a ``_DIR`` path variable per dependency of the workspace."""

    resolved_env = dict(env)
    deps_dir = project_deps_dir(project_dir)
    for dep_name, dependency in workspace_dependencies(project_dir, branch).items():
        dep_path = deps_dir / dep_name / dependency.checkout
        resolved_env[dep_env_var_name(dep_name)] = str(dep_path)
    return resolved_env


def _set_toml_deps_value(content: str, dep_name: str, dep_branch: str) -> str:
    """Set *dep_name* = *dep_branch* in ``[deps]``, preserving formatting and comments."""

    doc = parse_toml_doc(content) if content.strip() else tomlkit.document()
    set_toml_table_value(doc, "deps", dep_name, dep_branch)
    return tomlkit.dumps(doc)


def _set_toml_project_name(content: str, name: str) -> str:
    """Set ``name`` in ``[project]``, preserving formatting and comments."""

    doc = parse_toml_doc(content) if content.strip() else tomlkit.document()
    set_toml_table_value(doc, "project", "name", name)
    return tomlkit.dumps(doc)


def _rewrite_config_toml(config_file: Path, update: Callable[[str], str]) -> None:
    """Replace *config_file*'s content with *update* of it, creating the file if missing.

    Raises :exc:`~agnette.core.toml.TomlFileError` when the existing content does not parse.
    """

    content = read_text(config_file, encoding="utf-8") if exists(config_file) else ""
    try:
        updated = update(content)
    except TOMLKitError as error:
        raise toml_file_error(config_file, error) from error
    mkdir(config_file.parent)
    write_text(config_file, updated, encoding="utf-8")


def update_dependency_toml_config(
    *,
    project_dir: Path,
    dep_name: str,
    dep_branch: str,
    config_branch: str | None,
) -> None:
    """Update one dependency branch in the relevant config TOML file."""

    _rewrite_config_toml(
        config_toml_file(project_dir, config_branch),
        partial(_set_toml_deps_value, dep_name=dep_name, dep_branch=dep_branch),
    )


def update_dependency_config(
    *,
    project_dir: Path,
    dep_name: str,
    dep_branch: str,
    config_branch: str | None,
) -> None:
    """Update one dependency branch in the relevant config TOML file."""

    update_dependency_toml_config(
        project_dir=project_dir,
        dep_name=dep_name,
        dep_branch=dep_branch,
        config_branch=config_branch,
    )


def dependency_repo_paths(dep_dir: Path) -> list[Path]:
    candidates = [dep_dir, *rglob(dep_dir, "*")]
    return [
        path
        for path in candidates
        if is_dir(path) and exists(path / ".git") and git_helpers.is_git_repo(path)
    ]


def dependency_repo_sort_key(dep_dir: Path, repo_path: Path) -> tuple[int, str]:
    return len(repo_path.relative_to(dep_dir).parts), str(repo_path)


def _dependency_checkout_name(dep_dir: Path, repo_path: Path) -> str:
    return repo_path.relative_to(dep_dir).as_posix()


def _main_dependency_checkout_name(dep_dir: Path) -> str | None:
    repo_path = find_main_dep_repo(dep_dir)
    if repo_path is None:
        return None
    return _dependency_checkout_name(dep_dir, repo_path)


def _is_dependency_checkout(dep_dir: Path, checkout_name: str) -> bool:
    """Whether *checkout_name* names an existing git checkout in *dep_dir*."""

    path = dep_dir / checkout_name
    root, resolved = dep_dir.resolve(strict=False), path.resolve(strict=False)
    return (
        (resolved == root or root in resolved.parents)
        and exists(path / ".git")
        and git_helpers.is_git_repo(path)
    )


def _dependency_config_checkout_name(dep_dir: Path, config_branch: str | None) -> str | None:
    """Return the default checkout of a config: the one named after its branch, else the main."""

    if config_branch is not None and _is_dependency_checkout(dep_dir, config_branch):
        return config_branch
    return _main_dependency_checkout_name(dep_dir)


def _select_default_checkouts(
    project_dir: Path, config_branch: str | None, dep_names: Iterable[str]
) -> None:
    """Set each of *dep_names* that has a checkout to the config's default one."""

    deps_dir = project_deps_dir(project_dir)
    for dep_name in sorted(dep_names):
        dep_dir = deps_dir / dep_name
        if not is_dir(dep_dir):
            continue
        checkout_name = _dependency_config_checkout_name(dep_dir, config_branch)
        if checkout_name is None:
            continue
        update_dependency_toml_config(
            project_dir=project_dir,
            dep_name=dep_name,
            dep_branch=checkout_name,
            config_branch=config_branch,
        )


def update_dependency_configs(
    project_dir: Path, config_branch: str | None, *, adopt: bool = False
) -> None:
    """Select a checkout for every dependency of the main or *config_branch* workspace.

    An entry naming an existing checkout of its dependency is kept, so a
    ``dep switch`` selection survives; a missing (inherited) or dangling entry
    gets the config's default checkout. With *adopt*, used by project
    initialization, the dependencies under the deps directory are declared too
    while no config declares any.
    """

    deps_dir = project_deps_dir(project_dir)
    dep_names = {
        dep_name
        for dep_name, dependency in workspace_dependencies(project_dir, config_branch).items()
        if dependency.inherited
        or not _is_dependency_checkout(deps_dir / dep_name, dependency.checkout)
    }
    if adopt and is_dir(deps_dir) and not _declaring_configs(project_dir):
        dep_names.update(path.name for path in iterdir(deps_dir))
    _select_default_checkouts(project_dir, config_branch, dep_names)


def _declaring_configs(project_dir: Path) -> dict[Path, dict[str, str]]:
    """Return the non-empty ``[deps]`` table of every config, by config file."""

    tables: dict[Path, dict[str, str]] = {}
    for config_file in sorted(rglob(project_config_dir(project_dir), "config.toml")):
        table = read_deps_table(config_file)
        if table:
            tables[config_file] = table
    return tables


def _edit_dependency_entries(
    project_dir: Path, dep_name: str, matches: Callable[[str], bool], replacement: str | None
) -> list[Path]:
    """Set each *dep_name* entry whose checkout *matches* to *replacement*, or delete it.

    Returns the changed config files.
    """

    changed: list[Path] = []
    for config_file, table in _declaring_configs(project_dir).items():
        checkout = table.get(dep_name)
        if checkout is None or not matches(checkout):
            continue
        doc = load_toml_doc(config_file)
        # A non-empty table was read from it, so ``deps`` is a (possibly inline) table.
        deps_table = cast(Table | InlineTable, doc["deps"])
        if replacement is None:
            del deps_table[dep_name]
        else:
            deps_table[dep_name] = replacement
        write_text(config_file, tomlkit.dumps(doc), encoding="utf-8")
        changed.append(config_file)
    return changed


def remove_dependency_entries(project_dir: Path, dep_name: str) -> list[Path]:
    """Delete *dep_name* from every ``[deps]`` table; return the changed config files."""

    return _edit_dependency_entries(project_dir, dep_name, lambda _checkout: True, None)


def reselect_dependency_checkout(
    project_dir: Path, dep_name: str, checkout_path: Path, replacement: str
) -> list[Path]:
    """Point every *dep_name* entry selecting *checkout_path* at *replacement*.

    Returns the changed config files.
    """

    dep_dir = project_deps_dir(project_dir) / dep_name
    target = checkout_path.resolve(strict=False)
    return _edit_dependency_entries(
        project_dir,
        dep_name,
        lambda checkout: (dep_dir / checkout).resolve(strict=False) == target,
        replacement,
    )


def _ensure_config_toml_file(project_dir: Path, branch: str | None) -> None:
    config_file = config_toml_file(project_dir, branch)
    if exists(config_file):
        return
    mkdir(config_file.parent)
    write_text(config_file, "", encoding="utf-8")


def _checked_out_project_worktree_branches(
    project_dir: Path,
    *,
    env: dict[str, str] | None = None,
) -> list[str]:
    repo_dir = project_repo_dir(project_dir)
    worktrees_dir = default_worktrees_dir(project_dir).resolve(strict=False)
    branches: set[str] = set()
    for worktree in git_helpers.worktree_list(repo_dir, env=env):
        if worktree.branch is None:
            continue
        worktree_path = worktree.path.resolve(strict=False)
        if worktree_path == worktrees_dir or worktrees_dir not in worktree_path.parents:
            continue
        branches.add(worktree.branch)
    return sorted(branches)


def update_all_project_dependency_configs(
    project_dir: Path,
    *,
    env: dict[str, str] | None = None,
) -> None:
    """Create/update main and workspace config TOML files for the project."""

    repo_dir = project_repo_dir(project_dir)
    main_branch = git_helpers.current_branch(repo_dir, env=env)
    _ensure_config_toml_file(project_dir, None)
    update_dependency_configs(project_dir, None)
    for branch in _checked_out_project_worktree_branches(project_dir, env=env):
        if branch == main_branch:
            continue
        _ensure_config_toml_file(project_dir, branch)
        update_dependency_configs(project_dir, branch)


def _seed_from_parent_config(
    *,
    project_dir: Path,
    parent_branch: str,
    branch: str,
) -> None:
    """Seed the new workspace config directory from the parent workspace config."""

    config_dir = project_config_dir(project_dir)
    parent_config = config_dir / parent_branch
    new_config = config_dir / branch

    if not is_dir(parent_config):
        return
    if is_dir(new_config) and any(iterdir(new_config)):
        return

    mkdir(new_config)
    for item in iterdir(parent_config):
        if is_file(item):
            write_text(new_config / item.name, read_text(item), encoding="utf-8")


def ensure_dependency_configs_for_branch(
    *,
    project_dir: Path,
    branch: str,
    parent_branch: str | None = None,
) -> None:
    """Give the *branch* config the dependencies of its parent workspace that it lacks.

    The parent is the main workspace by default; a branch parent's config files
    are copied first. Each added entry selects the branch's default checkout.
    """

    if not is_dir(project_deps_dir(project_dir)):
        return

    if parent_branch is not None:
        _seed_from_parent_config(
            project_dir=project_dir, parent_branch=parent_branch, branch=branch
        )

    own_deps = read_deps_table(config_toml_file(project_dir, branch))
    inherited_deps = workspace_dependencies(project_dir, parent_branch).keys() - own_deps.keys()
    _select_default_checkouts(project_dir, branch, inherited_deps)


def ensure_project_name_in_config(
    *,
    project_dir: Path,
    name: str,
) -> None:
    """Write ``[project].name`` into the main config TOML if not already set."""

    _rewrite_config_toml(
        config_toml_file(project_dir, None), partial(_set_toml_project_name, name=name)
    )
