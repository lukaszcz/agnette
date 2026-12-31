"""Persistent JSONL RPC sessions for Pi."""

from __future__ import annotations

import codecs
import functools
import json
import os
import select
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Literal, Self, TypeVar, cast
from uuid import uuid4

from agnette.agent.session.cli_adapters import PiCliSessionBackend
from agnette.agent.session.protocol import (
    BackendSettings,
    PortableSession,
    SandboxFixture,
    SessionAgentError,
    SessionAgentFailureCause,
    SessionAskError,
    SessionAskRequest,
    SessionAskResponse,
    SessionBackend,
    SessionHostError,
    SessionOperation,
    SessionOperations,
    SessionStats,
)
from agnette.agent.spec import AgentPi
from agnette.agent.transport import (
    AgentCallInfo,
    AgentOutputCallback,
    AgentTransportFailureCause,
    stderr_tail,
    unreadable_output,
)
from agnette.core.cleanup import cleanup_on_failure, preserve_primary_error
from agnette.core.process import CapturedOutput, deferred_interrupts, stop_process
from agnette.core.signals import SignalWakeup, held_signals, signal_wakeup
from agnette.sandbox.backend import SANDBOX_PREPARATION_ERRORS
from agnette.sandbox.prepare import sandbox_run_for
from agnette.sandbox.profile import profile_name
from agnette.sandbox.request import PreparedSandboxCommand
from agnette.util.decimal import decimal_in_range, parse_json_decimal
from agnette.util.unicode import loads_exact_json

_RpcOperation = Literal[
    "prompt",
    "compact",
    "new_session",
    "clone",
    "set_session_name",
    "get_session_stats",
    "get_state",
]

_READ_SIZE = 65_536
_MAX_STDERR_BYTES = 16_384
_MAX_TEARDOWN_STDERR_READS = 16
_MAX_PROMPT_CHARS = 4_194_304
_NOTHING = memoryview(b"")
_CONTEXT_PERCENT_UNAVAILABLE = Decimal("0")
_T = TypeVar("_T")


@dataclass(slots=True)
class _BoundedText:
    """Keep only the diagnostic byte tail produced by one child stream.

    Bytes stay undecoded until an error needs them (:func:`_stderr`):
    decoding each incoming chunk on its own, as it arrives, would turn a
    multi-byte character split across two chunks into two replacement
    characters instead of the one character it actually is.
    """

    data: bytes = b""
    truncated: bool = False

    def append(self, chunk: bytes) -> None:
        data = self.data + chunk
        if len(data) > _MAX_STDERR_BYTES:
            self.truncated = True
        self.data = data[-_MAX_STDERR_BYTES:]

    def captured(self) -> CapturedOutput:
        """The retained tail as a capture: its head, never its tail, was cut."""
        return CapturedOutput(data=self.data, truncated=False, head_truncated=self.truncated)


@dataclass(slots=True)
class _RpcChild:
    """The process and non-blocking pipes for one Pi session.

    All pipe I/O runs on the calling thread (:func:`_pump`).  An output
    stream is ``None`` once it reached EOF or was closed.
    """

    process: subprocess.Popen[bytes]
    agent: AgentPi
    command: list[str]
    prepared: PreparedSandboxCommand | None = None
    stdout_stream: IO[bytes] | None = None
    stderr_stream: IO[bytes] | None = None
    stdout_buffer: bytearray = field(default_factory=bytearray)
    stderr: _BoundedText = field(default_factory=_BoundedText)
    stderr_decoder: codecs.IncrementalDecoder = field(
        default_factory=lambda: codecs.getincrementaldecoder("utf-8")("replace")
    )
    output_callback: AgentOutputCallback | None = None
    #: The record read last, which a protocol violation quotes.
    record: bytes = b""

    def close_stdout(self) -> None:
        self.stdout_stream, stream = None, self.stdout_stream
        _close(stream)

    def close_stderr(self) -> None:
        self.stderr_stream, stream = None, self.stderr_stream
        _close(stream)

    @property
    def stdin(self) -> IO[bytes]:
        """The command pipe, which :func:`_spawn` always opens."""
        return cast(IO[bytes], self.process.stdin)


