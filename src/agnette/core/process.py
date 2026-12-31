"""Process execution helpers."""

from __future__ import annotations

import codecs
import contextlib
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile
from types import FrameType
from typing import IO, NoReturn, TextIO, cast

from agnette.core import dry_run
from agnette.core.cleanup import cleanup_on_failure
from agnette.core.fs import os_error_reason, os_error_text
from agnette.core.signals import held_signals, start_signal_free


def _write_stream(stream: TextIO, data: str) -> None:
    if data:
        stream.write(data)
        stream.flush()


def spawn_error_message(cmd: Sequence[str], error: OSError | ValueError) -> str:
    """Say why *cmd* could not be started: an absent program, or the OS's own reason.

    A ``ValueError`` is ``subprocess``'s rejection of a malformed argument.
    """

    program = cmd[0]
    if not isinstance(error, OSError):
        return f"cannot run {program}: {error}"
    filename: object = error.filename
    # ``os.exec*`` names no file; ``subprocess`` names the program or the failing path.
    if filename is not None and filename != program:
        # The failing path is not the program: typically the working directory.
        return f"cannot run {program}: {os_error_text(error)}"
    if isinstance(error, FileNotFoundError) and "/" not in program:
        return f"{program} is not installed or not in PATH"
    return f"cannot run {program}: {os_error_reason(error)}"


def shell_exit_status(returncode: int) -> int:
    """The status a shell gives a command that ended with *returncode*: 128+N for signal N."""

    return returncode if returncode >= 0 else 128 - returncode


def spawn_failure_status(error: OSError) -> int:
    """The status a shell gives a command that *error* kept from starting: 127 or 126."""

    return 127 if isinstance(error, FileNotFoundError) else 126


def exit_for_spawn_error(cmd: Sequence[str], error: OSError) -> NoReturn:
    """Report that *cmd* could not be started and exit with status 1."""

    print(f"error: {spawn_error_message(cmd, error)}", file=sys.stderr)
    raise SystemExit(1) from error


def command_failure_message(cmd: list[str], returncode: int, *, cwd: Path | None = None) -> str:
    """Name a failed command, its working directory, and how it ended."""

    outcome = (
        f"was terminated by signal {-returncode}"
        if returncode < 0
        else f"failed with exit status {returncode}"
    )
    return f"command {outcome}: {dry_run.format_command_with_cwd(cmd, cwd=cwd)}"


def exit_for_command_failure(
    cmd: list[str],
    returncode: int,
    *,
    cwd: Path | None = None,
    stdout: str = "",
    stderr: str = "",
) -> NoReturn:
    """Forward captured output, name the failed *cmd*, and exit with *returncode*.

    The command's own diagnostics come first; the closing line, kept on a line of its
    own, says which command they belong to.
    """

    _write_stream(sys.stdout, stdout)
    _write_stream(sys.stderr, stderr if stderr.endswith("\n") or not stderr else f"{stderr}\n")
    print(f"error: {command_failure_message(cmd, returncode, cwd=cwd)}", file=sys.stderr)
    raise SystemExit(returncode)


# By when the waits for ending subprocesses must be over (``time.monotonic``), if bounded.
_stop_deadline: float | None = None


def end_subprocesses_by(deadline: float | None) -> None:
    """Bound how long this process waits for the subprocesses it ends.

    A process that is itself killed after a grace period would otherwise leave behind those it
    is still waiting for. The waits of :func:`stop_process` and its relatives end by *deadline*
    (``time.monotonic`` seconds), after which they kill at once, but for the brief run of a
    cleanup command; ``None`` lifts the bound.
    ``Popen.wait`` may still linger briefly as a ``KeyboardInterrupt`` leaves it.
    """
    global _stop_deadline
    _stop_deadline = deadline


def _stop_wait(seconds: float) -> float:
    """How long to wait for an ending subprocess, *seconds* unless the bound is nearer."""
    if _stop_deadline is None:
        return seconds
    return max(0.0, min(seconds, _stop_deadline - time.monotonic()))


def terminate_process(process: subprocess.Popen[bytes]) -> None:
    """Terminate *process*, escalating to SIGKILL if it does not exit promptly.

    If the wait is interrupted, SIGKILL and reap the child before propagating the interrupt.
    """
    if process.poll() is not None:
        return

    try:
        process.terminate()
    except ProcessLookupError:
        return

    with cleanup_on_failure(partial(_kill_and_reap_process, process), label="process kill"):
        try:
            process.wait(timeout=_stop_wait(1))
        except subprocess.TimeoutExpired:
            _kill_and_reap_process(process)


