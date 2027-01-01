"""The error boundary of the ``agm`` command line."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, NoReturn, Protocol, cast

from agnette.agm.main import completing

if TYPE_CHECKING:
    import typer


def is_click_error(error: BaseException, kind: str = "ClickException") -> bool:
    """Whether *error* is a Click exception of class *kind*, by class and package name.

    Typer vendors its own copy of Click (``typer._click``) from 0.26 onward, so the
    errors its parser raises are *different classes* from ``click``'s whenever AgM is
    installed against such a Typer; an ``isinstance`` check alone silently stops
    recognizing them there.
    """

    return any(
        cls.__name__ == kind and cls.__module__.partition(".")[0] in {"click", "typer"}
        for cls in type(error).__mro__
    )


def command_path_of(ctx: typer.Context) -> list[str]:
    """Return the words naming the command of *ctx* after ``agm``."""
    names: list[str | None] = []
    current: typer.Context | None = ctx
    while current is not None and current.parent is not None:
        names.append(current.info_name)
        current = current.parent
    return [name for name in reversed(names) if name is not None]


class _ClickError(Protocol):
    """The parts of a Click exception AgM renders itself."""

    ctx: typer.Context | None

    def format_message(self) -> str: ...


def _exit_for_click_error(error: _ClickError, *, usage: bool) -> NoReturn:
    """Report a Click error in AgM's own shape and exit with a failure status.

    Click's sentence becomes an ``error:`` line; a usage error adds the usage lines of the
    command it was raised in and exits with that command's usage status, any other error
    with 1. Click's option parser raises without a context, so the
    command is then the one the command line names.
    """
    from agnette.agm.parser import command_path_named_by, exit_with_usage_error
    from agnette.util.text import error_clause

    # Click calls a bounded integer an "int range".
    sentence = error.format_message().replace("not a valid int range", "not a valid integer")
    message = f"error: {error_clause(sentence)}"
    if not usage:
        print(message, file=sys.stderr)
        raise SystemExit(1)
    command_path = (
        command_path_named_by(sys.argv[1:]) if error.ctx is None else command_path_of(error.ctx)
    )
    exit_with_usage_error(command_path, message)


def _exit_for_cli_error(error: BaseException) -> None:
    """Report a usage or environment failure as an ``error:`` line and exit, else return.

    Covers what a command line or its surroundings can cause -- bad arguments, an
    unparsable TOML file, a failed filesystem or process operation -- so that only a
    defect in AgM itself still ends in a traceback. A usage error exits with the status of
    its command (see :func:`~agnette.agm.parser.exit_with_usage_error`), the rest with 1.
    """
    from agnette.core.fs import os_error_text
    from agnette.core.path import display_path
    from agnette.core.toml import TomlFileError

    if is_click_error(error):
        _exit_for_click_error(cast(_ClickError, error), usage=is_click_error(error, "UsageError"))
    if is_click_error(error, "Abort"):
        # Click aborts when a prompt reads end of input.
        message = "unexpected end of input" if isinstance(error.__cause__, EOFError) else "aborted"
    elif isinstance(error, TomlFileError):
        message = f"cannot load {display_path(error.path)}: {error}"
    elif isinstance(error, OSError):
        message = os_error_text(error)
    else:
        return
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1) from None


@contextmanager
def error_boundary() -> Iterator[None]:
    """Report what a command line or its surroundings caused, and exit; a defect propagates.

    So does an interruption while completing, which ends without a message.
    """
    try:
        yield
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, KeyboardInterrupt) and completing():
            raise
        from agnette.agm.cli_support.agl_errors import exit_for_agl_exception

        exit_for_agl_exception(exc)
        _exit_for_cli_error(exc)
        raise