class PiRpcSessionBackend(SandboxFixture):
    """Keep one Pi RPC process alive for the lifetime of a session backend.

    ``_child`` is ``None`` once the process was terminated: by ``close`` or
    after a transport failure.
    """

    def __init__(
        self,
        child: _RpcChild,
        settings: BackendSettings,
    ) -> None:
        super().__init__(settings)
        self._child: _RpcChild | None = child

    @classmethod
    def open(
        cls,
        agent: AgentPi,
        settings: BackendSettings,
        *,
        name: str = "",
    ) -> Self:
        """Start Pi in RPC mode using *agent*'s settings."""
        return cls._start(
            agent,
            agent.rpc_argv(name=name, permission_mode=settings.permission_mode),
            "open",
            settings,
        )

    @classmethod
    def _start(
        cls, agent: AgentPi, command: list[str], operation: str, settings: BackendSettings
    ) -> Self:
        """Keep startup cleanup armed until the backend takes ownership of the child."""
        startup = ExitStack()
        with cleanup_on_failure(startup.close, label="Pi RPC start"):
            return cls(_spawn(agent, command, operation, settings, startup), settings)

    @classmethod
    def _resume(
        cls, agent: AgentPi, settings: BackendSettings, session_id: str, operation: str
    ) -> Self:
        """Start Pi resuming *session_id* and verify that it did; a mismatch closes it."""
        backend = cls._start(
            agent,
            agent.rpc_argv(session_id=session_id, permission_mode=settings.permission_mode),
            operation,
            settings,
        )
        try:
            state, _ = backend._send("get_state", {})
            backend._parse_operation_response(
                state,
                "get_state",
                lambda state, operation: _resumed_session_id(state, operation, session_id),
            )
        except BaseException:
            backend.close()
            raise
        return backend

    continues_conversation = True

    @property
    def operations(self) -> SessionOperations:
        """Pi RPC implements every optional operation natively."""
        return SessionOperations(
            chat=self.chat,
            compact=self.compact,
            fork=self.fork,
            set_name=self.set_name,
            stats=self.stats,
        )

    def ask(self, request: SessionAskRequest) -> SessionAskResponse:
        """Send a prompt and collect its text deltas through the settled event."""
        started = time.monotonic()
        # Resolve the child before sending: a process that exits once the answer is
        # settled must not discard that answer, so report its state without requiring
        # it to still be alive here.
        child = self._live_child("prompt")
        try:
            _, text = self._send(
                "prompt",
                {"message": request.prompt},
                wait_for_settled=True,
                output_callback=request.output_callback,
            )
        finally:
            _finish_stderr_delivery(child)
        elapsed = time.monotonic() - started
        return SessionAskResponse(
            content="".join(text),
            metadata={"elapsed": elapsed},
            call_info=AgentCallInfo(
                argv=child.command.copy(),
                prompt_via_stdin=True,
                elapsed=elapsed,
                exit_code=child.process.poll(),
                sandboxed=child.prepared is not None,
                permission_mode=self._settings.permission_mode.value,
            ),
        )

    def chat(self, prompt: str) -> None:
        """Chat in Pi's terminal UI on this session, then resume the session here.

        Two processes cannot share a session, so this backend's process stops for the chat.
        A session that cannot be resumed afterwards is left terminated.
        """
        operation = SessionOperation.CHAT.value
        try:
            session_id = self._active_session_id()
            agent = self._live_child("get_state").agent
            self.close()

            def resume() -> None:
                self._child = self._resume(agent, self._settings, session_id, operation)._child

            with preserve_primary_error(resume, label="Pi RPC session resumption"):
                PiCliSessionBackend.attach(agent, session_id, self._settings).chat(prompt)
        except SessionHostError as error:
            raise SessionHostError(error.message, operation) from error

    def compact(self, instructions: str) -> None:
        """Request native Pi compaction, optionally with custom instructions."""
        payload: dict[str, object] = {}
        if instructions:
            payload["customInstructions"] = instructions
        self._send("compact", payload)

    def reset(self) -> None:
        """Start a fresh conversation within the persistent Pi process."""
        response, _ = self._send("new_session", {})
        self._parse_operation_response(response, "new_session", _require_not_cancelled)

    def portable(self) -> PortableSession:
        """Clone the active branch in a temporary process, keeping only the clone's session id.

        The parent's process is untouched and the snapshot holds no process: the process
        that uses it spawns its own Pi.
        """
        parent_id = self._active_session_id()
        agent = self._live_child("clone").agent
        temporary = self._resume(agent, self._settings, parent_id, SessionOperation.FORK.value)
        try:
            temporary._send_clone()
            clone_id = temporary._cloned_session_id(parent_id)
        finally:
            temporary.close()
        return _PortablePiRpc(agent, self._settings, clone_id)

    def fork(self) -> SessionBackend:
        """Clone the active branch into a second live backend, handing each process to one.

        Pi's ``fork`` command only accepts a previous user-message entry.  ``clone``
        is the RPC operation that snapshots the current active branch, regardless of
        whether its leaf is a user message or an assistant message.
        """
        parent_id = self._active_session_id()
        source = self._live_child("clone")
        replacement = self._resume(
            source.agent, self._settings, parent_id, SessionOperation.FORK.value
        )._live_child("clone")
        cloned = False
        try:
            self._send_clone()
            cloned = True
            self._cloned_session_id(parent_id)
        except BaseException:
            if cloned:
                # The source now owns the clone, so retain the independently opened
                # parent rather than leaving this backend pointed at the wrong session.
                self._child = replacement
                _terminate(source)
            else:
                _terminate(replacement)
            raise

        self._child = replacement
        return PiRpcSessionBackend(source, self._settings)

    def _active_session_id(self) -> str:
        state, _ = self._send("get_state", {})
        return self._parse_operation_response(state, "get_state", _required_session_id)

    def _send_clone(self) -> None:
        response, _ = self._send("clone", {})
        self._parse_operation_response(response, "clone", _require_not_cancelled)

    def _cloned_session_id(self, parent_id: str) -> str:
        """The id of the clone this process now runs, which must differ from the parent's."""
        state, _ = self._send("get_state", {})
        return self._parse_operation_response(
            state,
            "get_state",
            lambda state, operation: _forked_session_id(state, operation, parent_id),
        )

    def set_name(self, name: str) -> None:
        self._send("set_session_name", {"name": name})

    def stats(self) -> SessionStats:
        """Map Pi's session statistics payload into the backend-neutral shape."""
        response, _ = self._send("get_session_stats", {})
        return self._parse_operation_response(
            response, "get_session_stats", lambda payload, _operation: _stats_from_response(payload)
        )

    def close(self) -> None:
        """Terminate the child process; repeated closes are harmless.

        Retry only if the process or its pipes remain open after teardown.
        """
        child = self._child
        if child is not None:
            try:
                _terminate(child)
            except BaseException:
                if (
                    child.stdin.closed
                    and child.stdout_stream is None
                    and child.stderr_stream is None
                    and child.process.poll() is not None
                ):
                    self._child = None
                raise
            else:
                self._child = None

    def release_inherited(self) -> None:
        """Close this process's pipe copies of a process that another process owns.

        ``returncode`` is set so that ``Popen`` never polls, signals, waits on or warns
        about a pid this process does not own.
        """
        child = self._child
        if child is not None:
            child.process.returncode = 0
            _close_pipes(child)
            self._child = None

    def _write(
        self,
        child: _RpcChild,
        command: dict[str, object],
        operation: _RpcOperation,
        started: float,
    ) -> None:
        """Write one command, mapping every stdin failure to the session model."""
        try:
            _write_command(child, command, self._settings.idle_timeout)
        except KeyboardInterrupt:
            self.close()
            raise
        except _RpcIdleTimeout as exc:
            self.close()
            self._raise_transport_or_host(
                operation, "Pi did not read its input within the idle timeout", started, exc, child
            )
        except (BrokenPipeError, OSError) as exc:
            self.close()
            self._raise_transport_or_host(
                operation, "Pi closed its input before the operation completed", started, exc, child
            )

    def _send(
        self,
        operation: _RpcOperation,
        payload: dict[str, object],
        *,
        wait_for_settled: bool = False,
        output_callback: AgentOutputCallback | None = None,
    ) -> tuple[dict[str, object], list[str]]:
        child = self._live_child(operation)
        request_id = str(uuid4())
        command = {"id": request_id, "type": operation, **payload}
        started = time.monotonic()
        # Diagnostics produced while idle belong to the tail, not to this ask's echo.
        _drain_stderr(child)
        child.output_callback = output_callback
        self._write(child, command, operation, started)

        text: list[str] = []
        text_length = 0
        assistant_progress: list[str] = []
        tool_output_lengths: dict[str, str] = {}
        tool_names: dict[str, str] = {}
        response: dict[str, object] | None = None
        state_request_id: str | None = None
        streaming: bool | None = None
        settled = False
        terminal_error: str | None = None
        while response is None or (
            wait_for_settled and (streaming is None or (streaming and not settled))
        ):
            streaming_state: bool | None = None
            try:
                event = self._next_event(child)
                ui_cancellation = _extension_ui_cancellation(event)
                if ui_cancellation is not None:
                    _write_command(child, ui_cancellation, self._settings.idle_timeout)
                delta = _event_text_delta(event)
                authoritative_text = _event_assistant_text(event)
                if output_callback is not None:
                    _emit_pi_progress(
                        event,
                        delta=delta,
                        assistant_progress=assistant_progress,
                        tool_output_lengths=tool_output_lengths,
                        tool_names=tool_names,
                        callback=output_callback,
                    )
                if event["type"] == "response":
                    _validate_response(event)
                    if event.get("id") == state_request_id and event.get("command") == "get_state":
                        streaming_state = _response_streaming_state(event)
                failure = _terminal_prompt_failure(event) if wait_for_settled else None
            except KeyboardInterrupt:
                self.close()
                raise
            except (BrokenPipeError, OSError) as exc:
                self.close()
                self._raise_transport_or_host(
                    operation,
                    "Pi closed its input before the operation completed",
                    started,
                    exc,
                    child,
                )
            except _RpcIdleTimeout as exc:
                self.close()
                self._raise_transport_or_host(
                    operation, "Pi wrote no output within the idle timeout", started, exc, child
                )
            except _RpcProcessExited as exc:
                self.close()
                self._raise_transport_or_host(
                    operation, "Pi exited before the operation completed", started, exc, child
                )
            except _RpcProtocolError as exc:
                self.close()
                self._raise_transport_or_host(
                    operation, _violation(child, exc), started, exc, child
                )

            event_type = event["type"]
            if event_type == "response":
                event_id = cast(str, event["id"])
                event_command = cast(str, event["command"])
                if event_id == request_id and event_command == operation:
                    if event["success"] is not True:
                        message = cast(str, event["error"])
                        if operation == "prompt":
                            self._raise_ask_error("nonzero_exit", message, started, child)
                        raise SessionHostError(message, _operation_name(operation))
                    response = event
                    if wait_for_settled:
                        state_request_id = str(uuid4())
                        self._write(
                            child,
                            {"id": state_request_id, "type": "get_state"},
                            operation,
                            started,
                        )
                elif event_id == state_request_id and event_command == "get_state":
                    streaming = cast(bool, streaming_state)
                else:
                    self.close()
                    unexpected = _RpcProtocolError("Pi answered a request that was not sent")
                    self._raise_transport_or_host(
                        operation, _violation(child, unexpected), started, unexpected, child
                    )
            if wait_for_settled:
                if event.get("willRetry") is True:
                    text.clear()
                    text_length = 0
                    terminal_error = None
                    assistant_progress.clear()
                    tool_output_lengths.clear()
                    tool_names.clear()
                else:
                    if authoritative_text is not None:
                        text = [authoritative_text]
                        text_length = len(authoritative_text)
                    elif delta is not None:
                        text.append(delta)
                        text_length += len(delta)
                    if text_length > _MAX_PROMPT_CHARS:
                        self.close()
                        excess = _RpcProtocolError(
                            f"Pi's answer is longer than {_MAX_PROMPT_CHARS} characters, "
                            "the most a session on the Rpc transport accepts"
                        )
                        self._raise_transport_or_host(
                            operation, str(excess), started, excess, child
                        )
                    if failure is not None:
                        terminal_error = failure
                    elif authoritative_text is not None:
                        # A completed assistant message means Pi recovered from the failure.
                        terminal_error = None
                settled = settled or event_type == "agent_settled"
        _finish_stderr_delivery(child)
        if terminal_error is not None:
            self._raise_ask_error("nonzero_exit", terminal_error, started, child)
        return response, text

    def _parse_operation_response(
        self,
        response: dict[str, object],
        operation: _RpcOperation,
        parser: Callable[[dict[str, object], str], _T],
    ) -> _T:
        """Parse operation-specific data, killing a child that violates the protocol."""
        try:
            return parser(response, _operation_name(operation))
        except _RpcProtocolError as exc:
            message = _violation(cast(_RpcChild, self._child), exc)
            # A process that has already exited must not mask the violation that
            # was diagnosed.
            self.close()
            raise SessionHostError(message, _operation_name(operation)) from exc

    def _live_child(self, operation: _RpcOperation) -> _RpcChild:
        child = self._child
        if child is None:
            raise SessionHostError(
                "The Pi process of this session was stopped by an earlier failure; "
                "open a new session",
                _operation_name(operation),
            )
        if child.process.poll() is not None:
            self.close()
            raise SessionHostError(
                "The Pi process of this session has exited; open a new session",
                _operation_name(operation),
            )
        return child

    def _next_event(self, child: _RpcChild) -> dict[str, object]:
        line = self._next_line(child)
        try:
            decoded: object = loads_exact_json(line)
        except ValueError as exc:
            raise _RpcProtocolError("Pi printed a line that is not JSON") from exc
        if not isinstance(decoded, dict):
            raise _RpcProtocolError("Pi printed an event that is not an object")
        event = cast(dict[str, object], decoded)
        event_type = event.get("type")
        if not isinstance(event_type, str) or not event_type:
            raise _RpcProtocolError("Pi printed an event without a type")
        return event

    def _next_line(self, child: _RpcChild) -> str:
        """Read an uncapped LF-delimited record; Pi events can include images and transcripts.

        Pumps the child's pipes until a record is complete.  The idle deadline is
        fixed on entry: stderr traffic does not extend it.
        """
        deadline = (
            None
            if self._settings.idle_timeout is None
            else time.monotonic() + self._settings.idle_timeout
        )
        buffer = child.stdout_buffer
        if (newline := buffer.find(b"\n")) < 0:
            # Entered only to wait: most records are already buffered.
            with signal_wakeup() as wakeup:
                while (newline := buffer.find(b"\n")) < 0:
                    if child.stdout_stream is None:
                        raise _RpcProcessExited
                    _pump(child, deadline, _NOTHING, wakeup)
        line = bytes(buffer[:newline])
        del buffer[: newline + 1]
        if line.endswith(b"\r"):
            line = line[:-1]
        child.record = line
        if not line:
            raise _RpcProtocolError("Pi printed an empty line")
        try:
            return line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _RpcProtocolError("Pi printed a line that is not UTF-8") from exc

    def _raise_transport_or_host(
        self,
        operation: _RpcOperation,
        message: str,
        started: float,
        cause: BaseException,
        child: _RpcChild,
    ) -> None:
        if operation == "prompt":
            self._raise_ask_error(_transport_cause(cause), message, started, child)
        raise SessionHostError(_host_failure(child, message), _operation_name(operation))

    def _raise_ask_error(
        self,
        cause: AgentTransportFailureCause,
        message: str,
        started: float,
        child: _RpcChild,
    ) -> None:
        elapsed = time.monotonic() - started
        raise SessionAskError(
            cause=cause,
            exit_code=child.process.poll(),
            stderr_tail=stderr_tail(_stderr(child, message)),
            elapsed=elapsed,
            call_info=AgentCallInfo(
                argv=child.command.copy(),
                prompt_via_stdin=True,
                elapsed=elapsed,
                exit_code=child.process.poll(),
                sandboxed=child.prepared is not None,
                permission_mode=self._settings.permission_mode.value,
            ),
            detail=message,
        )


