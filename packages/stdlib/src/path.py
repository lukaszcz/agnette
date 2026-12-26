"""Path manipulation externs for ``std/path``."""

from __future__ import annotations

import os
from pathlib import Path, PurePath

from agl import AglException, array, nominals, option_none, option_some

from agnette.agl.runtime.host_text import scalar_host_text
from agnette.agl.runtime.parse_origin import reading_directory
from agnette.core.path import anchor_path, expand_home, path_candidates
from agnette.util.text import quoted

EncodingError = nominals.std.errors.EncodingError
RangeError = nominals.std.errors.RangeError


def candidates(prefix: str) -> object:
    """Return the filesystem entries completing the path *prefix*."""
    return array(path_candidates(prefix))


def join(parts: list[str]) -> str:
    """Join path *parts* using the host platform's separator and ``""`` as its identity."""
    return os.path.join(*parts) if parts else ""


def dirname(path: str) -> str:
    return os.path.dirname(path)


def basename(path: str) -> str:
    return os.path.basename(path)


def stem(path: str) -> str:
    """Return *path*'s final component without its extension."""
    return os.path.splitext(os.path.basename(path))[0]


def extension(path: str) -> object:
    """Return *path*'s extension, including its leading dot, when it has one."""
    _, extension = os.path.splitext(path)
    return option_some(extension) if extension else option_none()


def with_extension(path: str, extension: str) -> str:
    """Replace *path*'s extension with *extension*."""
    target = Path(path)
    try:
        return str(target.with_suffix(extension))
    except ValueError:
        reason = (
            "expected an empty extension or one like '.txt'"
            if target.name
            else "the path has no final component"
        )
        message = f"Cannot give {quoted(path)} the extension {quoted(extension)}: {reason}"
        raise AglException(RangeError(message=message)) from None


def with_name(path: str, name: str) -> str:
    """Replace *path*'s final component with *name*."""
    return os.path.join(os.path.dirname(path), name)


def absolute(path: str) -> str:
    """Return an absolute lexical form of *path*."""
    return scalar_host_text(os.path.abspath(path), EncodingError)


def normalize(path: str) -> str:
    """Collapse redundant separators and dot components in *path*."""
    return os.path.normpath(path)


def relative(path: str, base: str) -> str:
    """Return the lexical path from *base* to *path*."""
    return scalar_host_text(os.path.relpath(path, base), EncodingError)


def is_absolute(path: str) -> bool:
    return os.path.isabs(path)


def is_under(path: str, base: str) -> bool:
    """Check if *path* lexically resolves inside *base*, or is *base* itself."""
    return PurePath(os.path.normpath(path)).is_relative_to(os.path.normpath(base))


def parts(path: str) -> object:
    """Return the non-empty path components of *path*."""
    return array(Path(path).parts)


def expand_user(path: str) -> str:
    """Expand a leading ``~`` in *path* to the current user's home directory."""
    return scalar_host_text(expand_home(path), EncodingError)


def anchor(path: str, base: str) -> str:
    """Read the configured *path* of a file in *base*, as :func:`anchor_path` does."""
    return scalar_host_text(
        anchor_path(path, Path(base), reading_directory.get() or Path.cwd()), EncodingError
    )


def common_prefix(paths: list[str]) -> object:
    """Return the longest directory prefix shared by *paths*.

    An empty sequence, or absolute mixed with relative, has none.
    """
    try:
        return option_some(os.path.commonpath(paths))
    except ValueError:
        return option_none()


def home() -> str:
    """Return the current user's home directory."""
    return scalar_host_text(str(Path.home()), EncodingError)


__all__ = [
    "absolute",
    "anchor",
    "basename",
    "candidates",
    "common_prefix",
    "dirname",
    "expand_user",
    "extension",
    "home",
    "is_absolute",
    "is_under",
    "join",
    "normalize",
    "parts",
    "relative",
    "stem",
    "with_extension",
    "with_name",
]
