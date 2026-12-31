"""Render the AgL, config-file and host parameter errors that end a CLI command."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, NoReturn

from agnette.agm.cli_support.program_options import CommandUsageError, ProgramCommand
from agnette.agm.parser import error_clause
from agnette.config.claims import config_key_error_message
from agnette.config.general import ConfigFileError, ConfigKeyError, load_general_config

if TYPE_CHECKING:
    from collections.abc import Sequence

    from agnette.agl.diagnostics import Diagnostic
    from agnette.agl.runtime.types import ProgramDeclInfo
    from agnette.config.context import ConfigContext
    from agnette.config.general import GeneralConfig


def exit_for_agl_exception(error: BaseException) -> None:
    """Print a safe AgL or config-file error and exit, or return for an unrelated exception."""
    from agnette.agl.diagnostics import AglError, format_diagnostic
    from agnette.agl.runtime.boundary import AglException
    from agnette.agl.runtime.request import AgentCancelled
    from agnette.agl.semantics.exceptions import AglRaise

    if isinstance(error, AglError):
        message = "\n".join(format_diagnostic(d) for d in error.diagnostics())
        exit_code = 1
    elif isinstance(error, AgentCancelled):
        message = "Agent call cancelled — execution aborted."
        exit_code = 130
    elif isinstance(error, (AglRaise, AglException)):
        message = f"AgL exception: {error}"
        exit_code = 2
    elif isinstance(error, ConfigFileError):
        exit_for_config_file_error(error)
    else:
        return

    print(message, file=sys.stderr)
    raise SystemExit(exit_code) from None


def exit_for_config_file_error(error: ConfigFileError) -> NoReturn:
    """Report *error*, an unusable config file; exit 1."""
    print(f"error: {error}", file=sys.stderr)
    raise SystemExit(1) from error


def general_config_or_exit(context: "ConfigContext") -> "GeneralConfig":
    """Load the general config of *context*; report an unusable config file and exit 1."""
    try:
        return load_general_config(home=context.home, proj_dir=context.proj_dir, cwd=context.cwd)
    except ConfigFileError as exc:
        exit_for_config_file_error(exc)


def exit_for_config_key_error(error: ConfigKeyError) -> NoReturn:
    """Report *error*, an invalid config key, naming its file once located; exit 1."""
    print(f"error: {config_key_error_message(error)}", file=sys.stderr)
    raise SystemExit(1) from error


def fail_with_diagnostics(
    diagnostics: "Sequence[Diagnostic]",
    usage_diagnostics: "Sequence[Diagnostic]",
    *,
    source_name: str | None = None,
    program: "ProgramDeclInfo | None" = None,
    command: "ProgramCommand | None" = None,
) -> NoReturn:
    """Report host parameter *diagnostics* and fail the command.

    Prints each diagnostic that is not among *usage_diagnostics*. When any usage
    diagnostic exists, raises one :class:`CommandUsageError` folding their messages with
    ``; `` and carrying *program* and its *command*; otherwise exits 1.
    """
    from agnette.agl.diagnostics import configured_diagnostics, format_diagnostic

    for diag in configured_diagnostics(diagnostics, usage_diagnostics):
        print(format_diagnostic(diag, source_name=source_name), file=sys.stderr)
    if usage_diagnostics:
        raise CommandUsageError(
            "; ".join(error_clause(diag.message) for diag in usage_diagnostics), program, command
        )
    raise SystemExit(1)