@dataclass(frozen=True, slots=True)
class _PortablePiRpc:
    """A cloned Pi session, identified by its id; no process is held until it is materialized."""

    agent: AgentPi
    settings: BackendSettings
    session_id: str

    def materialize(self) -> SessionBackend:
        """Spawn a Pi RPC process, owned by the calling process, resuming the cloned session."""
        return PiRpcSessionBackend._resume(self.agent, self.settings, self.session_id, "open")


class _RpcIdleTimeout(Exception):
    """The idle deadline passed before a complete event arrived or a command was written."""


class _RpcProcessExited(Exception):
    """Pi closed its stdout before completing the active request."""


class _RpcProtocolError(Exception):
    """Pi emitted data that does not satisfy its JSONL protocol."""


def _close(stream: IO[bytes] | None) -> None:
    """Close *stream* unless it is already gone."""
    if stream is not None:
        stream.close()


def _read_chunk(stream: IO[bytes]) -> bytes | None:
    """One non-blocking read: empty if nothing is pending, ``None`` at EOF."""
    try:
        chunk = os.read(stream.fileno(), _READ_SIZE)
    except BlockingIOError:
        return b""
    return chunk or None


def _read_stdout(child: _RpcChild, stream: IO[bytes]) -> None:
    """Move one chunk of stdout into the line buffer."""
    chunk = _read_chunk(stream)
    if chunk is None:
        child.close_stdout()
    else:
        child.stdout_buffer.extend(chunk)