def _kill_and_reap_process(process: subprocess.Popen[bytes]) -> None:
    with held_signals():
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        process.wait()


def kill_group(pgid: int, number: int = signal.SIGKILL) -> bool:
    """Send *number* to process group *pgid*; whether the group still existed."""
    try:
        os.killpg(pgid, number)
    except ProcessLookupError:
        return False
    return True


# ``prctl`` options setting and reading whether a process adopts orphaned descendants (Linux).
_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37
# How long killed processes may take to be gone.
_DESCENDANT_KILL_WAIT = 1.0


@contextlib.contextmanager
def killing_descendants() -> Iterator[None]:
    """On leaving, kill and reap every child of this process and all they started.

    Those in process groups or sessions of their own, and orphaned ones, are included: for the
    block, this process adopts its orphaned descendants. Signals with handlers wait until the
    killing is done. Only on Linux is anything killed. Meant for a process whose children are
    all started inside the block.
    """
    adopted = _adopt_orphans(True)
    try:
        yield
    finally:
        try:
            with held_signals():
                _kill_children()
        finally:
            _adopt_orphans(adopted)


def _adopt_orphans(adopt: bool) -> bool:
    """Set whether this process adopts its orphaned descendants; return whether it did."""
    import ctypes

    adopted = ctypes.c_int()
    with contextlib.suppress(AttributeError):
        libc = ctypes.CDLL(None, use_errno=True)
        for option, value in (
            (_PR_GET_CHILD_SUBREAPER, ctypes.byref(adopted)),
            (_PR_SET_CHILD_SUBREAPER, int(adopt)),
        ):
            if cast(int, libc.prctl(option, value, 0, 0, 0)) == -1:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
    return bool(adopted.value)


def _own_children() -> list[int]:
    """Return the ids of this process's children, the unreaped included, as ``/proc`` has them."""
    own = os.getpid()
    children: list[int] = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            # The parent follows the state, after the parenthesised command name.
            if int(stat.read_bytes().rpartition(b")")[2].split()[1]) == own:
                children.append(int(stat.parent.name))
    return children


def _kill_children() -> None:
    """SIGKILL and reap this process's children, bounding retries after the first scan."""
    children = _own_children()
    deadline = time.monotonic() + _DESCENDANT_KILL_WAIT
    while children:
        for pid in children:
            # Another user's. No id is reused before its process is reaped, here.
            with contextlib.suppress(PermissionError):
                os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.005)
        children = _own_children()


def kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """Tear down *process* and every other member of its process group.

    If interrupted, SIGKILL the group and reap the child before propagating the interrupt.
    """
    with cleanup_on_failure(
        partial(_kill_group_and_reap_child, process), label="process group kill"
    ):
        _terminate_process_group(process)


def _kill_group_and_reap_child(process: subprocess.Popen[bytes]) -> None:
    with held_signals():
        kill_group(process.pid)
        process.wait()


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Give the group a chance to exit on SIGTERM before escalating to SIGKILL."""
    group = process.pid
    if not kill_group(group, signal.SIGTERM):
        return

    if process.poll() is not None:
        # The main process already exited, but other members of its process
        # group may still be alive.  Give them a brief moment to tear down
        # after the SIGTERM we just sent, then SIGKILL any stragglers.
        _wait_for_process_group_exit(group, grace=_stop_wait(0.2))
        kill_group(group)
        return

    try:
        process.wait(timeout=_stop_wait(1))
    except subprocess.TimeoutExpired:
        _kill_group_and_reap_child(process)
        return

    # The main process exited promptly.  Give remaining group members a
    # brief moment to exit as well, then SIGKILL any stragglers.
    _wait_for_process_group_exit(group, grace=_stop_wait(0.2))
    kill_group(group)


def _wait_for_process_group_exit(pgid: int, *, grace: float) -> None:
    """Poll until the process group no longer exists or *grace* seconds elapse."""
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return  # group is gone — nothing left to clean up
        time.sleep(0.01)


_Handler = Callable[[int, FrameType | None], object] | signal.Handlers


@contextlib.contextmanager
def _signals_handled_by(signals: tuple[int, ...], handler: _Handler) -> Iterator[None]:
    """Install *handler* for *signals* inside the block, restoring the previous ones after.

    A no-op off the main thread: ``signal.signal`` only works there, and
    process-wide disposition is never a non-main thread's to change.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous: dict[int, _Handler | int | None] = {}
    try:
        for number in signals:
            previous[number] = signal.signal(number, handler)
        yield
    finally:
        for number, restored in previous.items():
            signal.signal(number, restored)


