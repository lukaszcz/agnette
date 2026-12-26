"""Protocol validation and resource-boundary tests for Pi RPC sessions."""

from __future__ import annotations

import io
import itertools
import os
import resource
import signal
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import IO, cast
from unittest import mock

import pytest

from agnette.agent.session import rpc
from agnette.agent.session.protocol import (
    BackendSettings,
    SessionAskError,
    SessionAskRequest,
    SessionHostError,
)
from agnette.agent.spec import AgentPi
from agnette.agent.transport import AgentOutputPhase
from agnette.sandbox.request import SandboxLimits
from tests._agl_helpers import (
    session_sandbox_context,
    unavailable_sandbox_context,
    write_sandbox_home,
)
from tests._proc_helpers import open_fd_count
from tests._rpc_helpers import RpcStub, assert_alive, assert_exited, open_backend
from tests._signal_helpers import before_each_poll, signal_handler, trip_signal_off_thread
from tests._timeouts import DEADLOCK_TIMEOUT, fail_if_slow

_PI = AgentPi(provider="provider", model="model", thinking="think")

#: Fake children are given process groups above this floor so the autouse
#: fixture below can recognize — and never actually signal — them.
_FAKE_PROCESS_GROUP_FLOOR = 1 << 30
_fake_process_groups = itertools.count(_FAKE_PROCESS_GROUP_FLOOR)