def _read_stderr(child: _RpcChild, stream: IO[bytes]) -> str | None:
    """Move one chunk of stderr into the tail; its text to echo, ``None`` if none was pending."""
    chunk = _read_chunk(stream)
    if chunk is None:
        child.close_stderr()
        return None
    if not chunk:
        return None
    child.stderr.append(chunk)
    return child.stderr_decoder.decode(chunk)


def _echo_stderr(child: _RpcChild, text: str) -> None:
    """Echo *text* while an ask is active; never with signals held, as the echo can block."""
    callback = child.output_callback
    if callback is not None and text:
        try:
            callback("stderr", text)
        except OSError:
            pass


def _drain_stderr(child: _RpcChild, *, max_reads: int | None = None) -> None:
    """Capture and echo pending stderr without blocking on the pipe."""
    reads = 0
    while max_reads is None or reads < max_reads:
        if (stream := child.stderr_stream) is None or (text := _read_stderr(child, stream)) is None:
            return
        _echo_stderr(child, text)
        reads += 1


def _pump(
    child: _RpcChild, deadline: float | None, pending: memoryview, wakeup: SignalWakeup
) -> memoryview:
    """Service the child's pipes once, on the calling thread; return unwritten *pending*.

    Waits until stdout or stderr is readable or, while *pending* stdin data
    remains, stdin is writable, and handles only the ready pipes.  Reading
    output while writing keeps a child that blocks on a full output pipe from
    ever stalling its own stdin read.  Raises :class:`_RpcIdleTimeout` once
    *deadline* (monotonic, ``None`` for none) has passed.  A signal wakes the
    poll through *wakeup* (entered by the caller for its whole wait); a
    non-raising handler leaves the caller to pump again.
    """
    poller = select.poll()
    stdout, stderr = child.stdout_stream, child.stderr_stream
    stdin_fd = child.stdin.fileno() if pending else None
    descriptors = [
        (stream.fileno(), select.POLLIN) for stream in (stdout, stderr) if stream is not None
    ]
    if stdin_fd is not None:
        descriptors.append((stdin_fd, select.POLLOUT))
    for descriptor, events in descriptors:
        poller.register(descriptor, events)
    polled = wakeup.poll(poller, deadline)
    if polled is None:
        raise _RpcIdleTimeout
    ready = set(polled)
    # Any event, hangup and error included, is resolved by the read or write itself.
    if stderr is not None and stderr.fileno() in ready:
        text = _read_stderr(child, stderr)
        if text:
            # Before the other pipes: an interrupt of the echo leaves no write unaccounted for.
            wakeup.unheld(functools.partial(_echo_stderr, child, text))
    if stdout is not None and stdout.fileno() in ready:
        _read_stdout(child, stdout)
    if pending and stdin_fd in ready:
        try:
            pending = pending[os.write(stdin_fd, pending) :]
        except BlockingIOError:
            pass
    return pending


