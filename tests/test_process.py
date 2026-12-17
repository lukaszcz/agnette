"""Focused tests for subprocess helpers."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import agnette.core.process as process_mod
from agnette.core.process import (
    deferred_interrupts,
    run_capture,
    run_capture_result,
    run_foreground,
    run_foreground_ignoring_signals,
    terminating_signals_raise_interrupt,
)
from tests._proc_helpers import wait_for_signal_ignored_script


@pytest.mark.parametrize("transition", ["install", "restore"])
def test_signal_during_deferral_transition(
    monkeypatch: pytest.MonkeyPatch, default_sigint: None, transition: str
) -> None:
    set_handler = signal.signal
    caller_mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    entered = False

    def swap_and_signal(number: int, handler: Any) -> Any:
        previous = set_handler(number, handler)
        if number == signal.SIGINT:
            restoring = handler is signal.default_int_handler
            if transition == "install" and not restoring:
                signal.raise_signal(signal.SIGTERM)
            elif transition == "restore" and restoring:
                signal.raise_signal(signal.SIGINT)
        return previous

    with terminating_signals_raise_interrupt():
        with monkeypatch.context() as patch:
            patch.setattr(signal, "signal", swap_and_signal)
            with pytest.raises(KeyboardInterrupt), deferred_interrupts():
                entered = True
                assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == caller_mask

        assert entered
        assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == caller_mask
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with pytest.raises(KeyboardInterrupt):
                signal.raise_signal(number)


@pytest.mark.parametrize("boundary", ["spawn", "unmask", "reader", "reader-failure"])
@pytest.mark.parametrize("mode", ["foreground", "capture", "stdin", "file"])
def test_startup_interrupt_reaps_child_and_runs_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    default_sigint: None,
    boundary: str,
    mode: str,
) -> None:
    """An interrupt before waiting must release the child and external resources."""
    children: list[subprocess.Popen[bytes]] = []
    original_spawn = subprocess.Popen
    original_mask = signal.pthread_sigmask
    original_start = process_mod.threading.Thread.start
    cleanup = tmp_path / "cleaned"

    def spawn(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = original_spawn(*args, **kwargs)
        children.append(child)
        if boundary == "spawn" and len(children) == 1:
            signal.raise_signal(signal.SIGINT)
        return child

    def mask(how: int, signals: Any) -> set[signal.Signals]:
        previous = original_mask(how, signals)
        if boundary == "unmask" and children and how == signal.SIG_SETMASK:
            monkeypatch.setattr(signal, "pthread_sigmask", original_mask)
            signal.raise_signal(signal.SIGINT)
        return previous

    started_threads = 0

    def start(thread: process_mod.threading.Thread) -> None:
        nonlocal started_threads
        if boundary == "reader-failure" and started_threads > 0:
            raise RuntimeError("thread creation failed")
        original_start(thread)
        started_threads += 1
        if boundary == "reader":
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(signal, "pthread_sigmask", mask)
    monkeypatch.setattr(process_mod.threading.Thread, "start", start)
    try:
        error = RuntimeError if boundary == "reader-failure" else KeyboardInterrupt
        with pytest.raises(error):
            options: dict[str, Any] = {}
            run = run_capture_result
            if mode == "stdin":
                options["stdin_text"] = "input"
            elif mode == "file":
                options["stdout_to_file"] = True
            elif mode == "foreground" and boundary == "spawn":
                # Only the spawn boundary exists without output threads.
                options["isolate_process_group"] = True
                run = run_foreground
            run(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                **options,
                interrupt_cleanup_cmd=[
                    sys.executable,
                    "-c",
                    "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                    str(cleanup),
                ],
            )
        assert children[0].poll() is not None
        assert cleanup.exists()
    finally:
        monkeypatch.setattr(subprocess, "Popen", original_spawn)
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


def test_run_capture_result_streams_stdout_and_stderr_before_process_exit(tmp_path: Path) -> None:
    script = tmp_path / "stream.py"
    script.write_text(
        "import sys, time\n"
        'sys.stdout.write("out-1")\n'
        "sys.stdout.flush()\n"
        "time.sleep(0.05)\n"
        'sys.stderr.write("err-1")\n'
        "sys.stderr.flush()\n"
        "time.sleep(0.05)\n"
        'sys.stdout.write("out-2\\n")\n'
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )

    events: list[tuple[str, str, float]] = []
    started = time.monotonic()

    result = run_capture_result(
        [sys.executable, str(script)],
        stdout_callback=lambda chunk: events.append(("stdout", chunk, time.monotonic() - started)),
        stderr_callback=lambda chunk: events.append(("stderr", chunk, time.monotonic() - started)),
    )

    stdout = result.stdout.text()
    stderr = result.stderr.text()
    assert result.returncode == 0
    assert stdout == "out-1out-2\n"
    assert stderr == "err-1"
    assert events
    # Pipe reads may coalesce adjacent writes under concurrent test load; callbacks
    # must preserve each stream's content and order, not an OS-dependent chunking.
    stdout_chunks = [chunk for stream, chunk, _ in events if stream == "stdout"]
    stderr_chunks = [chunk for stream, chunk, _ in events if stream == "stderr"]
    assert "".join(stdout_chunks) == stdout
    assert "".join(stderr_chunks) == stderr


def test_file_capture_streams_before_exit_and_preserves_final_output(tmp_path: Path) -> None:
    released = tmp_path / "released"
    script = (
        "import pathlib, sys, time\n"
        "sys.stdout.write('first\\n'); sys.stdout.flush()\n"
        "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)\n"
        "sys.stdout.write('last'); sys.stderr.write('diagnostic')\n"
        "sys.exit(7)\n"
    )
    chunks: list[str] = []

    def progress(chunk: str) -> None:
        chunks.append(chunk)
        released.touch()

    result = run_capture_result(
        [sys.executable, "-c", script, str(released)],
        stdout_to_file=True,
        stdout_callback=progress,
        idle_timeout=5,
    )

    assert result.returncode == 7
    assert result.stdout.text() == "first\nlast"
    assert "".join(chunks) == result.stdout.text()
    assert result.stderr.text() == "diagnostic"


@pytest.mark.parametrize("command", [["/missing/executable"], ["invalid\x00command"]])
def test_file_capture_reports_spawn_failure(command: list[str]) -> None:
    result = run_capture_result(command, stdout_to_file=True)

    assert result.spawn_error is not None
    assert result.returncode is None
    assert result.stdout.data == b""


@pytest.mark.parametrize(
    ("run", "isolated"),
    [
        pytest.param(run_foreground, False, id="foreground"),
        pytest.param(
            lambda cmd: run_foreground(cmd, isolate_process_group=True), True, id="isolated"
        ),
        pytest.param(lambda cmd: run_capture_result(cmd).returncode, True, id="capture"),
    ],
)
def test_a_child_leaves_the_terminal_session_only_when_isolated(
    run: Callable[[list[str]], int | None], isolated: bool
) -> None:
    """An interactive prompt needs this session; an isolated tree is torn down as one group."""
    probe = f"import os, sys; sys.exit(os.getsid(0) != {os.getsid(0)})"
    assert run([sys.executable, "-c", probe]) == int(isolated)


# ---------------------------------------------------------------------------
# run_capture_result
# ---------------------------------------------------------------------------


def _enoexec_file(tmp_path: Path) -> Path:
    """An executable file the kernel cannot run (ELF magic, no valid image)."""
    path = tmp_path / "garbage_binary"
    path.write_bytes(b"\x7fELFgarbage")
    path.chmod(0o755)
    return path


def _non_executable_file(tmp_path: Path) -> Path:
    path = tmp_path / "not_executable.sh"
    path.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    path.chmod(0o644)
    return path


_UNSTARTABLE: list[Any] = [
    pytest.param(lambda _tmp: ["agm-test-no-such-program"], FileNotFoundError, id="absent"),
    pytest.param(lambda _tmp: ["/nonexistent/binary"], FileNotFoundError, id="missing-path"),
    pytest.param(
        lambda tmp: [str(_non_executable_file(tmp))], PermissionError, id="not-executable"
    ),
    pytest.param(lambda tmp: [str(_enoexec_file(tmp))], OSError, id="enoexec"),
    pytest.param(lambda _tmp: ["sh", "-c", "echo \x00bad"], ValueError, id="null-byte"),
]


@pytest.mark.parametrize(("make_cmd", "_error"), _UNSTARTABLE)
def test_a_command_that_cannot_start_is_a_spawn_error_result(
    tmp_path: Path, make_cmd: Callable[[Path], list[str]], _error: type[Exception]
) -> None:
    cmd = make_cmd(tmp_path)
    result = run_capture_result(cmd)
    assert result.spawn_error is not None
    assert cmd[0] in result.spawn_error
    assert "[Errno" not in result.spawn_error
    assert result.returncode is None
    assert (result.stdout.data, result.stderr.data, result.timed_out) == (b"", b"", False)


@pytest.mark.parametrize(("make_cmd", "error"), _UNSTARTABLE)
def test_run_capture_reraises_the_original_spawn_error(
    tmp_path: Path, make_cmd: Callable[[Path], list[str]], error: type[Exception]
) -> None:
    cmd = make_cmd(tmp_path)
    with pytest.raises(error) as raised:
        run_capture(cmd)
    assert type(raised.value) is error
    if isinstance(raised.value, OSError):
        assert raised.value.filename == cmd[0]


def test_a_clean_exit_with_no_output() -> None:
    result = run_capture_result([sys.executable, "-c", "pass"])
    assert result.returncode == 0
    assert (result.stdout.text(), result.stderr.text()) == ("", "")
    assert result.elapsed > 0
    assert (result.timed_out, result.spawn_error) == (False, None)


@pytest.mark.parametrize(
    ("script", "stdout", "stderr"),
    [
        ("print('hello'); print('world', file=sys.stderr)", "hello\n", "world\n"),
        ("print('only-out')", "only-out\n", ""),
        ("print('only-err', file=sys.stderr)", "", "only-err\n"),
    ],
)
def test_stdout_and_stderr_are_captured_separately(script: str, stdout: str, stderr: str) -> None:
    result = run_capture_result([sys.executable, "-c", f"import sys; {script}"])
    assert (result.stdout.text(), result.stderr.text()) == (stdout, stderr)


def test_a_nonzero_exit_is_a_result_not_an_error() -> None:
    result = run_capture_result([sys.executable, "-c", "raise SystemExit(7)"])
    assert (result.returncode, result.timed_out, result.spawn_error) == (7, False, None)


def test_stdin_text_is_passed() -> None:
    result = run_capture_result(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
        stdin_text="hello from stdin",
    )
    assert (result.returncode, result.stdout.text()) == (0, "hello from stdin\n")


def test_cwd_and_env_are_forwarded(tmp_path: Path) -> None:
    env = {**os.environ, "_AGM_RCR_TEST": "magic42"}
    result = run_capture_result(
        [sys.executable, "-c", "import os; print(os.getcwd()); print(os.environ['_AGM_RCR_TEST'])"],
        cwd=tmp_path,
        env=env,
    )
    assert result.stdout.text() == f"{tmp_path.resolve()}\nmagic42\n"


class TestRunCaptureResultIdleTimeout:
    @pytest.mark.parametrize("idle_timeout", [0, 0.2])
    def test_a_silent_child_is_killed(self, idle_timeout: float) -> None:
        result = run_capture_result(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            idle_timeout=idle_timeout,
        )
        assert result.timed_out is True
        assert result.returncode == -signal.SIGTERM
        assert result.elapsed >= idle_timeout

    def test_a_silent_child_is_killed_after_output_before_silence(self) -> None:
        script = "import sys, time\nprint('initial')\nsys.stdout.flush()\ntime.sleep(60)\n"
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=0.3)
        assert result.timed_out is True
        assert result.stdout.data == b"initial\n"

    def test_process_with_output_survives_idle_timeout(self) -> None:
        """A process that keeps producing output within the timeout window completes."""
        script = (
            "import time, sys\n"
            "for i in range(3):\n"
            "    print(f'chunk {i}')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.1)\n"
        )
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=1.0)
        assert (result.returncode, result.timed_out) == (0, False)
        assert result.stdout.text() == "chunk 0\nchunk 1\nchunk 2\n"

    def test_idle_timeout_remains_active_after_output_streams_close(self) -> None:
        script = "import os, time; os.close(1); os.close(2); time.sleep(60)"
        result = run_capture_result([sys.executable, "-c", script], idle_timeout=0.2)
        assert result.timed_out is True
        assert result.returncode == -signal.SIGTERM


# ---------------------------------------------------------------------------
# stdin_text threading — 2MB stdin must not BrokenPipeError or deadlock
# ---------------------------------------------------------------------------


class TestRunCaptureResultLargeStdin:
    """stdin_text is written from a thread; large stdin must not raise or deadlock."""

    def test_large_stdin_to_true_does_not_raise(self) -> None:
        """2MB stdin to 'true' (which never reads stdin) must return rc=0, no exception."""
        result = run_capture_result(["true"], stdin_text="x" * 2_000_000)
        assert result.returncode == 0
        assert result.spawn_error is None

    def test_large_stdin_to_cat_completes_without_deadlock(self) -> None:
        """Large stdin to 'cat' (reads all stdin, writes all stdout) must complete."""
        payload = "line\n" * 50_000  # ~350KB
        result = run_capture_result(["cat"], stdin_text=payload)
        assert result.returncode == 0
        assert result.stdout.text() == payload


def test_capture_can_run_from_a_worker_thread() -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(run_capture, [sys.executable, "-c", "print(42)"]).result(timeout=5)
    assert result == (0, "42\n", "")


# ---------------------------------------------------------------------------
# run_foreground_ignoring_signals
# ---------------------------------------------------------------------------


def test_run_foreground_ignoring_signals_ignores_a_signal_the_child_sends_the_parent(
    tmp_path: Path, default_sigint: None
) -> None:
    """A child that signals the parent mid-wait must not interrupt it; the handler restores.

    The child waits for the parent's ignore to actually be installed before
    signalling it -- ignoring begins only after the child is spawned, so
    signalling immediately on exec would race the parent's own startup.
    """
    script = tmp_path / "signal-parent.sh"
    script.write_text(
        "#!/bin/sh\n"
        + wait_for_signal_ignored_script(os.getpid(), signal.SIGINT)
        + f"kill -INT {os.getpid()}\nexit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | 0o111)

    returncode = run_foreground_ignoring_signals([str(script)])

    assert returncode == 0
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_run_foreground_ignoring_signals_restores_a_custom_previous_handler() -> None:
    def custom_handler(_signum: int, _frame: object) -> None:
        return None

    previous = signal.signal(signal.SIGINT, custom_handler)
    try:
        returncode = run_foreground_ignoring_signals(["true"])

        assert returncode == 0
        assert signal.getsignal(signal.SIGINT) is custom_handler
    finally:
        signal.signal(signal.SIGINT, previous)


def test_run_foreground_ignoring_signals_restores_sigint_when_interrupted_mid_install(
    monkeypatch: pytest.MonkeyPatch, default_sigint: None
) -> None:
    """A termination mid-install must not leave SIGINT ignored."""
    real_signal = signal.signal

    def interrupted_on_sigquit(number: int, handler: Any) -> Any:
        if number == signal.SIGQUIT and handler == signal.SIG_IGN:
            raise SystemExit(128 + signal.SIGTERM)
        return real_signal(number, handler)

    with monkeypatch.context() as patch:
        patch.setattr(process_mod.signal, "signal", interrupted_on_sigquit)
        with pytest.raises(SystemExit):
            run_foreground_ignoring_signals(["true"])
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_run_foreground_ignoring_signals_is_a_no_op_off_the_main_thread() -> None:
    """Off the main thread, signal handling is skipped; the command still runs."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        returncode = executor.submit(run_foreground_ignoring_signals, ["true"]).result(timeout=5)

    assert returncode == 0


def test_run_foreground_ignoring_signals_does_not_ignore_before_the_child_is_spawned(
    default_sigint: None,
) -> None:
    """SIG_IGN survives exec, so installing it before spawn would leave the child ignoring
    SIGINT/SIGQUIT too (the ignore must start only after spawn)."""
    previous_sigquit = signal.signal(signal.SIGQUIT, signal.SIG_DFL)
    try:
        returncode = run_foreground_ignoring_signals(
            [
                sys.executable,
                "-c",
                "import signal, sys\n"
                "sys.exit(signal.SIG_IGN in "
                "(signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGQUIT)))",
            ]
        )
        assert returncode == 0
    finally:
        signal.signal(signal.SIGQUIT, previous_sigquit)


def test_run_foreground_ignoring_signals_child_can_still_be_interrupted_by_sigint(
    default_sigint: None,
) -> None:
    """The child's own SIGINT disposition is unaffected by the parent's ignore."""
    returncode = run_foreground_ignoring_signals(["sh", "-c", "kill -INT $$"])

    assert returncode == -signal.SIGINT