@pytest.fixture(autouse=True)
def killed_groups(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the teardown of fake children instead of signalling a real group."""
    killed: list[int] = []
    send_signal = os.killpg

    def killpg(group: int, sig: int) -> None:
        if group < _FAKE_PROCESS_GROUP_FLOOR:
            send_signal(group, sig)
            return
        killed.append(group)
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", killpg)
    return killed


def _child(process: object) -> rpc._RpcChild:
    """Build an ``_RpcChild`` around a fake *process* with a plausible argv.

    ``kill_process_group`` always targets ``process.pid`` now (the dead
    ``pgid`` override was removed), so every fake process is stamped
    unconditionally with a synthetic, always-above-
    ``_FAKE_PROCESS_GROUP_FLOOR`` id here -- unique per call, overwriting any
    pid the fake already carries -- so the ``killed_groups`` fixture always
    recognizes and intercepts it instead of a real ``os.killpg`` ever
    reaching a real process group. A bare ``object()`` (used only by tests
    that never reach termination) is left untouched: it rejects arbitrary
    attributes.
    """
    popen = cast(subprocess.Popen[bytes], process)
    try:
        popen.pid = next(_fake_process_groups)
    except AttributeError:
        pass
    return rpc._RpcChild(popen, _PI, ["pi", "--mode", "rpc"])


def _reap_child_after_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """Close the exit race deterministically: settle each send, then reap the child."""
    send = rpc.PiRpcSessionBackend._send

    def send_then_await_exit(
        self: rpc.PiRpcSessionBackend,
        operation: rpc._RpcOperation,
        payload: dict[str, object],
        *,
        wait_for_settled: bool = False,
        output_callback: rpc.AgentOutputCallback | None = None,
    ) -> tuple[dict[str, object], list[str]]:
        result = send(
            self,
            operation,
            payload,
            wait_for_settled=wait_for_settled,
            output_callback=output_callback,
        )
        child = self._child
        assert child is not None
        child.process.wait(timeout=DEADLOCK_TIMEOUT)
        return result

    monkeypatch.setattr(rpc.PiRpcSessionBackend, "_send", send_then_await_exit)


_PROMPT_ACK = {"id": "$id", "type": "response", "command": "prompt", "success": True}
_STATE_ACK = {"id": "$id", "type": "response", "command": "get_state", "success": True}


def _prompt(*events: object) -> dict[str, object]:
    return {"prompt": list(events)}


def _assistant_end(**message: object) -> dict[str, object]:
    return {"type": "message_end", "message": {"role": "assistant", **message}}


@pytest.mark.parametrize(
    "actions",
    [
        _prompt({"raw": "not json"}),
        _prompt({"raw": "[]"}),
        _prompt({"raw": "{}"}),
        _prompt({"raw": ""}),
        _prompt({"raw": "\r"}),
        _prompt({"raw": "\udcff"}),
        _prompt({"raw": '{"type":"response","id":1,"command":"prompt","success":true}'}),
        _prompt({"raw": '{"type":"response","id":"","command":"prompt","success":true}'}),
        _prompt({"raw": '{"type":"response","id":"$id","command":"","success":true}'}),
        _prompt({"raw": '{"type":"response","id":"$id","command":"prompt","success":"true"}'}),
        _prompt({"raw": '{"type":"response","id":"$id","command":"prompt","success":false}'}),
        _prompt(
            {
                "raw": (
                    '{"type":"message_update","assistantMessageEvent":'
                    '{"type":"text_delta","delta":1}}'
                )
            }
        ),
        _prompt({"raw": '{"type":"message_update"}'}),
        _prompt({"type": "message_update", "assistantMessageEvent": {}}),
        _prompt(
            {"raw": '{"type":"response","id":"$id","command":"prompt","success":true,"x":NaN}'}
        ),
        _prompt(
            {
                "raw": (
                    '{"type":"response","id":"$id","command":"prompt","success":true,'
                    '"x":1e99999999999999999999}'
                )
            }
        ),
        _prompt(
            {"raw": '{"type":"response","id":"$id","id":"again","command":"prompt","success":true}'}
        ),
        _prompt(
            {
                "raw": (
                    '{"type":"message_update","assistantMessageEvent":'
                    '{"type":"text_delta","delta":"\\ud800"}}'
                )
            }
        ),
        _prompt({"type": "extension_ui_request", "method": "confirm"}),
        _prompt({"type": "message_end", "message": None}),
        _prompt(_assistant_end(content=None)),
        _prompt(_assistant_end(content=[None])),
        _prompt(_assistant_end(content=[{"type": "text", "text": None}])),
        _prompt(_PROMPT_ACK, {"type": "agent_end", "messages": None}),
        _prompt(_PROMPT_ACK, {"type": "agent_end", "messages": [None]}),
        {"get_state": [{**_STATE_ACK, "data": {"sessionId": "root"}}]},
    ],
)
def test_malformed_protocol_records_kill_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: dict[str, object]
) -> None:
    stub = RpcStub(tmp_path, monkeypatch, actions)
    backend = open_backend()
    output: list[str] = []

    with pytest.raises(SessionAskError) as raised:
        backend.ask(
            SessionAskRequest("hello", output_callback=lambda _p, text, **_m: output.append(text))
        )

    assert raised.value.cause == "protocol_failure"
    assert output == []
    assert_exited(stub.pids()[0])
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


@pytest.mark.parametrize(
    ("event", "reported"),
    [
        (
            {"type": "message_end", "message": {"stopReason": "error", "errorMessage": "failed"}},
            "failed",
        ),
        ({"type": "auto_retry_end", "success": False, "finalError": "failed"}, "failed"),
        ({"type": "compaction_end", "result": None, "aborted": False}, None),
        ({"type": "agent_end", "messages": [{"stopReason": "aborted"}]}, None),
    ],
)
def test_post_ack_terminal_failure_is_not_reported_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, object], reported: str | None
) -> None:
    RpcStub(tmp_path, monkeypatch, _prompt(_PROMPT_ACK, event, {"type": "agent_settled"}))
    backend = open_backend()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    assert raised.value.cause == "nonzero_exit"
    if reported is not None:
        assert raised.value.stderr_tail == reported
    backend.compact("")
    backend.close()


def test_events_without_a_reply_or_progress_leave_both_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            {"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta"}},
            {"type": "extension_ui_request", "id": "notice", "method": "notify"},
            {"type": "message_end", "message": {"role": "user", "content": []}},
            _assistant_end(stopReason="toolUse", content=[]),
            {"type": "tool_execution_start"},
            {"type": "tool_execution_update", "partialResult": {"content": []}},
            {"type": "tool_execution_update", "toolCallId": "empty", "partialResult": None},
            {"type": "tool_execution_end", "toolCallId": "empty", "result": {"content": None}},
            {"type": "compaction_end", "result": "kept"},
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "a"},
            },
            _assistant_end(stopReason="stop", content=[{"type": "text", "text": "answer"}]),
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()
    output: list[str] = []

    response = backend.ask(
        SessionAskRequest("hello", output_callback=lambda _p, text, **_m: output.append(text))
    )

    assert (response.content, output) == ("answer", [])
    assert backend.ask(SessionAskRequest("again")).content == "answer"
    backend.close()


def test_a_closed_echo_channel_does_not_fail_the_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            {"stderr": "diagnostic\n"},
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "a"},
            },
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()

    def closed_channel(_phase: str, _text: str, **_metadata: object) -> None:
        raise BrokenPipeError

    assert backend.ask(SessionAskRequest("hello", output_callback=closed_channel)).content == "a"
    backend.close()


def test_a_non_executable_pi_is_a_session_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    stub.disable()

    with pytest.raises(SessionHostError) as raised:
        open_backend(env=stub.only_on_path())

    assert raised.value.operation == "open"


def test_retry_discards_failed_attempt_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "stale"},
                },
                {"type": "auto_retry_start", "willRetry": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "new"},
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "new"
    backend.close()


def test_message_end_output_replaces_streaming_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "original"},
                },
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "hidden"},
                            {"type": "text", "text": "replacement"},
                            {"type": "text", "text": " output"},
                        ],
                    },
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "replacement output"
    backend.close()


@pytest.mark.parametrize("stop_reason", ["aborted", "error"])
def test_failed_turn_is_superseded_by_a_later_successful_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_reason: str
) -> None:
    failed = {"role": "assistant", "content": [], "stopReason": stop_reason}
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            {"type": "message_end", "message": failed},
            {"type": "agent_end", "messages": [failed]},
            {"type": "message_end", "message": {"role": "user", "content": []}},
            _assistant_end(stopReason="stop", content=[{"type": "text", "text": "resumed"}]),
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()
    assert backend.ask(SessionAskRequest("hello")).content == "resumed"
    backend.close()


def test_user_message_does_not_supersede_a_failed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            _assistant_end(stopReason="aborted", content=[]),
            {"type": "message_end", "message": {"role": "user", "content": []}},
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    assert raised.value.cause == "nonzero_exit"
    backend.close()


def test_retrying_terminal_error_is_cleared_by_eventual_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {"type": "message_end", "message": {"stopReason": "error"}},
                {"type": "compaction_end", "result": None, "aborted": False, "willRetry": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "recovered"},
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()
    assert backend.ask(SessionAskRequest("hello")).content == "recovered"
    backend.close()


def test_protocol_error_is_retained_alongside_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch, _prompt({"stderr": "Pi diagnostic\n"}, {"raw": "[]"}))
    backend = open_backend()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    assert raised.value.cause == "protocol_failure"
    assert "Pi diagnostic" in raised.value.stderr_tail
    backend.close()


@pytest.mark.parametrize("event_type", ["message_end", "tool_execution_end", "agent_end"])
def test_large_valid_events_preserve_the_reply_and_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_type: str
) -> None:
    large = "x" * (2 * 1_048_576)
    reply = large if event_type == "message_end" else "answer"
    message: dict[str, object] = {
        "role": "assistant",
        "stopReason": "stop",
        "content": [{"type": "text", "text": reply}],
    }
    tool_content = [
        {"type": "text", "text": "tool output"},
        {"type": "image", "data": large, "mimeType": "image/png"},
    ]
    event: dict[str, object]
    if event_type == "message_end":
        event = {"type": event_type, "message": message}
    elif event_type == "tool_execution_end":
        event = {
            "type": event_type,
            "toolCallId": "large-tool",
            "result": {"content": tool_content},
            "isError": False,
        }
    else:
        event = {
            "type": event_type,
            "messages": [{"role": "toolResult", "content": tool_content}],
            "willRetry": False,
        }
    events = [
        {"id": "$id", "type": "response", "command": "prompt", "success": True},
        event,
    ]
    if event_type != "message_end":
        events.append({"type": "message_end", "message": message})
    events.append({"type": "agent_settled"})
    RpcStub(tmp_path, monkeypatch, {"prompt": events})
    backend = open_backend(timeout=DEADLOCK_TIMEOUT)
    output: list[tuple[str, str]] = []

    def callback(phase: AgentOutputPhase, text: str, **_metadata: object) -> None:
        output.append((phase, text))

    try:
        assert backend.ask(SessionAskRequest("hello", output_callback=callback)).content == reply
        assert output == (
            [("progress", "tool output")] if event_type == "tool_execution_end" else []
        )
        backend.compact("")
        assert backend.stats().input_tokens == 11
    finally:
        backend.close()


def test_stderr_keeps_a_bounded_tail_of_undecoded_bytes() -> None:
    """Bytes stay undecoded until read: a character split across chunks stays one character."""
    tail = rpc._BoundedText()
    tail.append("café".encode()[:-1])
    tail.append("café".encode()[-1:])
    assert tail.captured().text_or_note("stderr") == ("café", None)
    assert not tail.captured().head_truncated

    tail.append(b"x" * rpc._MAX_STDERR_BYTES)
    assert tail.captured().data == b"x" * rpc._MAX_STDERR_BYTES
    assert tail.captured().head_truncated


def test_sandboxed_spawn_follows_the_process_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A sandboxed Pi RPC child starts in the process's current directory
    (e.g. after `os::chdir`), not the directory the sandbox context was built in.
    """
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: "/usr/bin/tool")
    home = tmp_path / "home"
    write_sandbox_home(home)
    moved = tmp_path / "moved"
    moved.mkdir()
    monkeypatch.chdir(moved)
    spawned: dict[str, object] = {}

    def fake_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        spawned.update(kwargs)
        raise OSError("stop")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(SessionHostError):
        rpc.PiRpcSessionBackend.open(
            AgentPi("", "", ""),
            BackendSettings(
                get_sandbox_context=session_sandbox_context(home), env={}, sandbox=SandboxLimits()
            ),
        )
    assert spawned["cwd"] == Path.cwd()