def _write_command(
    child: _RpcChild, command: dict[str, object], idle_timeout: float | None = None
) -> None:
    """Write one JSONL command, pumping the child's output until it is all accepted."""
    data = (
        json.dumps(command, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    deadline = None if idle_timeout is None else time.monotonic() + idle_timeout
    pending = memoryview(data)
    with signal_wakeup() as wakeup:
        while pending:
            pending = _pump(child, deadline, pending, wakeup)


def _start_failure(
    exc: Exception, operation: str, cause: SessionAgentFailureCause
) -> SessionAgentError:
    return SessionAgentError(f"Could not start the Pi session: {exc}", operation, cause)


def _spawn(
    agent: AgentPi,
    command: list[str],
    operation: str,
    settings: BackendSettings,
    startup: ExitStack,
) -> _RpcChild:
    """Start Pi under the caller's startup cleanup guard."""
    env = settings.env
    sandbox_run = sandbox_run_for(settings.sandbox, settings.get_sandbox_context)
    prepared: PreparedSandboxCommand | None = None
    argv = command
    if sandbox_run is not None:
        spec = sandbox_run.limits.for_command(profile_name(command[0]) if command else None)
        try:
            prepared = sandbox_run.context.prepare(command, spec, env=env)
        except SANDBOX_PREPARATION_ERRORS as exc:
            raise _start_failure(exc, operation, "sandbox_failure") from exc
        argv = prepared.argv
    started: list[_RpcChild] = []
    startup.callback(_abandon_start, started, prepared)
    # Deliver interrupts from Popen only after the startup guard can find the child.
    with deferred_interrupts():
        try:
            process: subprocess.Popen[bytes] = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
                bufsize=0,
                start_new_session=True,
                env=prepared.env if prepared is not None else env,
                cwd=prepared.cwd if prepared is not None else None,
            )
        except (OSError, ValueError) as exc:
            raise _start_failure(exc, operation, "spawn_failure") from exc
        stdout = cast(IO[bytes], process.stdout)
        stderr = cast(IO[bytes], process.stderr)
        started.append(
            _RpcChild(
                process,
                agent,
                argv,
                prepared=prepared,
                stdout_stream=stdout,
                stderr_stream=stderr,
            )
        )
    for pipe in (process.stdin, stdout, stderr):
        os.set_blocking(cast(IO[bytes], pipe).fileno(), False)
    return started[0]


def _abandon_start(started: list[_RpcChild], prepared: PreparedSandboxCommand | None) -> None:
    """Terminate the child of a failed start, if any; else release the prepared command."""
    if started:
        _terminate(started[0])
    elif prepared is not None:
        prepared.close()


def _close_pipes(child: _RpcChild) -> None:
    """Close all of *child*'s pipes, ignoring those already broken; signals are held."""
    with held_signals():
        for close in (child.stdin.close, child.close_stderr, child.close_stdout):
            with suppress(OSError):
                close()


def _terminate(child: _RpcChild) -> None:
    """Stop *child*'s process, then release its sandbox and pipes with signals held.

    The release runs even if the stop raises (e.g. a cleanup command whose binary is missing,
    or a second interrupt). Branch-free, so no monitoring callback can unwind it past the
    release.
    """
    try:
        _stop(child)
    finally:
        with held_signals():
            _release(child)


def _stop(child: _RpcChild) -> None:
    with suppress(OSError):
        child.stdin.close()
    prepared = child.prepared
    stop_process(
        child.process,
        isolate_process_group=True,
        interrupt_cleanup_cmd=prepared.interrupt_cleanup_cmd if prepared is not None else None,
        cwd=prepared.cwd if prepared is not None else None,
        env=prepared.env if prepared is not None else None,
    )


def _release(child: _RpcChild) -> None:
    """Release the stopped *child*'s sandbox and pipes, keeping its last diagnostics.

    They go to the tail only: an echo can block (a paused terminal), here with signals held.
    """
    child.output_callback = None
    try:
        if child.prepared is not None:
            child.prepared.close()
        if child.stderr_stream is not None:
            # Startup may have been interrupted before configuring the pipes.
            os.set_blocking(child.stderr_stream.fileno(), False)
        # A surviving writer can keep stderr readable indefinitely while signals are held.
        _drain_stderr(child, max_reads=_MAX_TEARDOWN_STDERR_READS)
    finally:
        _close_pipes(child)


def _validate_response(event: dict[str, object]) -> None:
    identifier = event.get("id")
    command = event.get("command")
    success = event.get("success")
    if not isinstance(identifier, str) or not identifier:
        raise _RpcProtocolError("Pi's response had no id")
    if not isinstance(command, str) or not command:
        raise _RpcProtocolError("Pi's response had no command")
    if not isinstance(success, bool):
        raise _RpcProtocolError("Pi's response had no boolean success")
    if success is False:
        error = event.get("error")
        if not isinstance(error, str) or not error:
            raise _RpcProtocolError("Pi's failure response had no error")


def _event_assistant_text(event: dict[str, object]) -> str | None:
    if event["type"] != "message_end":
        return None
    raw_message = event.get("message")
    if not isinstance(raw_message, dict):
        return None
    message = cast(dict[str, object], raw_message)
    if message.get("role") != "assistant":
        return None
    content = message.get("content")
    if not isinstance(content, list):
        raise _RpcProtocolError("Pi's assistant message had malformed content")
    text: list[str] = []
    for raw_block in content:
        if not isinstance(raw_block, dict):
            raise _RpcProtocolError("Pi's assistant message had a malformed content block")
        block = cast(dict[str, object], raw_block)
        if block.get("type") == "text":
            value = block.get("text")
            if not isinstance(value, str):
                raise _RpcProtocolError("Pi's assistant message text block was not text")
            text.append(value)
    return "".join(text)


def _response_streaming_state(response: dict[str, object]) -> bool:
    data = response.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("isStreaming"), bool):
        raise _RpcProtocolError("Pi returned malformed streaming state")
    return cast(bool, data["isStreaming"])


