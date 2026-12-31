"""Dependency checkout helpers."""

from __future__ import annotations

import sys
from pathlib import Path

import agnette.vcs.git as git_helpers
from agnette.core.fs import is_dir
from agnette.core.path import display_path
from agnette.util.text import name_clause


def derive_dep_name(repo_url: str) -> str:
    """Derive a dependency name from *repo_url*."""

    try:
        return git_helpers.repo_name_from_url(repo_url)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from None


def require_dep_dir(deps_dir: Path, dep: str, dep_dir: Path) -> None:
    """Exit, naming the dependencies in *deps_dir*, unless *dep*'s directory *dep_dir* exists."""

    if is_dir(dep_dir):
        return
    known = [path.name for path in sorted(deps_dir.glob("*")) if is_dir(path)]
    hint = name_clause(dep, known, "dependencies") or "add one with 'agm dep new REPO_URL'"
    print(f"error: no dependency '{dep}' in {display_path(deps_dir)}; {hint}", file=sys.stderr)
    raise SystemExit(1)


def checkout_name(dep_dir: Path, path: Path) -> str | None:
    """Return the name of the checkout at *path*, relative to *dep_dir*; ``None`` outside it."""

    resolved_dep_dir = dep_dir.resolve(strict=False)
    resolved_path = path.resolve(strict=False)
    if resolved_path == resolved_dep_dir or resolved_dep_dir not in resolved_path.parents:
        return None
    return resolved_path.relative_to(resolved_dep_dir).as_posix()


def main_dep_repo(dep_dir: Path) -> Path:
    """Return the main checked-out dependency repo under *dep_dir*."""

    return git_helpers.find_first_git_repo(dep_dir, main_only=True)


def find_main_dep_repo(dep_dir: Path) -> Path | None:
    """Return the main dependency checkout, including a repository at *dep_dir*."""

    return git_helpers.first_git_repo(dep_dir, main_only=True, include_parent=True)