def test_sandboxed_spawn_with_removed_working_directory_is_a_session_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: "/usr/bin/tool")
    home = tmp_path / "home"
    write_sandbox_home(home)
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(SessionHostError):
        rpc.PiRpcSessionBackend.open(
            AgentPi("", "", ""),
            BackendSettings(
                get_sandbox_context=session_sandbox_context(home), env={}, sandbox=SandboxLimits()
            ),
        )


class _Pipe:
    """A real non-blocking pipe whose read end is a child's stream."""

    def __init__(self) -> None:
        read_fd, self.write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        self.stream = os.fdopen(read_fd, "rb", buffering=0)

    def write(self, data: bytes) -> None:
        os.write(self.write_fd, data)

    def close_writer(self) -> None:
        """Close the write end once; an fd number may be reused after it is closed."""
        if self.write_fd >= 0:
            os.close(self.write_fd)
            self.write_fd = -1

    def close(self) -> None:
        self.stream.close()
        self.close_writer()


class _Idle:
    stdin = cast(io.BufferedWriter, io.BytesIO())

    def poll(self) -> None:
        return None


@pytest.fixture
def stderr_pipe() -> Iterator[_Pipe]:
    pipe = _Pipe()
    yield pipe
    pipe.close()


@pytest.fixture
def stdout_pipe() -> Iterator[_Pipe]:
    pipe = _Pipe()
    yield pipe
    pipe.close()


