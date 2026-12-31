"""Run ``agm`` in the test's own process, where coverage and patches reach it."""

from __future__ import annotations

from click.testing import CliRunner, Result
from typer.main import get_command

from agnette.agm.cli import app


def invoke_agm(*argv: str) -> Result:
    """Run ``agm`` with *argv* in the current directory and environment.

    ``SystemExit`` becomes the result's exit code; any other exception propagates.
    """
    return CliRunner().invoke(get_command(app), list(argv), prog_name="agm", catch_exceptions=False)
