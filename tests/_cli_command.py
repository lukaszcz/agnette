"""The ``agm`` command tree, for tests that invoke it in their own process."""

from __future__ import annotations

import functools

from typer.core import TyperGroup
from typer.main import get_command

from agnette.agm import cli


@functools.cache
def agm_command() -> TyperGroup:
    """Return the whole ``agm`` command tree, which Typer needs a while to build.

    An invocation leaves nothing behind in it, so one serves every test of a process.
    """
    command = get_command(cli.app)
    assert isinstance(command, TyperGroup)
    return command