def _event_text_delta(event: dict[str, object]) -> str | None:
    if event["type"] != "message_update":
        return None
    update = event.get("assistantMessageEvent")
    if not isinstance(update, dict):
        raise _RpcProtocolError("Pi's message update had no assistant event")
    update_type = update.get("type")
    if not isinstance(update_type, str) or not update_type:
        raise _RpcProtocolError("Pi's message update had no assistant event type")
    if update_type != "text_delta":
        return None
    delta = update.get("delta")
    if not isinstance(delta, str):
        raise _RpcProtocolError("Pi's text delta was not text")
    return delta


def _finish_stderr_delivery(child: _RpcChild) -> None:
    """Deliver pending diagnostics before disabling the active ask callback."""
    _drain_stderr(child)
    child.output_callback = None


def _emit_pi_progress(
    event: dict[str, object],
    *,
    delta: str | None,
    assistant_progress: list[str],
    tool_output_lengths: dict[str, str],
    tool_names: dict[str, str],
    callback: AgentOutputCallback,
) -> None:
    """Echo Pi tool activity and assistant messages that invoke a tool."""
    event_type = event["type"]
    if event_type == "message_update" and delta is not None:
        assistant_progress.append(delta)
        return
    if event_type == "message_end":
        message = event.get("message")
        if isinstance(message, dict):
            typed_message = cast(dict[str, object], message)
        else:
            typed_message = None
        if typed_message is not None and typed_message.get("role") == "assistant":
            stop_reason = typed_message.get("stopReason")
            if stop_reason not in ("stop", "length", "error"):
                text = "".join(assistant_progress)
                if text:
                    callback("progress", text, event_type="message")
        assistant_progress.clear()
        return
    if event_type == "tool_execution_start":
        name = event.get("toolName")
        call_id = event.get("toolCallId")
        if isinstance(call_id, str) and isinstance(name, str):
            tool_names[call_id] = name
        if isinstance(name, str) and name:
            callback(
                "progress",
                f"[{name}]\n",
                event_type="tool_call",
                tool_name=name,
                tool_call_id=call_id if isinstance(call_id, str) else None,
            )
        return
    if event_type not in {"tool_execution_update", "tool_execution_end"}:
        return
    call_id = event.get("toolCallId")
    if not isinstance(call_id, str):
        return
    result = (
        event.get("partialResult") if event_type == "tool_execution_update" else event.get("result")
    )
    current = _rpc_result_text(result)
    previous = tool_output_lengths.get(call_id, "")
    added = current[len(previous) :] if current.startswith(previous) else current
    tool_output_lengths[call_id] = current
    if added:
        callback(
            "progress",
            added,
            event_type="tool_result",
            tool_name=tool_names.get(call_id),
            tool_call_id=call_id,
        )


