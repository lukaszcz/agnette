"""Run a command with a controlling pseudo-terminal."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import select
import signal
import sys
import termios
import tty
from collections.abc import Sequence
from types import FrameType
from typing import NoReturn

from agnette.core.fs import write_all
from agnette.core.process import spawn_error_message, spawn_failure_status


def copy_terminal_size(source_fd: int, target_fd: int) -> None:
    """Copy terminal dimensions when *source_fd* provides them."""

    try:
        dimensions = fcntl.ioctl(source_fd, termios.TIOCGWINSZ, bytes(8))
        fcntl.ioctl(target_fd, termios.TIOCSWINSZ, dimensions)
    except OSError:
        pass


def _relay(master_fd: int) -> None:
    """Pass data between the user's terminal and the command's until either is gone."""
    sources = [master_fd]
    if os.isatty(0):
        sources.append(0)
    try:
        while master_fd in sources:
            readable, _writable, _exceptional = select.select(sources, [], [])
            for source_fd in readable:
                data = os.read(source_fd, 65_536)
                if not data:
                    sources.remove(source_fd)
                    continue
                write_all(1 if source_fd == master_fd else master_fd, data)
    except OSError as error:
        if error.errno != errno.EIO:
            raise


def _wait_exit_code(pid: int) -> int:
    _waited_pid, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)
    return exit_code if exit_code >= 0 else 128 - exit_code


def exec_command(command: Sequence[str]) -> NoReturn:
    """Replace this forked child with *command*, or report why it cannot start and exit."""

    try:
        os.execvp(command[0], list(command))
    except OSError as error:
        write_all(2, f"error: {spawn_error_message(command, error)}\n".encode())
        os._exit(spawn_failure_status(error))


def run(command: Sequence[str]) -> int:
    """Run *command* on a new controlling pseudo-terminal."""

    pid, master_fd = os.forkpty()
    if pid == 0:
        exec_command(command)

    copy_terminal_size(0, master_fd)
    previous_winch = signal.getsignal(signal.SIGWINCH)
    previous_termination_handlers = {
        number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)
    }
    terminal_attributes: list[int | list[bytes | int]] | None = None

    def resize(_number: int, _frame: FrameType | None) -> None:
        copy_terminal_size(0, master_fd)

    def forward(number: int, _frame: FrameType | None) -> None:
        os.killpg(pid, number)

    signal.signal(signal.SIGWINCH, resize)
    for number in previous_termination_handlers:
        signal.signal(number, forward)
    if os.isatty(0):
        terminal_attributes = termios.tcgetattr(0)
        tty.setraw(0)
    try:
        _relay(master_fd)
    finally:
        if terminal_attributes is not None:
            with contextlib.suppress(termios.error):  # The terminal may be gone.
                termios.tcsetattr(0, termios.TCSAFLUSH, terminal_attributes)
        signal.signal(signal.SIGWINCH, previous_winch)
        for number, handler in previous_termination_handlers.items():
            signal.signal(number, handler)
        os.close(master_fd)
    return _wait_exit_code(pid)


def main(argv: Sequence[str] | None = None) -> None:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if not arguments:
        raise SystemExit("command is required")
    raise SystemExit(run(arguments))


if __name__ == "__main__":
    main()
