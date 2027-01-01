"""Trim the Typer app to the built-in commands a command line names.

Typer converts every registered command into a Click command on each run, inspecting its
signature; a run invokes one. A trimmed app goes through Typer's own conversion, so the
commands it keeps are built exactly as in the whole app.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence

import typer
from typer.main import get_command_name
from typer.models import CommandInfo, TyperInfo


def for_command_line(app: typer.Typer, args: Sequence[str]) -> typer.Typer:
    """Return a copy of *app* keeping, per level, only the command *args* names there.

    Group callbacks take flags only, so the first word of *args* after a group is the
    command it invokes. A level without a word keeps all its commands, to list them, and so
    does one with an unknown word, to suggest a correction.
    """
    # Shell completion passes its words in the environment, so it gets the whole app.
    words = [arg for arg in args if not arg.startswith("-")]
    return _trimmed(app, words)


def _trimmed(app: typer.Typer, words: list[str]) -> typer.Typer:
    if not words:
        return app
    name, rest = words[0], words[1:]
    groups = [info for info in app.registered_groups if info.name == name]
    commands = [info for info in app.registered_commands if _command_name(info) == name]
    if not groups and not commands:
        return app
    trimmed = copy.copy(app)
    trimmed.registered_commands = commands
    trimmed.registered_groups = [_trimmed_group(info, rest) for info in groups]
    return trimmed


def _trimmed_group(info: TyperInfo, words: list[str]) -> TyperInfo:
    assert info.typer_instance is not None  # ``add_typer`` always records its app.
    trimmed = copy.copy(info)
    trimmed.typer_instance = _trimmed(info.typer_instance, words)
    return trimmed


def _command_name(info: CommandInfo) -> str:
    """The name Typer gives the command *info* registers."""
    if info.name:
        return info.name
    assert info.callback is not None
    return get_command_name(info.callback.__name__)
