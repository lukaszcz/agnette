"""Run ``agm`` in the test's own process, where coverage and patches reach it."""

from __future__ import annotations

import sys
from unittest.mock import patch

import click
from click.testing import CliRunner, Result
from typer.main import get_command

from agnette.agm.cli import app
from agnette.agm.main import main


def invoke_agm(*argv: str) -> Result:
    """Run ``agm`` with *argv* in the current directory and environment.

    ``SystemExit`` becomes the result's exit code; any other exception propagates.
    """
    return CliRunner().invoke(get_command(app), list(argv), prog_name="agm", catch_exceptions=False)


def invoke_executable(*argv: str) -> Result:
    """Run the ``agm`` executable's entry point with *argv*, which reports every usage error."""
    with patch.object(sys, "argv", ["agm", *argv]):
        return CliRunner().invoke(click.Command("agm", callback=main), [], catch_exceptions=False)
