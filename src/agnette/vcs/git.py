"""Git helpers shared across commands."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agnette.core.path import display_path
from agnette.core.process import (
    capture_or_exit,
    exit_for_command_failure,
    foreground_or_exit,
    require_capture,
    require_success,
    run_capture,
)


@dataclass(frozen=True)
class WorktreeInfo:
    path: Path
    branch: str | None
    locked: bool = False


def _git_args(repo_dir: Path) -> list[str]:
    return ["git", "-C", str(repo_dir)]


def require_git() -> None:
    """Exit when git is not installed, which leaves nothing recognizable as a repository."""

    if shutil.which("git") is None:
        print("error: git is not installed or not in PATH", file=sys.stderr)
        raise SystemExit(1)


def _probe(cmd: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run a git query whose failure means "no"; an absent git answers the same.

    Project discovery runs for every command, including those that need no git.
    """

    try:
        return run_capture(cmd, env=env)
    except FileNotFoundError:
        return 127, "", ""


def is_git_repo(path: Path) -> bool:
    """Return whether *path* is inside a git work tree."""

    returncode, stdout, _stderr = _probe(
        ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"]
    )
    # Inside a ``.git`` directory or a bare repository git succeeds but answers "false".
    return returncode == 0 and stdout.strip() == "true"


def find_checkout_root(path: Path) -> Path | None:
    """Return the root of the git work tree containing *path*, if any."""

    returncode, stdout, _stderr = _probe(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    return Path(stdout.strip()) if returncode == 0 else None


def checkout_root(cwd: Path | None = None) -> Path:
    """Return the git working-tree root for the checkout containing *cwd*."""

    current = Path.cwd() if cwd is None else cwd.resolve()
    root = find_checkout_root(current)
    repo_dir = current / "repo"
    if root is None and repo_dir.is_dir():
        root = find_checkout_root(repo_dir)
    if root is not None:
        return root
    require_git()
    print(
        f"error: neither {current} nor its repo/ is in a git repository; "
        "run this in a checkout of the repository",
        file=sys.stderr,
    )
    raise SystemExit(1)


def containing_root(path: Path, *, env: dict[str, str] | None = None) -> Path | None:
    """Return the containing git root for *path*, or None when absent."""

    if not path.exists():
        return None
    returncode, stdout, _stderr = _probe(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        env=env,
    )
    if returncode != 0:
        return None
    return Path(stdout.strip())


def exact_repo_root(path: Path, *, env: dict[str, str] | None = None) -> Path | None:
    """Return *path* when it is exactly a git repo root, otherwise None."""

    root = containing_root(path, env=env)
    if root is None:
        return None
    resolved_root = root.resolve()
    if resolved_root != path.resolve():
        return None
    return resolved_root


def has_commits(repo_dir: Path, *, env: dict[str, str] | None = None) -> bool:
    """Return whether *repo_dir* has a commit reachable from ``HEAD``."""

    return (
        capture_or_exit(
            [*_git_args(repo_dir), "rev-parse", "--verify", "HEAD"],
            env=env,
        )[0]
        == 0
    )


def has_staged_changes(
    repo_dir: Path,
    paths: Sequence[Path],
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """Return whether any *paths* have staged changes in *repo_dir*."""

    cmd = ["git", "-C", str(repo_dir), "diff", "--cached", "--quiet", "--", *map(str, paths)]
    returncode, stdout, stderr = capture_or_exit(cmd, env=env)
    if returncode not in {0, 1}:
        exit_for_command_failure(cmd, returncode, stdout=stdout, stderr=stderr)
    return returncode == 1


def git_common_dir(cwd: Path) -> Path:
    """Return the common git directory shared by the worktree at *cwd*."""

    common_dir = require_capture(
        [
            "git",
            "-C",
            str(cwd.resolve()),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
    ).strip()
    return Path(common_dir)


def fetch(repo_dir: Path, *, env: dict[str, str] | None = None) -> None:
    require_success([*_git_args(repo_dir), "fetch"], env=env)


def fetch_prune_all(repo_dir: Path, *, env: dict[str, str] | None = None) -> None:
    require_success([*_git_args(repo_dir), "fetch", "--all", "--prune"], env=env)


def merge(repo_dir: Path, *, env: dict[str, str] | None = None) -> None:
    """Run git merge using the current branch's configured upstream."""

    require_success([*_git_args(repo_dir), "merge"], env=env)


def current_branch(repo_dir: Path, *, env: dict[str, str] | None = None) -> str:
    """Return the checked-out branch, with or without commits, or ``HEAD`` when detached."""

    branch = require_capture([*_git_args(repo_dir), "branch", "--show-current"], env=env).strip()
    return branch or "HEAD"


def _worktree_create_start_point(
    repo_dir: Path,
    start_point: str,
    *,
    env: dict[str, str] | None = None,
) -> str:
    """Return the start point to pass when creating a worktree branch."""

    if local_branch_exists(repo_dir, start_point, env=env):
        return start_point
    remote_ref = unique_remote_branch_ref(repo_dir, start_point, env=env)
    if remote_ref is not None:
        return remote_ref
    return start_point


def worktree_add(
    repo_dir: Path,
    path: Path,
    branch: str,
    *,
    create: bool = False,
    track: bool = False,
    start_point: str | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Add a git worktree.

    With *track* the new branch tracks *start_point*, which is then used as
    given; this is how a branch published on a remote is checked out.  Without
    it a created branch tracks nothing and a start point naming a branch is
    resolved locally first, then across the remotes.
    """

    args = [*_git_args(repo_dir), "worktree", "add"]
    if create:
        args.extend(["-b", branch, "--track" if track else "--no-track"])
    args.append(str(path))
    if create and start_point is not None:
        resolved = (
            start_point if track else _worktree_create_start_point(repo_dir, start_point, env=env)
        )
        args.append(resolved)
    elif not create:
        args.append(branch)
    require_success(args, env=env)


def worktree_remove(
    repo_dir: Path,
    path: Path,
    *,
    force: bool = False,
    override_lock: bool = False,
    env: dict[str, str] | None = None,
) -> None:
    """Remove a git worktree; *force* discards its changes, *override_lock* also its lock."""

    args = [*_git_args(repo_dir), "worktree", "remove"]
    if override_lock:
        args.extend(["--force", "--force"])
    elif force:
        args.append("--force")
    args.append(str(path))
    require_success(args, env=env)


def worktree_is_clean(path: Path, *, env: dict[str, str] | None = None) -> bool:
    """Return whether the worktree at *path* has no changes that an unforced removal refuses."""

    status = [*_git_args(path), "status", "--porcelain", "--ignore-submodules=none"]
    return not require_capture(status, env=env)


def worktree_has_submodules(path: Path, *, env: dict[str, str] | None = None) -> bool:
    """Return whether the linked worktree at *path* holds submodule repositories of its own.

    An unforced removal refuses such a worktree.
    """

    modules = require_capture([*_git_args(path), "rev-parse", "--git-path", "modules"], env=env)
    directory = path / modules.strip()
    return directory.is_dir() and any(directory.iterdir())


def worktree_prune(repo_dir: Path, *, env: dict[str, str] | None = None) -> None:
    """Prune worktree registrations whose directories no longer exist."""

    require_success([*_git_args(repo_dir), "worktree", "prune"], env=env)


def worktree_list(repo_dir: Path, *, env: dict[str, str] | None = None) -> list[WorktreeInfo]:
    """Parse git worktree list --porcelain, which lists the main worktree first."""

    output = require_capture([*_git_args(repo_dir), "worktree", "list", "--porcelain"], env=env)
    worktrees: list[WorktreeInfo] = []
    path: Path | None = None
    branch: str | None = None
    locked = False
    prunable = False
    for line in output.splitlines():
        if not line:
            if path is not None and not prunable:
                worktrees.append(WorktreeInfo(path=path, branch=branch, locked=locked))
            path = None
            branch = None
            locked = False
            prunable = False
            continue
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line.startswith("branch "):
            ref = line.removeprefix("branch ")
            branch = ref.removeprefix("refs/heads/")
        elif line.startswith("locked"):
            locked = True
        elif line.startswith("prunable"):
            # git flags worktrees whose gitdir is missing/broken; their
            # directory no longer exists, so skip them rather than operate on it.
            prunable = True
    if path is not None and not prunable:
        worktrees.append(WorktreeInfo(path=path, branch=branch, locked=locked))
    return worktrees


def names_commit(repo_dir: Path, name: str, *, env: dict[str, str] | None = None) -> bool:
    """Return whether *name* is a local branch, tag or other revision naming a commit."""

    returncode, _stdout, _stderr = capture_or_exit(
        [*_git_args(repo_dir), "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], env=env
    )
    return returncode == 0


def branch_delete(
    repo_dir: Path,
    branch: str,
    *,
    force: bool = False,
    env: dict[str, str] | None = None,
) -> None:
    flag = "-D" if force else "-d"
    require_success([*_git_args(repo_dir), "branch", flag, branch], env=env)


def branch_upstream(
    repo_dir: Path, branch: str = "", *, env: dict[str, str] | None = None
) -> str | None:
    """Return the upstream of *branch* (default: the one checked out), or None without one.

    An upstream whose remote-tracking ref is gone counts as none, as does a detached HEAD's.
    """

    returncode, stdout, _ = capture_or_exit(
        [*_git_args(repo_dir), "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"],
        env=env,
    )
    if returncode != 0:
        return None
    return stdout.strip()


def _is_ancestor(
    repo_dir: Path,
    ancestor: str,
    descendant: str,
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """Return whether *ancestor* is an ancestor of *descendant*."""

    return (
        foreground_or_exit(
            [*_git_args(repo_dir), "merge-base", "--is-ancestor", ancestor, descendant],
            env=env,
        )
        == 0
    )


def branch_can_delete(
    repo_dir: Path,
    branch: str,
    *,
    force: bool = False,
    env: dict[str, str] | None = None,
) -> bool:
    """Return whether a local branch can be deleted with -d (or -D if *force*)."""

    if not local_branch_exists(repo_dir, branch, env=env):
        return False
    if force:
        return True
    upstream = branch_upstream(repo_dir, branch, env=env)
    target = upstream if upstream is not None else "HEAD"
    return _is_ancestor(repo_dir, branch, target, env=env)


def local_branch_exists(repo_dir: Path, branch: str, *, env: dict[str, str] | None = None) -> bool:
    return (
        foreground_or_exit(
            [*_git_args(repo_dir), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            env=env,
        )
        == 0
    )


def remote_names(repo_dir: Path, *, env: dict[str, str] | None = None) -> list[str]:
    """Return the remotes configured for *repo_dir*, in git's own order."""

    output = require_capture([*_git_args(repo_dir), "remote"], env=env)
    return [line.strip() for line in output.splitlines() if line.strip()]


def remotes_with_branch(
    repo_dir: Path, branch: str, *, env: dict[str, str] | None = None
) -> list[str]:
    """Return the remotes whose remote-tracking refs carry *branch*."""

    return [
        remote
        for remote in remote_names(repo_dir, env=env)
        if foreground_or_exit(
            [
                *_git_args(repo_dir),
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/remotes/{remote}/{branch}",
            ],
            env=env,
        )
        == 0
    ]


def unique_remote_branch_ref(
    repo_dir: Path, branch: str, *, env: dict[str, str] | None = None
) -> str | None:
    """Return the remote-tracking ref for *branch*, or None when no remote has it.

    This mirrors git's own resolution of a branch name that is not checked out
    locally: exactly one remote carrying the branch identifies it, while several
    remotes make the name ambiguous and are rejected rather than guessed.
    """

    remotes = remotes_with_branch(repo_dir, branch, env=env)
    if not remotes:
        return None
    if len(remotes) > 1:
        print(
            f"error: branch '{branch}' exists on several remotes: {', '.join(remotes)}",
            file=sys.stderr,
        )
        print(
            f"hint: pick one first, e.g. git branch --track {branch} {remotes[0]}/{branch}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return f"{remotes[0]}/{branch}"


def default_remote_branch_ref(repo_dir: Path, *, env: dict[str, str] | None = None) -> str:
    """Return the local remote-tracking ref for origin's default branch, or exit.

    The ref is ``refs/remotes/origin/HEAD``, which ``git clone`` records and a remote
    added later lacks until ``git remote set-head`` sets it.
    """

    returncode, stdout, _ = capture_or_exit(
        [*_git_args(repo_dir), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        env=env,
    )
    default_ref = stdout.strip() if returncode == 0 else ""
    if default_ref:
        return default_ref
    path = display_path(repo_dir)
    if "origin" not in remote_names(repo_dir, env=env):
        reason = (
            "it has no remote named 'origin'; "
            f"add one with 'git -C {path} remote add origin URL' and fetch it"
        )
    else:
        reason = (
            "refs/remotes/origin/HEAD is not set; "
            f"set it with 'git -C {path} remote set-head origin --auto'"
        )
    print(f"error: cannot determine the default branch of {path}: {reason}", file=sys.stderr)
    raise SystemExit(1)


def remote_unmerged_branches(
    repo_dir: Path,
    *,
    base_ref: str,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Return remote branches not merged into *base_ref*."""

    output = require_capture(
        [
            *_git_args(repo_dir),
            "for-each-ref",
            "--format=%(refname:short)",
            f"--no-merged={base_ref}",
            "refs/remotes/origin",
        ],
        env=env,
    )
    return output.splitlines()


def create_tracking_branch(
    repo_dir: Path,
    branch: str,
    remote_branch: str,
    *,
    env: dict[str, str] | None = None,
) -> None:
    require_success(
        [*_git_args(repo_dir), "branch", "--track", branch, remote_branch],
        env=env,
    )


def ls_remote_head(repo_url: str, *, env: dict[str, str] | None = None) -> str:
    return require_capture(["git", "ls-remote", "--symref", repo_url, "HEAD"], env=env)


def default_branch_from_remote(repo_url: str, *, env: dict[str, str] | None = None) -> str:
    """Return the default branch for a remote repository URL."""

    output = ls_remote_head(repo_url, env=env)
    for line in output.splitlines():
        if line.startswith("ref:"):
            parts = line.split()
            if len(parts) >= 2:
                return parts[1].removeprefix("refs/heads/")
    print(
        f"error: cannot determine the default branch of {repo_url}: "
        "the remote advertises none (it is empty or its HEAD is detached)",
        file=sys.stderr,
    )
    raise SystemExit(1)


def default_branch_from_repo(repo_path: Path, *, env: dict[str, str] | None = None) -> str:
    """Return the default branch of the local repository's origin, or exit."""

    return default_remote_branch_ref(repo_path, env=env).removeprefix("origin/")


def repo_name_from_url(repo_url: str) -> str:
    """Derive a repository name from *repo_url*: its last path segment without `.git`.

    Like git, a colon before any slash in a URL without a scheme marks scp-like
    `host:path` syntax, whose path follows the colon.
    """

    path = repo_url
    head = repo_url.split("/", 1)[0]
    if "://" not in repo_url and ":" in head:
        path = repo_url.split(":", 1)[1]
    name = path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if name in {"", ".", ".."}:
        raise ValueError(
            f"cannot derive a name from the repository URL '{repo_url}': expected it to end in "
            "the repository's name, as https://example.com/org/name.git does"
        )
    return name


def first_git_repo(
    parent_dir: Path,
    *,
    main_only: bool = False,
    include_parent: bool = False,
) -> Path | None:
    """Return the first Git root, optionally requiring a main checkout."""

    resolved_parent = parent_dir.resolve(strict=False)
    if include_parent:
        # A linked worktree's `.git` is a file; a main checkout's is a directory.
        git_marker = parent_dir / ".git"
        repo_root = exact_repo_root(parent_dir)
        if repo_root is not None and (not main_only or git_marker.is_dir()):
            return repo_root

    candidates: list[Path] = []
    for directory, child_names, _file_names in parent_dir.walk():
        child_names[:] = sorted(name for name in child_names if name != ".git")
        for child_name in tuple(child_names):
            path = directory / child_name
            git_marker = path / ".git"
            if git_marker.exists():
                repo_root = exact_repo_root(path)
                if repo_root is not None:
                    child_names.remove(child_name)
                    if not main_only or git_marker.is_dir():
                        candidates.append(repo_root)
    if not candidates:
        return None

    def _repo_sort_key(path: Path) -> tuple[int, str]:
        return len(path.relative_to(resolved_parent).parts), str(path)

    return min(candidates, key=_repo_sort_key)


def find_first_git_repo(parent_dir: Path, *, main_only: bool = False) -> Path:
    """Find the first child Git root, optionally requiring a main checkout."""

    repo_root = first_git_repo(parent_dir, main_only=main_only)
    if repo_root is not None:
        return repo_root
    print(
        f"error: {display_path(parent_dir)} contains no git repository; "
        "expected a clone in one of its subdirectories",
        file=sys.stderr,
    )
    raise SystemExit(1)


def fetch_output(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a git-related command and capture output."""

    return capture_or_exit(args, cwd=cwd, env=env)
