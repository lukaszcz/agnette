"""The catalog of named static warnings.

Every warning the AgL static passes can report has one entry: its name, the
level it is reported at unless configured otherwise, and whether a function may
declare its call results exempt from it (a warning about the value in a hole).
The catalog is data only — the analyses that raise each warning live in the
pass that owns it, and a :class:`~agnette.agl.diagnostics.Diagnostic` carries
just the entry's name. ``WARNING_CATALOG`` is the one lookup (a name is valid
iff it is a key); ``EXEMPTABLE_WARNINGS`` is the derived view ``@exempts``
validation reads.

It is a top-level leaf importing only the dependency-free text helpers, so any
layer may name a warning without pulling a pass in with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from agnette.util.text import one_of

__all__ = [
    "EXEMPTABLE_WARNINGS",
    "NOOP_PARSE_RETRIES",
    "SHELL_QUOTED_HOLE",
    "TAB_INDENTATION",
    "UNUSED_MODULE_DOC",
    "UNQUOTED_EXEC_HOLE",
    "WARNING_CATALOG",
    "WARNING_LEVELS",
    "StaticWarning",
    "WarningLevel",
    "warning_level_setting",
]

#: How a warning is treated: ``allow`` drops it, ``warn`` reports it, ``deny`` makes it an error.
type WarningLevel = Literal["allow", "warn", "deny"]

WARNING_LEVELS: tuple[WarningLevel, ...] = ("allow", "warn", "deny")


@dataclass(frozen=True, slots=True)
class StaticWarning:
    """One catalog entry."""

    name: str
    default_level: WarningLevel = "warn"
    exemptable: bool = False


TAB_INDENTATION = StaticWarning("tab-indentation")
NOOP_PARSE_RETRIES = StaticWarning("noop-parse-retries")
UNQUOTED_EXEC_HOLE = StaticWarning("unquoted-exec-hole", exemptable=True)
SHELL_QUOTED_HOLE = StaticWarning("shell-quoted-hole")
UNUSED_MODULE_DOC = StaticWarning("unused-module-doc")

WARNING_CATALOG = MappingProxyType(
    {
        entry.name: entry
        for entry in (
            TAB_INDENTATION,
            NOOP_PARSE_RETRIES,
            UNQUOTED_EXEC_HOLE,
            SHELL_QUOTED_HOLE,
            UNUSED_MODULE_DOC,
        )
    }
)

#: The warnings a function may declare its call results exempt from.
EXEMPTABLE_WARNINGS = frozenset(name for name, entry in WARNING_CATALOG.items() if entry.exemptable)


def warning_level_setting(name: str, level: object) -> WarningLevel:
    """Validate one configured level: *name* must be a catalog warning, *level* a level.

    The one validator behind ``[warnings]`` and ``--warning``; raises :class:`ValueError`
    whose message leaves the setting itself for the caller to name.
    """
    if name not in WARNING_CATALOG:
        raise ValueError(f"unknown warning; expected {one_of(WARNING_CATALOG)}")
    for known in WARNING_LEVELS:
        if known == level:
            return known
    raise ValueError(f"expected level {one_of(WARNING_LEVELS)}, got {_shown(level)}")


def _shown(level: object) -> str:
    """Spell a configured *level* as TOML or the command line does."""
    if isinstance(level, str):
        return f"'{level}'"
    if isinstance(level, bool):
        return str(level).lower()
    return str(level)