def _terminating_signals_handled_by(
    handler: Callable[[int, FrameType | None], NoReturn],
) -> AbstractContextManager[None]:
    """Install *handler* for SIGTERM and SIGHUP inside the block."""
    return _signals_handled_by((signal.SIGTERM, signal.SIGHUP), handler)


class TerminationInterrupt(KeyboardInterrupt):
    """SIGTERM or SIGHUP delivered as an interrupt."""


class TerminationExit(SystemExit):
    """SIGTERM or SIGHUP delivered as an exit with the signal's status."""


# A termination signal, which nothing may absorb; unlike Ctrl-C and a requested exit.
TERMINATIONS = (TerminationInterrupt, TerminationExit)


def _raise_interrupt(_signum: int, _frame: FrameType | None) -> NoReturn:
    raise TerminationInterrupt


def _raise_exit(signum: int, _frame: FrameType | None) -> NoReturn:
    raise TerminationExit(128 + signum)


def terminating_signals_raise_interrupt(
    signals: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGHUP),
) -> AbstractContextManager[None]:
    """Deliver the selected termination signals as ``KeyboardInterrupt`` inside the block.

    Under the default disposition a termination signal tears the interpreter
    down without unwinding, so cleanup that lives in ``except`` handlers never
    runs.  That is exactly how a nested AgM dies: the outer process cleans up
    by signalling the process group of the runner it spawned, and the inner
    ``agm run`` in that group owns a transient systemd scope that only its
    cleanup command removes.  Raising instead routes the signal through the
    same teardown as Ctrl-C, so the scope goes away with its children rather
    than outliving them both.
    """
    return _signals_handled_by(signals, _raise_interrupt)


def terminating_signals_exit() -> AbstractContextManager[None]:
    """Deliver SIGTERM and SIGHUP as ``SystemExit(128 + signum)`` inside the block.

    Unwinds like :func:`terminating_signals_raise_interrupt`, so ``finally``
    cleanup runs, but is not mistaken for Ctrl-C by a host that treats
    ``KeyboardInterrupt`` as "cancel this step" (the REPL).
    """
    return _terminating_signals_handled_by(_raise_exit)


# What a cleanup command gets even when the bound on stopping subprocesses has passed: it must
# still be issued, as nothing else reaches what it stops.
_MIN_CLEANUP_WAIT = 0.2


