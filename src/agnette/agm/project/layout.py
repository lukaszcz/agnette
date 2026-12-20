"""Project detection and configuration helpers."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.config.home import agm_home_dir
from agnette.core.dotenv import write_dotenv_values
from agnette.core.env import load_config_dotenv_files, resolve_env, resolve_home
from agnette.core.path import display_path
from agnette.core.process import require_success
from agnette.core.toml import TomlDict, load_toml_file, toml_dict
from agnette.packages.layout import store_root_path


@dataclass(frozen=True)
class CurrentWorkspace:
    """Describes the currently active AgM workspace."""

    workspace_dir: Path
    branch: str | None


@dataclass(frozen=True)
class Workspace:
    """An AgM workspace: the main repository or a worktree under the worktrees directory."""

    name: str
    """``repo`` for the main workspace, else the path relative to the worktrees directory."""
    path: Path
    branch: str | None
    """Checked-out branch; ``None`` when HEAD is detached."""
    main: bool


MAIN_WORKSPACE_NAME = "repo"

# Project-level config directory entries a branch can spell: git rejects a name
# component starting with ".", so dot entries need no listing.
_PROJECT_CONFIG_FILES = frozenset({"config.toml", "env.sh", "setup.sh"})
_PROJECT_CONFIG_DIRS = frozenset({"sandbox"})

_DOTENV_CONFIG_FILES = frozenset({".env", ".env.local"})
_DOT_CONFIG_COPY_EXCLUDES = frozenset({".git"})


def _path_name(path: Path) -> str:
    return path.name


def _copy_existing_config_files(
    source_dir: Path,
    target_dir: Path,
    *,
    include_dotenv: bool = True,
) -> None:
    existing_paths = [
        str(path)
        for path in sorted(source_dir.iterdir(), key=_path_name)
        if path.name.startswith(".")
        and path.name not in _DOT_CONFIG_COPY_EXCLUDES
        and (include_dotenv or path.name not in _DOTENV_CONFIG_FILES)
    ]
    if not existing_paths:
        return
    require_success(["cp", "-r", *existing_paths, str(target_dir)])


def _merge_config_dotenv_files(config_dirs: list[Path], target_dir: Path) -> None:
    merged_env = load_config_dotenv_files(config_dirs, env={})
    if not merged_env:
        return
    target_env = target_dir / ".env.local"
    write_dotenv_values(target_env, merged_env)


def _resolved_cwd(cwd: Path | None = None) -> Path:
    return Path.cwd() if cwd is None else cwd.resolve()


def _project_dir_from_workspace(
    workspace_dir: Path, *, env: Mapping[str, str] | None = None
) -> Path | None:
    candidate_agm_dir = workspace_dir / ".agm"
    # The AgM home (default `~/.agm`) is not an embedded project.
    if candidate_agm_dir.is_dir() and candidate_agm_dir != agm_home_dir(
        home=resolve_home(env), env=env
    ):
        return candidate_agm_dir
    if (workspace_dir / "repo").is_dir():
        return workspace_dir
    if workspace_dir.name == "repo" and (workspace_dir.parent / "worktrees").is_dir():
        return workspace_dir.parent
    if workspace_dir.parent.name == "worktrees" and workspace_dir.parent.parent.name == ".agm":
        return workspace_dir.parent.parent
    if workspace_dir.parent.name == "worktrees" and (workspace_dir.parent.parent / "repo").is_dir():
        return workspace_dir.parent.parent
    return None


def _project_dir_from_env(env: Mapping[str, str] | None = None) -> Path | None:
    resolved_env = resolve_env(env)
    raw_project_dir = resolved_env.get("PROJ_DIR")
    if not raw_project_dir:
        return None
    return Path(raw_project_dir)


def _valid_project_dir_from_cwd(cwd: Path, *, env: Mapping[str, str] | None = None) -> Path | None:
    for candidate in (cwd, *cwd.parents):
        project_dir = _project_dir_from_workspace(candidate, env=env)
        if project_dir is not None and is_project_dir(project_dir):
            return project_dir
    return None


def current_workspace_or_project_root(
    cwd: Path | None = None, *, env: Mapping[str, str] | None = None
) -> Path:
    """Return the current AgM project, Git checkout root, or current directory."""

    current = _resolved_cwd(cwd)
    cwd_project_dir = _valid_project_dir_from_cwd(current, env=env)
    if cwd_project_dir is not None:
        return cwd_project_dir

    env_project_dir = _project_dir_from_env(env)
    if env_project_dir is not None:
        return env_project_dir

    for candidate in (current, *current.parents):
        project_dir = _project_dir_from_workspace(candidate, env=env)
        if project_dir is not None:
            return project_dir
    return git_helpers.find_checkout_root(current) or current


def discover_current_project_dir(
    cwd: Path | None = None, *, env: Mapping[str, str] | None = None
) -> Path | None:
    """Return the current valid AgM project directory, if one can be discovered."""

    current = _resolved_cwd(cwd)
    cwd_project_dir = _valid_project_dir_from_cwd(current, env=env)
    if cwd_project_dir is not None:
        return cwd_project_dir

    env_project_dir = _project_dir_from_env(env)
    if env_project_dir is not None:
        return env_project_dir

    candidate = current_workspace_or_project_root(current, env=env)
    return candidate if is_project_dir(candidate) else None


def is_split_project(project_dir: Path) -> bool:
    return (project_dir / "repo").is_dir()


def is_embedded_project(project_dir: Path) -> bool:
    return project_dir.name == ".agm" and git_helpers.is_git_repo(project_dir.parent)


def is_project_dir(project_dir: Path) -> bool:
    return is_embedded_project(project_dir) or git_helpers.is_git_repo(project_dir / "repo")


def require_project_dir(project_dir: Path, *, named_by: str | None = None) -> Path:
    """Return *project_dir* or exit when it is not a valid AgM project.

    *named_by* says where the directory came from when the user did not type it.
    """

    resolved = project_dir.resolve()
    if is_project_dir(resolved):
        return resolved
    git_helpers.require_git()
    subject = str(resolved) if named_by is None else f"{named_by} ({resolved})"
    print(
        (
            f"error: {subject} is not a valid AgM project directory "
            "(expected embedded layout with a git repo and .agm/, or split layout with repo/)"
        ),
        file=sys.stderr,
    )
    raise SystemExit(1)


def require_current_project_dir(cwd: Path | None = None) -> Path:
    """Resolve and validate the current AgM project directory.

    Unlike discovery, this rejects a ``$PROJ_DIR`` that is not a project.
    """

    current = _resolved_cwd(cwd)
    project_dir = _valid_project_dir_from_cwd(current)
    if project_dir is not None:
        return project_dir.resolve()
    env_project_dir = _project_dir_from_env()
    if env_project_dir is not None:
        return require_project_dir(env_project_dir, named_by="$PROJ_DIR")
    return require_project_dir(current_workspace_or_project_root(current))


def _enclosing_workspace_dir(project_dir: Path, checkout: Path) -> Path | None:
    """Return the directory of *project_dir*'s workspace that *checkout* is or lies in, if any.

    A dependency checkout is in no workspace; a checkout nested in a workspace belongs to it.
    """

    ancestry = (checkout, *checkout.parents)
    worktrees_dir = default_worktrees_dir(project_dir).resolve(strict=False)
    if worktrees_dir in checkout.parents:
        below = reversed(ancestry[: ancestry.index(worktrees_dir)])
        return next((path for path in below if (path / ".git").exists()), None)
    repo_dir = project_repo_dir(project_dir).resolve(strict=False)
    # The embedded layout's project directory lies in the repository, the split one's around it.
    boundaries = (repo_dir, project_dir.resolve(strict=False))
    nearest = next((path for path in ancestry if path in boundaries), None)
    return repo_dir if nearest == repo_dir else None


def current_workspace(
    project_dir: Path,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> CurrentWorkspace | None:
    """Return the current AgM workspace within *project_dir*.

    Prefers the ``REPO_DIR`` environment variable when it points into a main or
    branch workspace of *project_dir*. Falls back to detecting the workspace from
    *cwd*. Returns ``None`` when neither lies in a workspace of *project_dir*.
    """
    resolved_env = resolve_env(env)
    resolved_project_dir = project_dir.resolve(strict=False)
    repo_dir = project_repo_dir(project_dir).resolve(strict=False)

    # --- Try REPO_DIR env var first ---
    workspace_dir: Path | None = None
    repo_dir_var = resolved_env.get("REPO_DIR", "").strip()
    if repo_dir_var:
        checkout = git_helpers.find_checkout_root(Path(repo_dir_var).resolve(strict=False))
        if checkout is not None:
            workspace_dir = _enclosing_workspace_dir(project_dir, checkout.resolve(strict=False))

    # --- Fall back to cwd-based detection ---
    if workspace_dir is None:
        current = Path.cwd() if cwd is None else cwd.resolve()
        current_project = discover_current_project_dir(current, env=resolved_env)
        if current_project is None or current_project.resolve(strict=False) != resolved_project_dir:
            return None

        checkout = git_helpers.find_checkout_root(current)
        if checkout is not None:
            workspace_dir = _enclosing_workspace_dir(project_dir, checkout.resolve(strict=False))
        elif current.resolve(strict=False) == resolved_project_dir and git_helpers.is_git_repo(
            repo_dir
        ):
            workspace_dir = repo_dir
        if workspace_dir is None:
            return None

    # --- Determine workspace branch ---
    # Embedded worktrees live below the main checkout but are distinct checkouts.
    if workspace_dir == repo_dir:
        return CurrentWorkspace(workspace_dir=workspace_dir, branch=None)

    branch = git_helpers.current_branch(workspace_dir, env=env)
    return CurrentWorkspace(workspace_dir=workspace_dir, branch=branch)


def project_root(project_dir: Path) -> Path:
    """Return the top-level directory of the AgM project.

    For embedded layout this is the git repository directory (``.agm``'s
    parent); for split layout it is the project root directory (same
    as *project_dir*).
    """
    if is_embedded_project(project_dir):
        return project_dir.parent
    return project_dir


def _load_project_config_toml(project_dir: Path) -> TomlDict:
    config_file = project_config_dir(project_dir) / "config.toml"
    if not config_file.is_file():
        return {}
    return load_toml_file(config_file)


def project_name(project_dir: Path) -> str:
    """Return the human-readable project name.

    Reads ``[project].name`` from ``config.toml`` when present; otherwise
    falls back to the directory name of the project root.
    """
    config = _load_project_config_toml(project_dir)
    project_table = toml_dict(config.get("project"))
    name_value = project_table.get("name")
    if isinstance(name_value, str) and name_value:
        return name_value
    return project_root(project_dir).name


def _tmux_session_name(name: str) -> str:
    """Return *name* normalized the same way tmux stores session names."""

    return name.replace(".", "_").replace(":", "_")


def project_repo_dir(project_dir: Path) -> Path:
    """Return the main repository directory for *project_dir*."""

    if is_split_project(project_dir):
        return project_dir / "repo"
    if is_embedded_project(project_dir):
        return project_dir.parent
    return project_dir


def default_worktrees_dir(project_dir: Path) -> Path:
    return project_dir / "worktrees"


def _workspace_name(workspace: Workspace) -> str:
    return workspace.name


def project_workspaces(project_dir: Path, *, env: dict[str, str] | None = None) -> list[Workspace]:
    """Return the main workspace, then branch workspaces sorted by name.

    Git worktrees outside the project's worktrees directory, or nested inside a branch
    workspace's checkout, are not workspaces.
    """

    repo_dir = project_repo_dir(project_dir).resolve(strict=False)
    worktrees_dir = default_worktrees_dir(project_dir).resolve(strict=False)
    main: list[Workspace] = []
    candidates: dict[Path, git_helpers.WorktreeInfo] = {}
    for worktree in git_helpers.worktree_list(repo_dir, env=env):
        path = worktree.path.resolve(strict=False)
        if path == repo_dir:
            main.append(Workspace(MAIN_WORKSPACE_NAME, worktree.path, worktree.branch, main=True))
        elif worktrees_dir in path.parents:
            candidates[path] = worktree
    branches = [
        Workspace(path.relative_to(worktrees_dir).as_posix(), wt.path, wt.branch, main=False)
        for path, wt in candidates.items()
        if not any(parent in candidates for parent in path.parents)
    ]
    return main + sorted(branches, key=_workspace_name)


def project_config_dir(project_dir: Path) -> Path:
    return project_dir / "config"


def project_deps_dir(project_dir: Path) -> Path:
    return project_dir / "deps"


def project_packages_dir(project_dir: Path) -> Path:
    """The project-local package store; created by the first ``--project`` install.

    Laid out like the global store beneath an AgM home, so a home that is a
    project has one store.
    """
    return store_root_path(project_dir)


def packages_project_dir(packages_dir: Path) -> Path:
    """The project owning *packages_dir*; inverse of :func:`project_packages_dir`."""
    return packages_dir.parent


def project_notes_dir(project_dir: Path) -> Path:
    return project_dir / "notes"


def is_main_workspace_branch(branch: str, *, repo_branch: str) -> bool:
    """Return whether *branch* resolves to the main workspace."""

    return branch in {MAIN_WORKSPACE_NAME, repo_branch}


def is_project_config_entry(branch: str) -> bool:
    """Return whether the workspace config directory of *branch* is, or lies in, a project entry.

    A workspace's config directory is ``config/<branch>``, which must not be a project-level
    directory nor pass through a project-level file.
    """

    return branch in _PROJECT_CONFIG_DIRS or branch.split("/", 1)[0] in _PROJECT_CONFIG_FILES


def exit_if_project_config_entry(project_dir: Path, branch: str) -> None:
    """Exit when *branch* cannot have a workspace config directory of its own."""

    if not is_project_config_entry(branch):
        return
    entry = project_config_dir(project_dir) / branch.split("/", 1)[0]
    print(
        (
            f"error: branch '{branch}' cannot have a workspace: "
            f"its config directory would collide with {display_path(entry)}"
        ),
        file=sys.stderr,
    )
    raise SystemExit(1)


def branch_worktree_path(project_dir: Path, branch: str, *, repo_branch: str) -> Path:
    """Return the workspace path corresponding to *branch*."""

    if is_main_workspace_branch(branch, repo_branch=repo_branch):
        return project_repo_dir(project_dir)
    return default_worktrees_dir(project_dir) / branch


def expected_branch_worktree_path(project_dir: Path, branch: str) -> Path:
    """Return the resolved expected worktree path for *branch*."""

    repo_branch = git_helpers.current_branch(project_repo_dir(project_dir))
    return branch_worktree_path(
        project_dir,
        branch,
        repo_branch=repo_branch,
    ).resolve(strict=False)


def parent_config_branch(project_dir: Path, parent: str | None) -> str | None:
    """Return the parent branch name for config seeding, or None for the main workspace."""

    repo_dir = project_repo_dir(project_dir)
    repo_branch = git_helpers.current_branch(repo_dir)
    resolved_parent = parent or repo_branch
    if is_main_workspace_branch(resolved_parent, repo_branch=repo_branch):
        return None
    return resolved_parent


def branch_session_name(project_dir: Path, branch: str) -> str:
    """Return the tmux session name corresponding to *branch*."""

    name = _tmux_session_name(project_name(project_dir))

    if branch == MAIN_WORKSPACE_NAME:
        return name

    repo_branch = git_helpers.current_branch(project_repo_dir(project_dir))
    if is_main_workspace_branch(branch, repo_branch=repo_branch):
        return name
    return f"{name}/{_tmux_session_name(branch)}"


def exit_if_main_workspace_branch(project_dir: Path, branch: str, *, repo_branch: str) -> None:
    """Exit when *branch* resolves to the main workspace."""

    if not is_main_workspace_branch(branch, repo_branch=repo_branch):
        return
    print(
        (
            f"error: '{branch}' resolves to the main workspace at "
            f"{display_path(project_repo_dir(project_dir))} "
            "and cannot be managed as a branch workspace"
        ),
        file=sys.stderr,
    )
    raise SystemExit(1)


def copy_config(
    *,
    project_dir: Path | None = None,
    target: Path,
    branch: str | None = None,
    cwd: Path | None = None,
) -> None:
    """Copy known config files from the project config directory into *target*."""

    current = _resolved_cwd(cwd)
    if project_dir is None:
        proj_dir = require_current_project_dir(current)
    else:
        proj_dir = project_dir.resolve()
    resolved_target = target if target.is_absolute() else current / target
    if not resolved_target.is_dir():
        return

    config_dir = project_config_dir(proj_dir)
    if config_dir.is_dir():
        resolved_branch = branch
        if resolved_branch is None:
            workspace = current_workspace(proj_dir, cwd=current)
            if workspace is not None:
                resolved_branch = workspace.branch
        if resolved_branch is None:
            _copy_existing_config_files(config_dir, resolved_target)
            return
        workspace_config_dir = config_dir / resolved_branch
        _copy_existing_config_files(config_dir, resolved_target, include_dotenv=False)
        if (config_dir / ".env").exists():
            require_success(["cp", "-r", str(config_dir / ".env"), str(resolved_target)])
        if workspace_config_dir.is_dir():
            _copy_existing_config_files(workspace_config_dir, resolved_target, include_dotenv=False)
        _merge_config_dotenv_files([config_dir, workspace_config_dir], resolved_target)
