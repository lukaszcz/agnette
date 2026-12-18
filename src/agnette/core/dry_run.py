"""Dry-run state and output helpers."""

from __future__ import annotations

import shlex
from pathlib import Path

_ENABLED = False


def set_enabled(value: bool) -> None:
    """Enable or disable dry-run mode for the current CLI invocation."""

    global _ENABLED
    _ENABLED = value


def enabled() -> bool:
    return _ENABLED


def runnable_cwd(cwd: Path) -> Path:
    """Return the working directory for a command that a dry run still has to run in *cwd*.

    A dry run creates no directory, so one it only planned is replaced by its
    nearest existing ancestor. A real run, and an existing *cwd*, return *cwd*
    unchanged.
    """

    if not _ENABLED:
        return cwd
    return next(ancestor for ancestor in (cwd, *cwd.parents) if ancestor.is_dir())


def format_command(cmd: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


def format_command_with_cwd(cmd: list[str], *, cwd: Path | None = None) -> str:
    if cwd is None:
        return format_command(cmd)
    return f"(cd {shlex.quote(str(cwd))} && {format_command(cmd)})"


def print_command(cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"dry-run: {format_command_with_cwd(cmd, cwd=cwd)}")


def print_operation(name: str, detail: str) -> None:
    print(f"dry-run: agm {name} {detail}")


def print_configuration(subject: str) -> None:
    print(f"dry-run: {subject} configuration")


def print_detail(label: str, value: str) -> None:
    print(f"dry-run:   {label}: {value}")


def print_status(line: str) -> None:
    """Print a line about the work under way: a heading or a finding.

    A dry run marks it like the rest of its plan, so its stdout holds nothing else.
    """

    print(f"dry-run: {line}" if _ENABLED else line, flush=True)


def print_result(done: str, planned: str | None = None) -> None:
    """Print a command's result line: *done* after a real run, *planned* (if any) in a dry run.

    A dry run performed nothing, so it never prints *done*. *planned* states what
    the operation lines do not show.
    """

    if not _ENABLED:
        print(done)
    elif planned is not None:
        print(f"dry-run: {planned}")


def print_labeled_command(label: str, cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"dry-run: command [{label}]: {format_command_with_cwd(cmd, cwd=cwd)}")