def _run_cleanup_command(
    cmd: list[str] | None,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Run the cleanup command *cmd* silently in *cwd* under *env*; ``None`` runs nothing.

    Its output is discarded and its exit status ignored. It is bounded to one second, or less
    under :func:`end_subprocesses_by`, but at least ``_MIN_CLEANUP_WAIT``: a timeout prints a
    warning to stderr and returns, so the caller's stop always follows.
    """
    if cmd is None:
        return

    try:
        subprocess.run(
            cmd,
            cwd=cwd,
            env=os.environ if env is None else env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=max(_MIN_CLEANUP_WAIT, _stop_wait(1)),
        )
    except subprocess.TimeoutExpired:
        # A failed stderr write must not mask the original interruption.
        with contextlib.suppress(OSError):
            _write_stream(
                sys.stderr,
                "warning: stopping the rest of an interrupted command timed out, so some of its "
                f"processes may still run; to stop them: {dry_run.format_command(cmd)}\n",
            )


def stop_process(
    process: subprocess.Popen[bytes],
    *,
    isolate_process_group: bool,
    interrupt_cleanup_cmd: list[str] | None,
    cwd: Path | None,
    env: dict[str, str] | None,
) -> None:
    """Run *interrupt_cleanup_cmd* (if any), then kill or terminate *process*.

    Shared by every internal stop path and by a long-lived child a caller
    owns directly (e.g. a persistent RPC session), so cleanup-command
    semantics never diverge between them.
    """
    try:
        _run_cleanup_command(interrupt_cleanup_cmd, cwd=cwd, env=env)
    finally:
        if isolate_process_group:
            kill_process_group(process)
        else:
            terminate_process(process)


def _read_pipe_chunks(
    stream: IO[bytes],
    *,
    name: str,
    output_queue: queue.Queue[tuple[str, bytes | None]],
) -> None:
    try:
        while True:
            chunk = os.read(stream.fileno(), 4096)
            if not chunk:
                return
            output_queue.put((name, chunk))
    finally:
        stream.close()
        output_queue.put((name, None))


def _read_file_chunks(
    stream: IO[bytes],
    process: subprocess.Popen[bytes],
    *,
    output_queue: queue.Queue[tuple[str, bytes | None]],
) -> None:
    """Tail captured stdout without sharing the child's file position."""
    offset = 0
    try:
        while True:
            exited = process.poll() is not None
            chunk = os.pread(stream.fileno(), 65_536, offset)
            if chunk:
                offset += len(chunk)
                output_queue.put(("stdout", chunk))
            elif exited:
                return
            else:
                time.sleep(0.01)
    finally:
        stream.close()
        output_queue.put(("stdout", None))


def _drain_process_streams(
    process: subprocess.Popen[bytes],
    readers: list[threading.Thread],
    stream_queue: queue.Queue[tuple[str, bytes | None]],
    *,
    stdout_callback: Callable[[str], None] | None,
    stderr_callback: Callable[[str], None] | None,
    idle_timeout: float | None,
    isolate_process_group: bool,
    interrupt_cleanup_cmd: list[str] | None,
    cwd: Path | None,
    env: dict[str, str] | None,
) -> tuple[bytes, bytes, bool, frozenset[str]]:
    """Drain streams and return raw bytes, timeout state, and streams that reached EOF.

    Captured bytes are decoded once by the caller, never here. A callback stream still
    gets a per-chunk incremental decoder (lenient, display-only) so it can stream text
    as it arrives; it is created only when that stream has a callback.

    When *idle_timeout* fires the process is killed and ``timed_out=True`` is returned.
    The enclosing process lifetime cleans up exceptions and joins the readers.
    """
    stream_data: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    completed_streams: set[str] = set()
    timed_out = False

    # A streaming callback is the only consumer of decoded text here, so only
    # a stream that has one gets a decoder.
    streamed = {
        name: callback
        for name, callback in (("stdout", stdout_callback), ("stderr", stderr_callback))
        if callback is not None
    }
    decoders = {name: codecs.getincrementaldecoder("utf-8")(errors="replace") for name in streamed}
    active_readers = len(readers)
    last_chunk_time = time.monotonic()
    while active_readers > 0:
        try:
            if idle_timeout is not None:
                remaining = idle_timeout - (time.monotonic() - last_chunk_time)
                stream_name, chunk = stream_queue.get(timeout=max(0.0, remaining))
            else:
                stream_name, chunk = stream_queue.get()
        except queue.Empty:
            # Idle timeout: no output received within the deadline.
            stop_process(
                process,
                isolate_process_group=isolate_process_group,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                cwd=cwd,
                env=env,
            )
            timed_out = True
            break
        if chunk is None:
            active_readers -= 1
            completed_streams.add(stream_name)
            continue

        last_chunk_time = time.monotonic()
        stream_data[stream_name].extend(chunk)
        callback = streamed.get(stream_name)
        if callback is not None:
            text = decoders[stream_name].decode(chunk)
            if text:
                callback(text)

    if timed_out or idle_timeout is None:
        process.wait()
    else:
        remaining = max(0.0, idle_timeout - (time.monotonic() - last_chunk_time))
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            stop_process(
                process,
                isolate_process_group=isolate_process_group,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                cwd=cwd,
                env=env,
            )
            timed_out = True

    for stream_name, decoder in decoders.items():
        text = decoder.decode(b"", final=True)
        if text:
            streamed[stream_name](text)

    return (
        bytes(stream_data["stdout"]),
        bytes(stream_data["stderr"]),
        timed_out,
        frozenset(completed_streams),
    )


@contextlib.contextmanager
def deferred_interrupts() -> Iterator[None]:
    """Deliver Python termination handlers after the block, e.g. once a child has its owner.

    Hold signals only while swapping handlers, not across Popen: children inherit
    the signal mask, but caught handlers reset on exec.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[tuple[int, FrameType | None]] = []
    handlers: dict[int, Callable[[int, FrameType | None], object]] = {
        number: handler
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        if callable(handler := signal.getsignal(number))
    }

    def defer(number: int, frame: FrameType | None) -> None:
        pending.append((number, frame))

    try:
        with held_signals():
            for number in handlers:
                signal.signal(number, defer)
        yield
    finally:
        with held_signals():
            for number, handler in handlers.items():
                signal.signal(number, handler)
        for pending_number, frame in pending:
            handlers[pending_number](pending_number, frame)


def _start_process_with_readers(
    cmd: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str] | None,
    capture_output: bool,
    stdout_callback: Callable[[str], None] | None,
    stderr_callback: Callable[[str], None] | None,
    isolate_process_group: bool,
    stdin_text: str | None,
    interrupt_cleanup_cmd: list[str] | None = None,
    stdout_to_file: bool = False,
) -> tuple[
    subprocess.Popen[bytes],
    list[threading.Thread],
    queue.Queue[tuple[str, bytes | None]],
    threading.Thread | None,
]:
    """Spawn the process and start output-reader threads.

    Return ``(process, readers, queue, stdin_writer)`` where ``readers`` contains
    only the stdout/stderr reader threads (each posts to *queue*).
    ``stdin_writer`` is a separate thread that writes *stdin_text* to the process
    stdin pipe — it does NOT post to *queue* and must be joined separately after
    draining.  It is ``None`` when *stdin_text* is ``None``."""
    need_stdout_pipe = capture_output or stdout_callback is not None
    need_stderr_pipe = capture_output or stderr_callback is not None

    stdin_pipe = subprocess.PIPE if stdin_text is not None else None

    process: subprocess.Popen[bytes] | None = None
    stdin_writer: threading.Thread | None = None
    readers: list[threading.Thread] = []
    stdout_file: IO[bytes] | None = None
    try:
        if stdout_to_file:
            stdout_file = TemporaryFile()
        stdout_target: IO[bytes] | int | None = stdout_file
        if stdout_target is None and need_stdout_pipe:
            stdout_target = subprocess.PIPE
        # core.env imports this module, so it cannot import resolve_env here without a cycle
        process = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=os.environ if env is None else env,
            stdout=stdout_target,
            stderr=subprocess.PIPE if need_stderr_pipe else None,
            stdin=stdin_pipe,
            text=False,
            start_new_session=isolate_process_group,
        )

        stream_queue: queue.Queue[tuple[str, bytes | None]] = queue.Queue()

        # The workers take no signal: one landing on a worker would leave the main thread
        # blocked in wait()/get() until its handler next gets to run.
        if stdin_text is not None and process.stdin is not None:
            stdin_pipe_ref = process.stdin

            def _write_stdin(data: bytes, pipe: IO[bytes]) -> None:
                try:
                    with pipe:
                        pipe.write(data)
                except BrokenPipeError:
                    # Child exited before reading all stdin — normal outcome, not an error.
                    pass

            stdin_writer = threading.Thread(
                target=_write_stdin,
                args=(stdin_text.encode(), stdin_pipe_ref),
                daemon=True,
            )
            start_signal_free(stdin_writer)

        stdout_stream = stdout_file if stdout_file is not None else process.stdout
        if stdout_stream is not None:
            reader = threading.Thread(
                target=partial(_read_file_chunks, stdout_stream, process, output_queue=stream_queue)
                if stdout_file is not None
                else partial(
                    _read_pipe_chunks,
                    stdout_stream,
                    name="stdout",
                    output_queue=stream_queue,
                ),
                daemon=True,
            )
            start_signal_free(reader)
            readers.append(reader)

        if process.stderr is not None:
            reader = threading.Thread(
                target=partial(
                    _read_pipe_chunks,
                    process.stderr,
                    name="stderr",
                    output_queue=stream_queue,
                ),
                daemon=True,
            )
            start_signal_free(reader)
            readers.append(reader)

        return process, readers, stream_queue, stdin_writer
    except BaseException:
        if process is not None:
            stop_process(
                process,
                isolate_process_group=isolate_process_group,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                cwd=cwd,
                env=env,
            )
            for reader in readers:
                reader.join()
            if stdin_writer is not None and stdin_writer.ident is not None:
                stdin_writer.join()
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
        if stdout_file is not None:
            stdout_file.close()
        raise


@contextlib.contextmanager
def _running_process(
    cmd: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str] | None,
    capture_output: bool,
    stdout_callback: Callable[[str], None] | None,
    stderr_callback: Callable[[str], None] | None,
    isolate_process_group: bool,
    stdin_text: str | None,
    interrupt_cleanup_cmd: list[str] | None,
    stdout_to_file: bool = False,
) -> Iterator[
    tuple[subprocess.Popen[bytes], list[threading.Thread], queue.Queue[tuple[str, bytes | None]]]
]:
    process: subprocess.Popen[bytes] | None = None
    readers: list[threading.Thread] = []
    stdin_writer: threading.Thread | None = None
    try:
        with deferred_interrupts():
            process, readers, stream_queue, stdin_writer = _start_process_with_readers(
                cmd,
                cwd=cwd,
                env=env,
                capture_output=capture_output,
                stdout_callback=stdout_callback,
                stderr_callback=stderr_callback,
                isolate_process_group=isolate_process_group,
                stdin_text=stdin_text,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                stdout_to_file=stdout_to_file,
            )
        yield process, readers, stream_queue
    except BaseException:
        if process is not None:
            stop_process(
                process,
                isolate_process_group=isolate_process_group,
                interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                cwd=cwd,
                env=env,
            )
        raise
    finally:
        for reader in readers:
            reader.join()
        if stdin_writer is not None:
            stdin_writer.join()


def run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    interrupt_cleanup_cmd: list[str] | None = None,
    isolate_process_group: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command inheriting stdio and clean it up on interrupt."""

    # A registered cleanup command releases something this process owns but
    # does not contain, so a termination signal must not be allowed to skip it.
    # Preserve each existing handler independently, including its exit status.
    unhandled = tuple(
        number
        for number in (signal.SIGTERM, signal.SIGHUP)
        if interrupt_cleanup_cmd is not None and signal.getsignal(number) == signal.SIG_DFL
    )
    guard = terminating_signals_raise_interrupt(unhandled)
    with (
        guard,
        _running_process(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=False,
            stdout_callback=None,
            stderr_callback=None,
            isolate_process_group=isolate_process_group,
            stdin_text=None,
            interrupt_cleanup_cmd=interrupt_cleanup_cmd,
        ) as (process, _readers, _queue),
    ):
        process.wait()
    return subprocess.CompletedProcess(cmd, process.returncode, None, None)


def run_foreground(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    interrupt_cleanup_cmd: list[str] | None = None,
    isolate_process_group: bool = False,
) -> int:
    """Run a command inheriting stdio."""

    result = run_subprocess(
        cmd,
        cwd=cwd,
        env=env,
        interrupt_cleanup_cmd=interrupt_cleanup_cmd,
        isolate_process_group=isolate_process_group,
    )
    return result.returncode


_IGNORED_WHILE_WAITING = (signal.SIGINT, signal.SIGQUIT)


def run_foreground_ignoring_signals(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    interrupt_cleanup_cmd: list[str] | None = None,
) -> int:
    """Run a command inheriting stdio; this process ignores SIGINT/SIGQUIT while waiting.

    Git's editor behavior: Ctrl-C reaches the child but cannot end this run. The
    ignore starts only after spawn, since SIG_IGN would survive the child's exec;
    an interrupt before then stops the child via ``_running_process``.
    """
    with (
        _running_process(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=False,
            stdout_callback=None,
            stderr_callback=None,
            isolate_process_group=False,
            stdin_text=None,
            interrupt_cleanup_cmd=interrupt_cleanup_cmd,
        ) as (process, _readers, _queue),
        _signals_handled_by(_IGNORED_WHILE_WAITING, signal.SIG_IGN),
    ):
        return process.wait()


def run_capture(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a command and capture stdout/stderr.

    Spawn errors re-raise the original exception object with all attributes intact:
    - ``OSError`` subclasses (``FileNotFoundError``, ``PermissionError``,
      ``OSError(ENOEXEC)``, etc.) are re-raised with ``errno``/``filename`` intact.
    - ``ValueError`` (e.g. ``'embedded null byte'`` from ``subprocess.Popen``) is
      re-raised as-is.
    ``run_capture_result`` discards spawn exceptions and returns a
    structured :class:`ProcessCaptureResult` instead.
    """
    result, spawn_exc = _run_capture_result_impl(cmd, cwd=cwd, env=env, isolate_process_group=False)
    if spawn_exc is not None:
        raise spawn_exc
    rc = result.returncode if result.returncode is not None else 1
    return rc, _decode_lenient(result.stdout.data), _decode_lenient(result.stderr.data)


def _decode_lenient(data: bytes) -> str:
    """Decode *data* as UTF-8, replacing invalid bytes with U+FFFD."""
    return data.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class CapturedOutput:
    """One captured stream: raw bytes, decoded once, only when the text is needed."""

    data: bytes
    truncated: bool  # capture ended before this stream reached EOF; see text()
    head_truncated: bool = False  # earlier bytes of this stream were dropped; see text()
    _text: str | None = field(default=None, init=False, compare=False, repr=False)

    def text(self) -> str:
        """Strict UTF-8; raises ``UnicodeDecodeError`` (``.start`` = byte offset).

        A cut stream drops what the cut orphaned, at either end: an incomplete
        trailing sequence (an idle-timeout kill can halve a character the
        process never finished writing) and, when earlier bytes were dropped,
        the leading continuation bytes whose lead byte went with them. Bytes
        that are actually invalid still raise, at their offset within the
        retained bytes.
        """
        cached = self._text
        if cached is None:
            cached = self._decode()
            object.__setattr__(self, "_text", cached)
        return cached

    def _decode(self) -> str:
        data = self.data
        if self.head_truncated:
            start = 0
            while start < len(data) and 0x80 <= data[start] <= 0xBF:
                start += 1
            data = data[start:]
        if not self.truncated:
            return data.decode("utf-8")
        # A non-final incremental decode buffers a valid-but-incomplete trailing
        # sequence instead of raising, and we simply drop it by discarding the
        # decoder. Bytes that are invalid outright still raise immediately.
        return codecs.getincrementaldecoder("utf-8")().decode(data, False)

    def display(self) -> str:
        """``backslashreplace`` rendering for traces and diagnostics only."""
        return self.data.decode("utf-8", errors="backslashreplace")

    def text_or_note(self, label: str) -> tuple[str, str | None]:
        """Decode strictly, or return ``("", note)`` locating the first invalid byte.

        The single rule every caller that must keep going applies to an
        undecodable stream: the text is dropped rather than escaped -- an
        escaped rendering would be text the process never wrote -- and *label*
        names the stream in a note the caller folds into its own error.
        """
        try:
            return self.text(), None
        except UnicodeDecodeError as exc:
            return "", f"{label} is not valid UTF-8 at byte {exc.start}"


@dataclass(frozen=True, slots=True)
class ProcessCaptureResult:
    """Structured result of a captured subprocess run.

    Semantics:
    - ``spawn_error`` is set (non-``None``) if and only if the process could not be
      started (any ``OSError`` at the spawn boundary — ``FileNotFoundError``,
      ``PermissionError``, ``OSError(ENOEXEC)``, etc.); in that case ``returncode``
      is ``None`` and both streams are empty.
    - ``timed_out`` is ``True`` when the idle timeout fired; ``returncode`` then
      reflects the kill exit code (nonzero).
    - In all normal-completion cases ``spawn_error`` is ``None``, ``timed_out`` is
      ``False``, and ``returncode`` is the process exit code.
    """

    returncode: int | None
    stdout: CapturedOutput
    stderr: CapturedOutput
    elapsed: float
    timed_out: bool
    spawn_error: str | None


def _run_capture_result_impl(
    cmd: list[str],
    *,
    isolate_process_group: bool,
    idle_timeout: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    interrupt_cleanup_cmd: list[str] | None = None,
    stdout_callback: Callable[[str], None] | None = None,
    stderr_callback: Callable[[str], None] | None = None,
    stdout_to_file: bool = False,
) -> tuple[ProcessCaptureResult, OSError | ValueError | None]:
    """Internal implementation of ``run_capture_result``.

    Returns ``(result, original_spawn_exc)`` so that ``run_capture`` can
    re-raise the *original* exception intact:
    - For ``OSError`` (``FileNotFoundError``, ``PermissionError``, ``OSError(ENOEXEC)``
      etc.) the original object is returned so callers get faithful exception types
      with ``errno``/``filename`` intact.
    - For ``ValueError`` (e.g. ``'embedded null byte'`` from ``subprocess.Popen``
      before the child is launched) the original object is also returned so
      ``run_capture`` can re-raise it, restoring the original exception semantics.
    ``run_capture_result`` discards the exception object and returns only the result.
    """
    start = time.monotonic()

    with contextlib.ExitStack() as stack:
        try:
            process, readers, stream_queue = stack.enter_context(
                _running_process(
                    cmd,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    stdout_callback=stdout_callback,
                    stderr_callback=stderr_callback,
                    stdout_to_file=stdout_to_file,
                    isolate_process_group=isolate_process_group,
                    stdin_text=stdin_text,
                    interrupt_cleanup_cmd=interrupt_cleanup_cmd,
                )
            )
        except OSError as exc:
            # Catches FileNotFoundError (ENOENT), PermissionError (EACCES),
            # and all other OS-level spawn failures including ENOEXEC, ENOTDIR, etc.
            elapsed = time.monotonic() - start
            return (
                ProcessCaptureResult(
                    returncode=None,
                    stdout=CapturedOutput(data=b"", truncated=False),
                    stderr=CapturedOutput(data=b"", truncated=False),
                    elapsed=elapsed,
                    timed_out=False,
                    spawn_error=spawn_error_message(cmd, exc),
                ),
                exc,
            )
        except ValueError as exc:
            # ``subprocess.Popen`` raises a plain ``ValueError`` (no ``errno``)
            # before the child is launched for malformed arguments — most notably
            # ``ValueError('embedded null byte')`` when an argv element contains a
            # NUL.  Map it to the same spawn-failure result as the OS-level spawn
            # errors. The original exception object is returned so ``run_capture``
            # can re-raise it, preserving original exception semantics for all
            # callers.
            elapsed = time.monotonic() - start
            return (
                ProcessCaptureResult(
                    returncode=None,
                    stdout=CapturedOutput(data=b"", truncated=False),
                    stderr=CapturedOutput(data=b"", truncated=False),
                    elapsed=elapsed,
                    timed_out=False,
                    spawn_error=spawn_error_message(cmd, exc),
                ),
                exc,
            )

        stdout_bytes, stderr_bytes, timed_out, completed_streams = _drain_process_streams(
            process,
            readers,
            stream_queue,
            stdout_callback=stdout_callback,
            stderr_callback=stderr_callback,
            idle_timeout=idle_timeout,
            isolate_process_group=isolate_process_group,
            interrupt_cleanup_cmd=interrupt_cleanup_cmd,
            cwd=cwd,
            env=env,
        )

        elapsed = time.monotonic() - start
        return (
            ProcessCaptureResult(
                returncode=process.returncode,
                stdout=CapturedOutput(
                    data=stdout_bytes, truncated=timed_out and "stdout" not in completed_streams
                ),
                stderr=CapturedOutput(
                    data=stderr_bytes, truncated=timed_out and "stderr" not in completed_streams
                ),
                elapsed=elapsed,
                timed_out=timed_out,
                spawn_error=None,
            ),
            None,
        )


def run_capture_result(
    cmd: list[str],
    *,
    idle_timeout: float | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    interrupt_cleanup_cmd: list[str] | None = None,
    stdout_callback: Callable[[str], None] | None = None,
    stderr_callback: Callable[[str], None] | None = None,
    stdout_to_file: bool = False,
) -> ProcessCaptureResult:
    """Run *cmd* and return a :class:`ProcessCaptureResult`.

    Unlike :func:`run_capture` this function **never** prints to stderr and
    **never** raises :exc:`SystemExit`.  All outcomes — spawn failure,
    nonzero exit, and idle-timeout — are represented in the returned
    :class:`ProcessCaptureResult`.

    *idle_timeout* (seconds) kills the child's process group when no output
    arrives for that long. *stdout_callback*/*stderr_callback* stream decoded text.

    *stdout_to_file* tails an anonymous temporary file instead of a pipe,
    preventing pipe backpressure from failing a child's nonblocking writes.
    """
    result, _ = _run_capture_result_impl(
        cmd,
        idle_timeout=idle_timeout,
        cwd=cwd,
        env=env,
        stdin_text=stdin_text,
        isolate_process_group=True,
        interrupt_cleanup_cmd=interrupt_cleanup_cmd,
        stdout_callback=stdout_callback,
        stderr_callback=stderr_callback,
        stdout_to_file=stdout_to_file,
    )
    return result


def capture_or_exit(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """:func:`run_capture` for a CLI command: a command that cannot start exits with an error."""

    try:
        return run_capture(cmd, cwd=cwd, env=env)
    except OSError as error:
        exit_for_spawn_error(cmd, error)


def foreground_or_exit(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """:func:`run_foreground` for a CLI command: a command that cannot start exits with an error."""

    try:
        return run_foreground(cmd, cwd=cwd, env=env)
    except OSError as error:
        exit_for_spawn_error(cmd, error)


def run_foreground_unless_dry_run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """Run a command inheriting stdio, or print it and return 0 in dry-run mode."""

    if dry_run.enabled():
        dry_run.print_command(cmd, cwd=cwd)
        return 0
    return run_foreground(cmd, cwd=cwd, env=env)


def require_success(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Run a command in the foreground; exit, naming it, if it fails or cannot start.

    In dry-run mode the command is printed instead.
    """

    if dry_run.enabled():
        dry_run.print_command(cmd, cwd=cwd)
        return
    returncode = foreground_or_exit(cmd, cwd=cwd, env=env)
    if returncode != 0:
        exit_for_command_failure(cmd, returncode, cwd=cwd)


def require_capture(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run a command and return its stdout; exit, naming it, if it fails or cannot start."""

    returncode, stdout, stderr = capture_or_exit(cmd, cwd=cwd, env=env)
    if returncode != 0:
        exit_for_command_failure(cmd, returncode, cwd=cwd, stdout=stdout, stderr=stderr)
    return stdout
