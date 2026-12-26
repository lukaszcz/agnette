"""Tests for the controlling-terminal relay used by ``agm run --pty``."""

from __future__ import annotations

import errno
import fcntl
import os
import runpy
import signal
import socket
import struct
import subprocess
import sys
import termios
import tty
from pathlib import Path

import pytest

from agnette.sandbox import pty as sandbox_pty
from tests._timeouts import OUTLIVES_DEADLOCK


def test_relay_gives_child_a_controlling_terminal() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "agnette.sandbox.pty",
            "--",
            sys.executable,
            "-c",
            "import os; fd = os.open('/dev/tty', os.O_RDWR); os.close(fd); print('tty-ok')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "tty-ok" in result.stdout


def test_relay_returns_child_exit_status() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "agnette.sandbox.pty",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(7)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 7


@pytest.mark.parametrize("argv", [[], ["--"]])
def test_main_rejects_missing_command(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        sandbox_pty.main(argv)
    assert exc_info.value.code not in (0, None)


def _window_size(fd: int) -> tuple[int, ...]:
    return struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, bytes(8)))


def test_copy_terminal_size_copies_dimensions() -> None:
    source, source_peer = os.openpty()
    target, target_peer = os.openpty()
    try:
        fcntl.ioctl(source, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 101, 0, 0))
        sandbox_pty.copy_terminal_size(source, target)
        assert _window_size(target)[:2] == (33, 101)
    finally:
        for fd in (source, source_peer, target, target_peer):
            os.close(fd)


def test_copy_terminal_size_ignores_non_terminal() -> None:
    read_end, write_end = os.pipe()
    target, target_peer = os.openpty()
    try:
        before = _window_size(target)
        sandbox_pty.copy_terminal_size(read_end, target)
        assert _window_size(target) == before
    finally:
        for fd in (read_end, write_end, target, target_peer):
            os.close(fd)


def _started_child(monkeypatch: pytest.MonkeyPatch, master: int, *, tty_stdin: bool) -> None:
    """Fork a fake child whose terminal is *master* and which exits with 0 once it is gone."""
    monkeypatch.setattr(os, "forkpty", lambda: (12, master))
    monkeypatch.setattr(os, "waitpid", lambda pid, _flags: (pid, 0))
    monkeypatch.setattr(os, "isatty", lambda fd: tty_stdin and fd == 0)


