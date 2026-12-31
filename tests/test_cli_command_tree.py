"""The Click tree a command line builds: only the built-in commands it names."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
import typer
from typer.main import get_command

from agnette.agm.cli import app
from agnette.agm.cli_support.command_tree import for_command_line


def _names(args: Sequence[str], *group: str) -> set[str]:
    """The command names of the group at *group* in the tree *args* builds."""
    command = get_command(for_command_line(app, args))
    for name in group:
        assert isinstance(command, typer.core.TyperGroup)
        command = command.commands[name]
    assert isinstance(command, typer.core.TyperGroup)
    return set(command.commands)


def _all_names(*group: str) -> set[str]:
    command = get_command(app)
    for name in group:
        assert isinstance(command, typer.core.TyperGroup)
        command = command.commands[name]
    assert isinstance(command, typer.core.TyperGroup)
    return set(command.commands)


def test_a_command_keeps_itself_and_exec_whose_options_registered_commands_share() -> None:
    assert _names(["help", "my-tool"]) == {"help", "exec"}
    assert _names(["exec", "-c", 'print "x"']) == {"exec"}


def test_a_word_that_names_no_built_in_keeps_only_the_options_a_registered_command_shares() -> None:
    assert _names(["my-tool", "run"]) == {"exec"}


def test_a_group_keeps_only_the_subcommand_named_after_it() -> None:
    assert _names(["--help", "pkg", "install", "--force", "my-lib"]) == {"pkg", "exec"}
    assert _names(["pkg", "install", "my-lib"], "pkg") == {"install"}


@pytest.mark.parametrize(
    ("args", "group"),
    (
        (["pkg", "my-typo"], ("pkg",)),
        (["pkg"], ("pkg",)),
        ([], ()),
    ),
)
def test_a_level_without_a_word_or_with_an_unknown_one_in_a_group_keeps_every_command(
    args: list[str], group: tuple[str, ...]
) -> None:
    assert _names(args, *group) == _all_names(*group)


def test_trimming_leaves_the_app_itself_whole() -> None:
    whole = _all_names()

    for_command_line(app, ["pkg", "install"])

    assert _all_names() == whole
