"""Canonical catalog of AgM top-level CLI commands.

Single source of truth for the top-level command names and their one-line
overview descriptions, consumed by the CLI help layer (:mod:`agnette.agm.parser`), and
for the shape of registered command paths and top-level reserved names.

This is a pure data leaf: it imports nothing from ``agm`` and pulls in no CLI
machinery.
"""

from __future__ import annotations

from collections.abc import Iterable

# Ordered (name, one-line description) for every top-level AgM command, as shown
# by ``agm help``.
COMMAND_OVERVIEW: tuple[tuple[str, str], ...] = (
    ("open", "Open a workspace's tmux session"),
    ("close", "Close a branch workspace"),
    ("workspace", "Manage workspaces"),
    ("init", "Initialize a project"),
    ("sync", "Fetch and merge project repositories"),
    ("dep", "Manage dependency checkouts"),
    ("pkg", "Manage AgL packages"),
    ("dev", "Development and integration tooling"),
    ("exec", "Run an AgL program"),
    ("repl", "Start the AgL REPL"),
    ("check", "Statically check AgL files"),
    ("test", "Run AgL tests"),
    ("run", "Run a command in a sandbox"),
    ("config", "Manage project configuration"),
    ("worktree", "Manage Git worktrees"),
    ("tmux", "Manage tmux sessions and layouts"),
    ("help", "Show help"),
)

COMMAND_NAMES: tuple[str, ...] = tuple(name for name, _ in COMMAND_OVERVIEW)

# Built-in command aliases.  These are not command-overview entries, but they
# reserve the same package-command and config-routing namespace as commands.
COMMAND_ALIASES: tuple[str, ...] = ("wsp", "wt")

RESERVED_COMMAND_NAMES: frozenset[str] = frozenset(COMMAND_NAMES) | frozenset(COMMAND_ALIASES)

# ``dev`` and ``test`` were added after packages could already register them.
# Package validation still uses the full set; readers use this set for persisted registrations.
LEGACY_RESERVED_COMMAND_NAMES: frozenset[str] = RESERVED_COMMAND_NAMES - {"dev", "test"}

# Top-level config sections that describe AgM's configuration schema rather than
# AgL modules: their keys are AgM's own or user-chosen names (an agent CLI, a
# dependency, a module root, a package pin), so no AgL route nests under them.
# ``warnings`` validates every key as a warning name; ``params`` is reserved.
SCHEMA_CONFIG_SECTION_NAMES: frozenset[str] = frozenset(
    {"agent", "deps", "modules", "packages", "params", "warnings"}
)

# Every top-level config section name AgM owns. A validated package's name and
# command paths never take one, so neither collides with AgM's own config.
RESERVED_CONFIG_SECTION_NAMES: frozenset[str] = RESERVED_COMMAND_NAMES | SCHEMA_CONFIG_SECTION_NAMES


def invalid_command_path(
    command_path: str, *, reserved: frozenset[str] = RESERVED_COMMAND_NAMES
) -> str | None:
    """Describe why *command_path* cannot name a registered command, or ``None``.

    Package commands extend the same command tree as AgM's own commands, so a
    registered path must be plain space-separated words that neither start at
    a *reserved* name nor look like an option. The default reserves only what
    would clash at dispatch, which is all an already-installed registration is
    held to; package validation passes :data:`RESERVED_CONFIG_SECTION_NAMES`.
    """

    words = command_path.split()
    if not words or " ".join(words) != command_path:
        return "must be space-separated words"
    if words[0] in reserved:
        return "begins with a name reserved by AgM"
    if any(word.startswith("-") for word in words):
        return "contains an option"
    return None


def is_subcommand_path(path: str, group_path: str) -> bool:
    return path.startswith(group_path + " ")


def has_subcommands(group_path: str, paths: Iterable[str]) -> bool:
    return any(is_subcommand_path(path, group_path) for path in paths)