def _settings(idle_timeout: float | None = None) -> BackendSettings:
    return BackendSettings(
        idle_timeout=idle_timeout, get_sandbox_context=unavailable_sandbox_context, env={}
    )


def test_next_line_times_out_without_data(stdout_pipe: _Pipe, stderr_pipe: _Pipe) -> None:
    child = _child(_Idle())
    child.stdout_stream = stdout_pipe.stream
    child.stderr_stream = stderr_pipe.stream
    backend = rpc.PiRpcSessionBackend(child, _settings(idle_timeout=0.01))

    with pytest.raises(rpc._RpcIdleTimeout):
        backend._next_line(child)
    backend._settings = replace(backend._settings, idle_timeout=0)
    with pytest.raises(rpc._RpcIdleTimeout):
        backend._next_line(child)


def _waiting_backend(stdout_pipe: _Pipe, stderr_pipe: _Pipe) -> rpc.PiRpcSessionBackend:
    child = _child(_Idle())
    child.stdout_stream = stdout_pipe.stream
    child.stderr_stream = stderr_pipe.stream
    return rpc.PiRpcSessionBackend(child, _settings(idle_timeout=None))


def test_a_signal_that_did_not_interrupt_the_poll_still_wakes_a_pump_without_deadline(
    stdout_pipe: _Pipe, stderr_pipe: _Pipe
) -> None:
    backend = _waiting_backend(stdout_pipe, stderr_pipe)
    seen: list[int] = []

    def before(call: int) -> None:
        # The first poll starts with a signal tripped but the system call not interrupted.
        if call == 0:
            trip_signal_off_thread(signal.SIGUSR1)
        else:
            stdout_pipe.write(b'{"a":1}\n')

    with (
        signal_handler(signal.SIGUSR1, lambda number, frame: seen.append(number)),
        before_each_poll(before),
        fail_if_slow("the pump slept through a signal", seconds=10),
    ):
        line = backend._next_line(backend._child)

    assert (line, seen) == ('{"a":1}', [signal.SIGUSR1])