def _rpc_result_text(value: object) -> str:
    """Extract readable text blocks from one Pi tool result."""
    if not isinstance(value, dict):
        return ""
    content = value.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        cast(str, item_value["text"])
        for item in content
        if isinstance(item, dict)
        for item_value in (cast(dict[str, object], item),)
        if item_value.get("type") == "text" and isinstance(item_value.get("text"), str)
    )


def _extension_ui_cancellation(event: dict[str, object]) -> dict[str, object] | None:
    """Cancel extension dialog requests that AgM cannot present to a user."""
    if event["type"] != "extension_ui_request":
        return None
    method = event.get("method")
    if method not in {"confirm", "select", "input", "editor"}:
        return None
    request_id = event.get("id")
    if not isinstance(request_id, str) or not request_id:
        raise _RpcProtocolError("Pi's extension UI request had no id")
    return {"type": "extension_ui_response", "id": request_id, "cancelled": True}


def _terminal_prompt_failure(event: dict[str, object]) -> str | None:
    event_type = event["type"]
    if event.get("willRetry") is True:
        return None
    if event_type == "auto_retry_end" and event.get("success") is False:
        return _event_error_message(event, "Pi's automatic retry failed")
    if event_type == "compaction_end" and event.get("willRetry") is not True:
        if event.get("result") is None and event.get("aborted") is False:
            return _event_error_message(event, "Pi's compaction failed")
    messages: object
    if event_type == "message_end":
        messages = [event.get("message")]
    elif event_type == "agent_end":
        messages = event.get("messages")
    else:
        return None
    if not isinstance(messages, list):
        raise _RpcProtocolError("Pi's terminal event had no messages")
    for message in messages:
        if not isinstance(message, dict):
            raise _RpcProtocolError("Pi's terminal event had a malformed message")
        stop_reason = message.get("stopReason")
        if stop_reason in {"error", "aborted"}:
            return _event_error_message(
                message, f"Pi ended the turn with stop reason '{stop_reason}' and no error message"
            )
    return None


