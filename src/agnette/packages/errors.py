"""Shared errors for package store operations."""

from collections.abc import Iterable
from pathlib import Path

from agnette.util.text import name_clause


class PackageInstallError(ValueError):
    """Raised when package installation or removal cannot safely proceed."""


class DisciplineError(ValueError):
    """Raised when a package directory violates package discipline."""


class FetchError(ValueError):
    """Raised when a package archive cannot be fetched or verified."""


def error_detail(exc: BaseException, *, at: Path | None = None) -> str:
    """Return the cause of *exc* for a message that already states the failed operation.

    An ``OSError`` renders as its system message, followed by the path it
    failed on unless that is *at* (the path the message already names); an
    undecodable file as such; anything else as its own text.
    """

    if isinstance(exc, UnicodeDecodeError):
        return "file is not valid UTF-8 text"
    if isinstance(exc, OSError) and exc.strerror is not None:
        filename: object = exc.filename
        if filename is None or (at is not None and str(filename) == str(at)):
            return exc.strerror
        return f"{exc.strerror}: {filename}"
    return str(exc)


def with_known_names(message: str, name: str, known: Iterable[str], label: str) -> str:
    """Return *message* on the unknown *name*, followed by its :func:`name_clause` if any.

    Names of more dot-separated words are listed after the others.
    """

    def words(candidate: str) -> int:
        return candidate.count(".")

    names = sorted(known, key=words)
    return "; ".join(filter(None, (message, name_clause(name, names, label))))