def test_a_raising_signal_handler_interrupts_a_pump_and_leaves_no_wakeup_behind(
    stdout_pipe: _Pipe, stderr_pipe: _Pipe
) -> None:
    backend = _waiting_backend(stdout_pipe, stderr_pipe)

    def interrupt(number: int, frame: object) -> None:
        raise KeyboardInterrupt

    fds = open_fd_count()
    with (
        signal_handler(signal.SIGUSR1, interrupt),
        before_each_poll(lambda call: trip_signal_off_thread(signal.SIGUSR1)),
        fail_if_slow("the pump slept through a signal", seconds=10),
        pytest.raises(KeyboardInterrupt),
    ):
        backend._next_line(backend._child)

    assert signal.set_wakeup_fd(-1) == -1
    assert open_fd_count() == fds


def test_finish_stderr_delivery_drains_pending_pipe_bytes(stderr_pipe: _Pipe) -> None:
    child = _child(object())
    child.stderr_stream = stderr_pipe.stream
    output: list[tuple[str, str]] = []
    child.output_callback = lambda phase, text, **_metadata: output.append((phase, text))
    stderr_pipe.write(b"pending diagnostic")

    rpc._finish_stderr_delivery(child)

    assert output == [("stderr", "pending diagnostic")]
    assert child.stderr.data == b"pending diagnostic"
    assert child.output_callback is None
    assert child.stderr_stream is stderr_pipe.stream


def test_finish_stderr_delivery_does_not_block_on_an_open_empty_pipe(stderr_pipe: _Pipe) -> None:
    child = _child(object())
    child.stderr_stream = stderr_pipe.stream
    child.output_callback = lambda _phase, _text, **_metadata: None

    rpc._finish_stderr_delivery(child)

    assert child.output_callback is None
    assert child.stderr.data == b""