def _event_error_message(event: dict[str, object], fallback: str) -> str:
    for key in ("errorMessage", "finalError", "error"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return fallback


def _session_id(response: dict[str, object]) -> str | None:
    data = response.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get("sessionId")
    if isinstance(value, str) and value:
        return value
    return None


def _required_session_id(response: dict[str, object], operation: str) -> str:
    session_id = _session_id(response)
    if session_id is None:
        raise _RpcProtocolError("Pi did not report a session id")
    return session_id


def _resumed_session_id(response: dict[str, object], operation: str, expected_id: str) -> str:
    session_id = _required_session_id(response, operation)
    if session_id != expected_id:
        raise _RpcProtocolError("Pi did not resume the requested session")
    return session_id


def _forked_session_id(response: dict[str, object], operation: str, parent_id: str) -> str:
    session_id = _required_session_id(response, operation)
    if session_id == parent_id:
        raise _RpcProtocolError("Pi clone did not create an independent session")
    return session_id


def _require_not_cancelled(response: dict[str, object], operation: str) -> None:
    data = response.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("cancelled"), bool):
        raise _RpcProtocolError("Pi returned malformed cancellation state")
    if data["cancelled"] is True:
        raise SessionHostError("Pi or one of its extensions cancelled the operation", operation)


def _stats_from_response(response: dict[str, object]) -> SessionStats:
    data = response.get("data")
    if not isinstance(data, dict):
        raise _malformed_stats()
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        raise _malformed_stats()
    input_tokens = tokens.get("input")
    output_tokens = tokens.get("output")
    if (
        type(input_tokens) is not int
        or type(output_tokens) is not int
        or input_tokens < 0
        or output_tokens < 0
    ):
        raise _malformed_stats()
    cost = _bounded_decimal(data.get("cost"))
    if cost is None or cost < 0:
        raise _malformed_stats()
    context_usage = data.get("contextUsage")
    context_percent: Decimal
    if context_usage is None:
        context_percent = _CONTEXT_PERCENT_UNAVAILABLE
    elif isinstance(context_usage, dict):
        percent = context_usage.get("percent")
        if percent is None:
            context_percent = _CONTEXT_PERCENT_UNAVAILABLE
        else:
            parsed_percent = _bounded_decimal(percent)
            if parsed_percent is None or parsed_percent < 0 or parsed_percent > 100:
                raise _malformed_stats()
            context_percent = parsed_percent
    else:
        raise _malformed_stats()
    return SessionStats(input_tokens, output_tokens, cost, context_percent)


def _bounded_decimal(value: object) -> Decimal | None:
    """Parse *value* into a decimal within the pinned AgL range, or ``None``.

    Malformed, non-finite, and out-of-range values are all treated alike by
    the caller: as malformed session stats, since a runtime ``DecimalValue``
    built from them must stay within the same range as any other.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return None
    try:
        decimal = parse_json_decimal(str(value))
    except ValueError:
        return None
    return decimal if decimal_in_range(decimal) else None


def _malformed_stats() -> _RpcProtocolError:
    return _RpcProtocolError("Pi returned malformed session statistics")


def _operation_name(operation: _RpcOperation) -> str:
    return {
        "prompt": SessionOperation.ASK.value,
        "compact": SessionOperation.COMPACT.value,
        "new_session": "reset",
        "clone": SessionOperation.FORK.value,
        "set_session_name": SessionOperation.SET_NAME.value,
        "get_session_stats": SessionOperation.STATS.value,
        "get_state": SessionOperation.FORK.value,
    }[operation]


def _transport_cause(error: BaseException) -> AgentTransportFailureCause:
    if isinstance(error, _RpcIdleTimeout):
        return "timeout"
    if isinstance(error, _RpcProtocolError):
        return "protocol_failure"
    return "nonzero_exit"


def _violation(child: _RpcChild, error: _RpcProtocolError) -> str:
    """Word a protocol violation with the record that shows it."""
    return unreadable_output("pi", str(error), child.record.decode("utf-8", "backslashreplace"))


def _host_failure(child: _RpcChild, message: str) -> str:
    """*message*, then the tail of what Pi wrote to stderr before the failure, if anything."""
    text, note = child.stderr.captured().text_or_note("stderr")
    tail = stderr_tail(text) or note
    return f"{message}\n{tail}" if tail else message


def _stderr(child: _RpcChild, fallback: str) -> str:
    text, note = child.stderr.captured().text_or_note("stderr")
    if not text:
        return f"{fallback}; {note}" if note else fallback
    return text
