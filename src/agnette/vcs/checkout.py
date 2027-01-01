"""Recognition of git checkouts from their files, without running git.

Every command finds its project this way, so it must cost next to nothing. Only ordinary
repositories and linked worktrees are read here; :func:`read_checkout` leaves anything that
could make git answer differently to git.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agnette.core.env import resolve_env

__all__ = ["Checkout", "UnusualCheckout", "read_checkout"]

_REDIRECTIONS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_BRANCH = "ref: refs/heads/"
# ``core.worktree``, a true ``core.bare``, or a second config file that may set them.
_UNUSUAL_SETTING = re.compile(
    r"^\s*(\[.*\]\s*)?(worktree(config)?\b|bare\b(?!\s*=\s*false\s*$))",
    re.IGNORECASE | re.MULTILINE,
)


class UnusualCheckout(Exception):
    """Only git can tell what the checkout is."""


@dataclass(frozen=True, slots=True)
class Checkout:
    """The checkout rooted at *root*; *branch* is ``None`` when its HEAD is detached."""

    root: Path
    branch: str | None


def read_checkout(path: Path, *, env: Mapping[str, str] | None = None) -> Checkout | None:
    """Return the git checkout containing the directory *path*, if any.

    Raises :class:`UnusualCheckout` where git may answer by more than is read here.
    """
    variables = resolve_env(env)
    if any(name in variables for name in _REDIRECTIONS):
        raise UnusualCheckout
    if not path.is_dir():
        return None
    start = path.resolve()
    ceilings = {
        os.path.realpath(ceiling)
        for ceiling in variables.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
        if ceiling
    }
    for directory in (start, *start.parents):
        if directory != start and str(directory) in ceilings:
            return None
        # A directory with a HEAD may itself be a git directory.
        if os.path.lexists(directory / ".git") or os.path.lexists(directory / "HEAD"):
            return _ordinary_checkout(directory, start)
    return None


def _ordinary_checkout(root: Path, start: Path) -> Checkout:
    try:
        git = git_dir = common = root / ".git"
        if not git.is_dir():
            git_dir = common = root / _line(git).removeprefix("gitdir: ")
            if (git_dir / "commondir").exists():
                common = git_dir / _line(git_dir / "commondir")
        head = _line(git_dir / "HEAD")
        # Git refuses a repository of another user, and does not look past a mount point.
        ordinary = (
            (common / "objects").is_dir()
            and (common / "refs").is_dir()
            and {place.stat().st_uid for place in (root, git, git_dir)} == {os.geteuid()}
            and root.stat().st_dev == start.stat().st_dev
            and not _UNUSUAL_SETTING.search(os.fsdecode((common / "config").read_bytes()))
        )
    except OSError:
        raise UnusualCheckout from None
    if ordinary and head.startswith(_BRANCH) and not head.endswith("/.invalid"):
        return Checkout(root, head.removeprefix(_BRANCH))
    if ordinary and re.fullmatch("[0-9a-f]{40,64}", head):
        return Checkout(root, None)
    raise UnusualCheckout


def _line(path: Path) -> str:
    return os.fsdecode(path.read_bytes()).rstrip("\n")
