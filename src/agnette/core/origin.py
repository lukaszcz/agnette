"""Where a host value was written."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

__all__ = ["UNNAMED_ARGUMENT", "HostValue", "OriginKind", "ValueOrigin", "origin_label"]


class OriginKind(Enum):
    """The source of a host value."""

    ARGUMENT = "argument"  # the command line
    ENVIRONMENT = "environment"
    CONFIG = "config"  # a config file, package manifest or ``@inherit``


@dataclass(frozen=True, slots=True)
class ValueOrigin:
    """What supplied a host value.

    ``label`` names it in diagnostics (``None``: they name no origin). ``config_dir`` is
    the directory of the file setting a ``CONFIG`` value, ``None`` when unknown.
    """

    label: str | None
    kind: OriginKind
    config_dir: Path | None = None


#: A command-line value that no option typed: a positional token.
UNNAMED_ARGUMENT = ValueOrigin(None, OriginKind.ARGUMENT)


@dataclass(frozen=True, slots=True)
class HostValue:
    """A raw host value with its origin."""

    value: object
    origin: ValueOrigin


def origin_label(origin: ValueOrigin | None) -> str | None:
    """Return *origin*'s label; ``None`` for an unknown origin."""
    return None if origin is None else origin.label