def test_run_copies_terminal_input_and_output(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    master, child = socket.socketpair()
    child.sendall(b"output")
    child.shutdown(socket.SHUT_WR)
    stdin_read, stdin_write = os.pipe()
    os.write(stdin_write, b"input")
    os.close(stdin_write)
    saved_stdin = os.dup(0)
    _started_child(monkeypatch, master.detach(), tty_stdin=True)
    monkeypatch.setattr(termios, "tcgetattr", lambda _fd: [])
    monkeypatch.setattr(termios, "tcsetattr", lambda _fd, _when, _attributes: None)
    monkeypatch.setattr(tty, "setraw", lambda _fd: None)
    try:
        os.dup2(stdin_read, 0)
        assert sandbox_pty.run(["echo"]) == 0
    finally:
        os.dup2(saved_stdin, 0)
        for fd in (saved_stdin, stdin_read):
            os.close(fd)
    with child:
        assert child.recv(100) == b"input"
    assert capfd.readouterr().out == "output"


def test_run_ends_when_the_child_closes_its_terminal(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    master, child = os.openpty()
    tty.setraw(child)
    os.write(child, b"output")
    os.close(child)
    _started_child(monkeypatch, master, tty_stdin=False)

    assert sandbox_pty.run(["echo"]) == 0

    assert capfd.readouterr().out == "output"


def test_run_does_not_take_an_unexpected_read_error_for_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _started_child(monkeypatch, os.open(tmp_path, os.O_RDONLY), tty_stdin=False)

    with pytest.raises(IsADirectoryError):
        sandbox_pty.run(["echo"])


def _fake_child(monkeypatch: pytest.MonkeyPatch, *, tty_stdin: bool, status: int) -> None:
    """Fork a fake child on master fd 8 that exits with *status* once the relay starts."""
    monkeypatch.setattr(os, "forkpty", lambda: (12, 8))
    monkeypatch.setattr(os, "isatty", lambda fd: tty_stdin and fd == 0)
    monkeypatch.setattr(os, "close", lambda _fd: None)
    monkeypatch.setattr(os, "waitpid", lambda pid, _flags: (pid, status))
    monkeypatch.setattr(sandbox_pty.select, "select", lambda sources, _w, _e: ([8], [], []))

    def closed_terminal(_fd: int, _size: int) -> bytes:
        raise OSError(errno.EIO, "terminal closed")

    monkeypatch.setattr(os, "read", closed_terminal)


def test_run_forwards_signals_and_restores_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[tuple[int, int]] = []
    forwarded: list[tuple[int, int]] = []
    restored: list[tuple[int, int, object]] = []
    attributes: list[int | list[bytes | int]] = [0, 0, 0, 0, 0, 0, []]
    _fake_child(monkeypatch, tty_stdin=True, status=5 << 8)
    monkeypatch.setattr(
        sandbox_pty.fcntl,
        "ioctl",
        lambda fd, operation, _data: sizes.append((fd, operation)) or bytes(8),
    )
    monkeypatch.setattr(os, "killpg", lambda pid, number: forwarded.append((pid, number)))
    monkeypatch.setattr(sandbox_pty.termios, "tcgetattr", lambda _fd: attributes)
    monkeypatch.setattr(
        sandbox_pty.termios,
        "tcsetattr",
        lambda fd, when, value: restored.append((fd, when, value)),
    )
    monkeypatch.setattr(sandbox_pty.tty, "setraw", lambda _fd: None)

    def signals_during_relay(
        sources: list[int], _w: list[int], _e: list[int]
    ) -> tuple[list[int], list[int], list[int]]:
        for number in (signal.SIGWINCH, signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(number)
            assert callable(handler)
            handler(number, None)
        return [8], [], []

    monkeypatch.setattr(sandbox_pty.select, "select", signals_during_relay)
    handled = (signal.SIGWINCH, signal.SIGTERM, signal.SIGHUP)
    previous = [signal.getsignal(number) for number in handled]

    assert sandbox_pty.run(["echo"]) == 5

    assert [signal.getsignal(number) for number in handled] == previous
    get_size, set_size = termios.TIOCGWINSZ, termios.TIOCSWINSZ
    assert sizes == [(0, get_size), (8, set_size)] * 2
    assert forwarded == [(12, signal.SIGTERM), (12, signal.SIGHUP)]
    assert restored == [(0, termios.TCSAFLUSH, attributes)]


@pytest.mark.parametrize(("status", "expected"), [(7 << 8, 7), (signal.SIGTERM, 143)])
def test_main_without_a_terminal_exits_with_the_child_status(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: int
) -> None:
    _fake_child(monkeypatch, tty_stdin=False, status=status)

    def no_terminal(_fd: int) -> list[int | list[bytes | int]]:
        raise AssertionError("terminal mode touched without a terminal")

    monkeypatch.setattr(sandbox_pty.termios, "tcgetattr", no_terminal)

    with pytest.raises(SystemExit) as exc_info:
        sandbox_pty.main(["--", "echo"])
    assert exc_info.value.code == expected


def test_run_executes_child_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    class Executed(Exception):
        pass

    monkeypatch.setattr(os, "forkpty", lambda: (0, 8))

    def fake_execvp(_executable: str, _arguments: list[str]) -> None:
        raise Executed

    monkeypatch.setattr(os, "execvp", fake_execvp)

    with pytest.raises(Executed):
        sandbox_pty.run(["echo"])


def test_closing_the_terminal_keeps_the_exit_status(tmp_path: Path) -> None:
    program = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGHUP, lambda *_: sys.exit(5))\n"
        f"print('ready', flush=True)\ntime.sleep({OUTLIVES_DEADLOCK})\n"
    )
    # Opening a terminal makes it the controlling one of a session leader that has none.
    launcher = (
        "import os, sys\n"
        "os.close(os.open(os.ttyname(0), os.O_RDWR))\n"
        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
    )
    relay = ["-m", "agnette.sandbox.pty", "--", sys.executable, "-c", program]
    errors = tmp_path / "errors"
    terminal, line = os.openpty()
    with errors.open("wb") as error_output:
        process = subprocess.Popen(
            [sys.executable, "-c", launcher, *relay],
            stdin=line,
            stdout=line,
            stderr=error_output,
            start_new_session=True,
        )
    os.close(line)
    shown = b""
    while b"ready" not in shown:
        shown += os.read(terminal, 1024)
    os.close(terminal)

    status = process.wait()

    assert errors.read_text() == ""
    assert status == 5


def test_module_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["pty"])

    with pytest.warns(RuntimeWarning, match="found in sys.modules"):
        with pytest.raises(SystemExit) as exc_info:
            runpy.run_module("agnette.sandbox.pty", run_name="__main__")
    assert exc_info.value.code not in (0, None)


def test_a_command_that_cannot_start_is_reported_without_a_traceback() -> None:
    """Regression: the forked child's failed exec printed a traceback and ran on."""
    result = subprocess.run(
        [sys.executable, "-m", "agnette.sandbox.pty", "--", "agm-test-no-such-program"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 127
    output = result.stdout + result.stderr
    assert "agm-test-no-such-program" in output
    assert "Traceback" not in output


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (FileNotFoundError(2, "No such file", "tool"), 127),
        (PermissionError(13, "Denied", "tool"), 126),
    ],
)
def test_exec_failure_exits_with_the_shell_status(
    error: OSError, status: int, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def fail_exec(_file: str, _args: list[str]) -> None:
        raise error

    def exit_now(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr(sandbox_pty.os, "execvp", fail_exec)
    monkeypatch.setattr(sandbox_pty.os, "_exit", exit_now)

    with pytest.raises(SystemExit) as exc_info:
        sandbox_pty.exec_command(["tool"])

    assert exc_info.value.code == status
    assert "tool" in capfd.readouterr().err