def test_stderr_eof_closes_the_stream(stderr_pipe: _Pipe) -> None:
    child = _child(object())
    child.stderr_stream = stderr_pipe.stream
    stderr_pipe.write(b"last words")
    stderr_pipe.close_writer()

    rpc._finish_stderr_delivery(child)

    assert child.stderr.data == b"last words"
    assert child.stderr_stream is None
    assert stderr_pipe.stream.closed


def test_finish_stderr_delivery_handles_missing_or_closed_streams() -> None:
    for stream in (None, io.BytesIO()):
        child = _child(object())
        child.stderr_stream = stream
        child.output_callback = lambda _phase, _text, **_metadata: None

        rpc._finish_stderr_delivery(child)

        assert child.output_callback is None
        assert child.stderr_stream is None


def test_terminate_delivers_pending_interrupt_even_if_stderr_keeps_refilling(
    stdout_pipe: _Pipe, stderr_pipe: _Pipe, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = mock.Mock(stdin=io.BytesIO())
    process.poll.return_value = 0
    child = _child(process)
    child.stdout_stream = stdout_pipe.stream
    child.stderr_stream = stderr_pipe.stream
    stderr_pipe.write(b"diagnostic")
    read_chunk = rpc._read_chunk
    reads = 0

    def read_and_refill(stream: IO[bytes]) -> bytes | None:
        nonlocal reads
        reads += 1
        if reads == 1:
            signal.raise_signal(signal.SIGINT)
        if reads > 128:
            pytest.fail("teardown kept draining a continuously readable pipe")
        data = read_chunk(stream)
        stderr_pipe.write(b"diagnostic")  # Simulate a surviving writer without a race.
        return data

    closed_on_interrupt: list[bool] = []
    with signal_handler(
        signal.SIGINT,
        lambda _number, _frame: closed_on_interrupt.append(
            stdout_pipe.stream.closed and stderr_pipe.stream.closed
        ),
    ):
        monkeypatch.setattr(rpc, "_read_chunk", read_and_refill)
        rpc._terminate(child)

    assert closed_on_interrupt == [True]


@pytest.mark.parametrize(
    "actions",
    [
        {"prompt": [{"id": "wrong", "type": "response", "command": "prompt", "success": True}]},
        {"compact": "exit"},
    ],
)
def test_unexpected_ack_and_non_prompt_transport_errors_close_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: dict[str, object]
) -> None:
    RpcStub(tmp_path, monkeypatch, actions)
    backend = open_backend()
    with pytest.raises(SessionAskError if "prompt" in actions else SessionHostError) as raised:
        backend.ask(SessionAskRequest("hello")) if "prompt" in actions else backend.compact("")
    if "prompt" in actions:
        assert cast(SessionAskError, raised.value).cause == "protocol_failure"
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


@pytest.mark.parametrize("action", ["new_session", "get_state"])
def test_malformed_operation_payload_kills_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {action: [{"id": "$id", "type": "response", "command": "$command", "success": True}]},
    )
    backend = open_backend()
    with pytest.raises(SessionHostError):
        backend.reset() if action == "new_session" else backend.fork()
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


def test_malformed_stats_payload_kills_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch, stats={"tokens": {}})
    backend = open_backend()
    with pytest.raises(SessionHostError):
        backend.stats()
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


def test_prompt_output_limit_closes_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "too long"},
                }
            ]
        },
    )
    monkeypatch.setattr(rpc, "_MAX_PROMPT_CHARS", 1)
    backend = open_backend()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    assert raised.value.cause == "protocol_failure"
    backend.close()


