"""Path helpers shared across command areas."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath

from agnette.util.text import matching_candidates
from agnette.util.unicode import surrogate_index


def is_portable_relative_path(value: str) -> bool:
    """Whether *value* is a safe, canonical, portable POSIX-relative path.

    Rejects empty values, values naming no path component at all (``.`` and its
    spellings), backslashes, NUL bytes, absolute POSIX paths, Windows
    drive-relative or rooted paths, ``.``/``..`` components, and any value that
    does not already equal its own canonical POSIX rendering. This is the
    shared core of every "safe relative path" check in the codebase; callers
    that need additional constraints (line breaks, path depth, reserved names,
    an anchor escape check, ...) apply them on top of this predicate.
    """

    posix = PurePosixPath(value)
    return not (
        not value
        or "\\" in value
        or "\x00" in value
        or posix.is_absolute()
        or PureWindowsPath(value).drive
        or not posix.parts
        or any(part in {".", ".."} for part in posix.parts)
        or posix.as_posix() != value
    )


def lies_in(path: Path, directory: Path) -> bool:
    """Whether *path* is *directory* or below it, as both are spelled.

    Unlike ``Path.is_relative_to`` it builds no parents, which matters per loaded module.
    """
    parts = directory.parts
    return path.parts[: len(parts)] == parts


def display_path(path: Path, *, cwd: Path | None = None) -> str:
    """Return a user-facing string for *path*.

    If *path* is under *cwd*, return a relative path; otherwise return the
    absolute path unchanged.  When *cwd* is ``None``, ``Path.cwd()`` is used;
    if that directory is gone, *path* is returned unchanged.
    """

    try:
        return str(path.relative_to(cwd if cwd is not None else Path.cwd()))
    except (FileNotFoundError, ValueError):
        return str(path)


def path_candidates(incomplete: str) -> list[str]:
    """Return the sorted filesystem entries completing the path *incomplete*.

    The directory part of *incomplete* is kept as typed; a leading ``~/`` lists
    the home directory. Directories end in ``/``. Names starting with ``.`` are
    listed only once the typed name does. Only candidates a shell can take are
    returned: no line break, encodable as UTF-8. A directory that is missing or
    cannot be read gives nothing.
    """

    typed_dir = incomplete[: incomplete.rfind("/") + 1]
    prefix = incomplete[len(typed_dir) :]
    listed = expand_home(typed_dir) if typed_dir.startswith("~/") else typed_dir
    try:
        candidates = [
            f"{typed_dir}{entry.name}{'/' if entry.is_dir() else ''}"
            for entry in Path(listed).iterdir()
            if entry.name.startswith(prefix)
            and (prefix.startswith(".") or not entry.name.startswith("."))
        ]
    except (OSError, ValueError):
        return []
    return sorted(
        candidate
        for candidate in matching_candidates(candidates, incomplete)
        if surrogate_index(candidate) is None
    )


def expand_home(text: str) -> str:
    """Expand a leading ``~`` or ``~user`` in the path *text*."""
    return os.path.expanduser(text)


def anchor_path(text: str, config_dir: Path, cwd: Path) -> str:
    """Expand a leading ``~`` in, and anchor, the path *text* configured in *config_dir*.

    A relative path resolves against *config_dir* when it exists there, else against
    *cwd*. Blank text is not a usable path and is returned unchanged.
    """
    if not text.strip():
        return text
    expanded = expand_home(text)
    path = Path(expanded)
    if path.is_absolute():
        return expanded
    config_resolved = (config_dir / path).resolve()
    return str(config_resolved if config_resolved.exists() else (cwd / path).resolve())
