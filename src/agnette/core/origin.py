"""Where a host value was written."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

__all__ = ["UNNAMED_ARGUMENT", "HostValue", "OriginKind", "ValueOrigin"]


class OriginKind(Enum):
    """The source of a host value."""

    ARGUMENT = "argument"  # the command line
    ENVIRONMENT = "environment"
    CONFIG = "config"  # a config file, package manifest or ``@inherit``


@dataclass(frozen=True, slots=True)
class ValueOrigin:
    """What supplied a host value; build one with the constructor of its kind.

    ``label`` names it in diagnostics (``None``: they name no origin). ``config_dir`` is
    the directory of the file setting a ``CONFIG`` value, ``None`` for any other kind.
    """

    label: str | None
    kind: OriginKind
    config_dir: Path | None = None

    @classmethod
    def argument(cls, label: str | None) -> ValueOrigin:
        """Return the origin of a command-line value."""
        return cls(label, OriginKind.ARGUMENT)

    @classmethod
    def environment(cls, label: str) -> ValueOrigin:
        """Return the origin of an environment variable's value."""
        return cls(label, OriginKind.ENVIRONMENT)

    @classmethod
    def config(cls, label: str | None, config_dir: Path) -> ValueOrigin:
        """Return the origin of a value set by a file in *config_dir*."""
        return cls(label, OriginKind.CONFIG, config_dir)


#: A command-line value that no option typed: a positional token.
UNNAMED_ARGUMENT = ValueOrigin.argument(None)


@dataclass(frozen=True, slots=True)
class HostValue:
    """A raw host value with its origin."""

    value: object
    origin: ValueOrigin