@pytest.mark.parametrize(
    "state",
    [{}, {"data": {"sessionId": ""}}, {"data": {"sessionId": "root", "isStreaming": False}}],
    ids=["no-session-id", "empty-session-id", "parent-session-id"],
)
def test_a_fork_whose_clone_misreports_its_session_keeps_the_parent_in_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: dict[str, object]
) -> None:
    """Once the source process cloned, the replacement process carries the parent on."""
    stub = RpcStub(tmp_path, monkeypatch, {"get_state@child": [{**_STATE_ACK, **state}]})
    backend = open_backend()

    with pytest.raises(SessionHostError):
        backend.fork()

    source, replacement = stub.pids(2)
    assert_exited(source)
    assert_alive(replacement)
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()
    assert_exited(replacement)


def _misreport_resumed_sessions(stub: RpcStub) -> None:
    """Make every Pi process started from now on report a session it was not asked to resume."""
    stub.script({"get_state": [{**_STATE_ACK, "data": {"sessionId": "wrong"}}]})


@pytest.mark.parametrize("operation", ["fork", "portable"])
def test_a_process_that_did_not_resume_the_parent_is_closed_and_the_parent_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    parent = stub.pids()[0]
    _misreport_resumed_sessions(stub)

    with pytest.raises(SessionHostError):
        backend.fork() if operation == "fork" else backend.portable()

    assert_exited(stub.pids(2)[1])
    assert_alive(parent)
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()


def test_materialize_rejects_a_process_that_did_not_resume_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    snapshot = backend.portable()
    _misreport_resumed_sessions(stub)

    with pytest.raises(SessionHostError):
        snapshot.materialize()

    assert_exited(stub.pids(3)[2])
    backend.close()


def test_fork_spawn_failure_does_not_move_the_live_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend(env=stub.only_on_path())
    parent = stub.pids()[0]
    stub.disable()

    with pytest.raises(SessionHostError):
        backend.fork()

    assert len(stub.records("starts.jsonl")) == 1
    assert_alive(parent)
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()


def test_answer_survives_a_child_that_exits_before_the_response_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fully settled answer is returned even when Pi exits right after settling."""
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "get_state": [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "get_state",
                    "success": True,
                    "data": {"sessionId": "root", "isStreaming": False},
                },
                {"exit": True},
            ]
        },
    )
    backend = open_backend()
    _reap_child_after_send(monkeypatch)

    response = backend.ask(SessionAskRequest("hello"))

    assert response.content == "answer"
    assert response.call_info is not None
    assert response.call_info.exit_code == 0
    backend.close()


@pytest.mark.parametrize("child_exits", [False, True])
def test_malformed_payload_reports_the_protocol_violation_not_the_child_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_exits: bool
) -> None:
    """A malformed payload is reported as such even once Pi has already exited."""
    events: list[object] = [
        {
            "id": "$id",
            "type": "response",
            "command": "$command",
            "success": True,
            "data": {"tokens": {}},
        }
    ]
    if child_exits:
        events.append({"exit": True})
    RpcStub(tmp_path, monkeypatch, {"get_session_stats": events})
    backend = open_backend()
    if child_exits:
        _reap_child_after_send(monkeypatch)

    with pytest.raises(SessionHostError) as raised:
        backend.stats()

    assert isinstance(raised.value.__cause__, rpc._RpcProtocolError)
    assert backend._child is None
    backend.close()


def _stats_response(data: str | None) -> dict[str, object]:
    """A raw stats response carrying the JSON text *data* (``None``: no data)."""
    payload = "" if data is None else f',"data":{data}'
    response = '"id":"$id","type":"response","command":"get_session_stats","success":true'
    return {"raw": f"{{{response}{payload}}}"}


def _stats_data(
    *, tokens: str = '{"input":1,"output":2}', cost: str = "1", context: str = ""
) -> str:
    usage = f',"contextUsage":{context}' if context else ""
    return f'{{"tokens":{tokens},"cost":{cost}{usage}}}'


@pytest.mark.parametrize(
    "data",
    [
        None,
        "{}",
        _stats_data(tokens="{}"),
        _stats_data(tokens='{"input":-1,"output":0}'),
        _stats_data(cost="-1"),
        _stats_data(context="[]"),
        *(_stats_data(cost=value) for value in ("true", '"NaN"', '"invalid"', '"1e1000000"')),
        *(
            _stats_data(context=f'{{"percent":{value}}}')
            for value in ("true", '"NaN"', '"invalid"', '"1e1000000"', "1e-1000030", "-1", "101")
        ),
    ],
)
def test_malformed_or_out_of_range_stats_are_a_session_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: str | None
) -> None:
    """A stats number must be a finite decimal within the AgL range."""
    RpcStub(tmp_path, monkeypatch, {"get_session_stats": [_stats_response(data)]})
    backend = open_backend()

    with pytest.raises(SessionHostError) as raised:
        backend.stats()

    assert raised.value.operation == "stats"
    backend.close()


@pytest.mark.parametrize(
    ("data", "cost", "percent"),
    [
        (_stats_data(cost='"1.5"', context='{"percent":"2.5"}'), Decimal("1.5"), Decimal("2.5")),
        (_stats_data(cost="0.25", context='{"percent":100}'), Decimal("0.25"), Decimal("100")),
        (_stats_data(), Decimal("1"), Decimal("0")),
        (_stats_data(context="{}"), Decimal("1"), Decimal("0")),
    ],
)
def test_stats_accept_textual_decimal_and_absent_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: str, cost: Decimal, percent: Decimal
) -> None:
    RpcStub(tmp_path, monkeypatch, {"get_session_stats": [_stats_response(data)]})
    backend = open_backend()

    stats = backend.stats()

    assert (stats.input_tokens, stats.output_tokens, stats.cost, stats.context_percent) == (
        1,
        2,
        cost,
        percent,
    )
    backend.close()


@pytest.fixture
def high_fds() -> Iterator[Callable[[int], int]]:
    """Move descriptors above ``FD_SETSIZE``, raising the soft limit as needed."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 2048
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, min(target, hard)), hard))
    moved: list[int] = []

    def move(fd: int) -> int:
        high = os.dup2(fd, target - 1 - len(moved))
        os.close(fd)
        moved.append(high)
        return high

    yield move
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_pipes_on_descriptors_beyond_fd_setsize_work_in_both_directions(
    high_fds: Callable[[int], int],
) -> None:
    out_read, out_write = os.pipe()
    in_read, in_write = os.pipe()
    out_read = high_fds(out_read)
    in_write = high_fds(in_write)
    os.set_blocking(out_read, False)
    os.set_blocking(in_write, False)

    class Process:
        stdin = os.fdopen(in_write, "wb", buffering=0)

        def poll(self) -> None:
            return None

    child = _child(Process())
    child.stdout_stream = os.fdopen(out_read, "rb", buffering=0)
    backend = rpc.PiRpcSessionBackend(child, _settings(idle_timeout=DEADLOCK_TIMEOUT))
    try:
        os.write(out_write, b"{}\n")
        assert backend._next_line(child) == "{}"
        rpc._write_command(child, {"a": 1}, DEADLOCK_TIMEOUT)
        assert os.read(in_read, 100) == b'{"a":1}\n'
    finally:
        child.stdout_stream.close()
        child.stdin.close()
        os.close(out_write)
        os.close(in_read)


def test_write_retries_after_a_spurious_writable_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    in_read, in_write = os.pipe()
    os.set_blocking(in_write, False)

    class Process:
        stdin = os.fdopen(in_write, "wb", buffering=0)

        def poll(self) -> None:
            return None

    write = os.write
    refused: list[int] = []

    def refuse_once(descriptor: int, data: bytes | memoryview) -> int:
        if not refused:
            refused.append(descriptor)
            raise BlockingIOError
        return write(descriptor, data)

    monkeypatch.setattr(os, "write", refuse_once)
    child = _child(Process())
    try:
        rpc._write_command(child, {"a": 1}, DEADLOCK_TIMEOUT)
        assert os.read(in_read, 100) == b'{"a":1}\n'
    finally:
        child.stdin.close()
        os.close(in_read)
