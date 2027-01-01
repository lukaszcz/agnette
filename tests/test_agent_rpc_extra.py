"""Protocol validation and resource-boundary tests for Pi RPC sessions."""

from __future__ import annotations

import json
import os
import re
import resource
import signal
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from agnette.agent.session.protocol import (
    BackendSettings,
    SessionAskError,
    SessionAskRequest,
    SessionHostError,
)
from agnette.agent.session.rpc import PiRpcSessionBackend
from agnette.agent.spec import AgentPi
from agnette.agent.transport import AgentOutputPhase
from agnette.sandbox.request import SandboxLimits
from tests._agl_helpers import (
    session_sandbox_context,
    write_sandbox_home,
    write_transparent_sandbox_shims,
)
from tests._popen_helpers import reap_once, record_popen
from tests._proc_helpers import open_fd_count
from tests._rpc_helpers import RpcStub, assert_alive, assert_exited, command_types, open_backend
from tests._signal_helpers import before_each_poll, signal_handler, trip_signal_off_thread
from tests._timeouts import DEADLOCK_TIMEOUT, fail_if_slow

_PI = AgentPi(provider="provider", model="model", thinking="think")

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
        _prompt(
            _PROMPT_ACK,
            {"type": "extension_ui_request", "id": "", "method": "confirm"},
            {"type": "agent_settled"},
        ),
        _prompt({"type": "message_end", "message": None}),
        _prompt(_assistant_end(content=None)),
        _prompt(_assistant_end(content=[None])),
        _prompt(_assistant_end(content=[{"type": "text", "text": None}])),
        _prompt(
            _PROMPT_ACK,
            {**_STATE_ACK, "id": "unsent", "data": {"isStreaming": False}},
            {"type": "agent_settled"},
        ),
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
        (
            {"type": "auto_retry_end", "success": False, "errorMessage": 5, "error": "failed"},
            "failed",
        ),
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
            {"type": "auto_retry_end", "success": True},
            {"type": "compaction_end", "result": {"summary": "kept"}, "aborted": False},
            {"type": "compaction_end", "result": None, "aborted": True},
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


def test_an_answer_that_begins_after_the_prompt_was_accepted_is_awaited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actions: dict[str, object] = {
        "prompt": [_PROMPT_ACK],
        "get_state": [
            {**_STATE_ACK, "data": {"sessionId": "root", "isStreaming": True}},
            _assistant_end(content=[{"type": "text", "text": "late answer"}]),
            {"type": "agent_settled"},
        ],
    }
    RpcStub(tmp_path, monkeypatch, actions)
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "late answer"

    backend.close()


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


def test_a_retried_attempt_echoes_its_tool_output_anew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = {
        "type": "tool_execution_end",
        "toolCallId": "call-1",
        "result": {"content": [{"type": "text", "text": "listing"}]},
    }
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            result,
            {"type": "auto_retry_start", "willRetry": True},
            result,
            _assistant_end(stopReason="stop", content=[{"type": "text", "text": "answer"}]),
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()
    output: list[str] = []

    backend.ask(
        SessionAskRequest("hello", output_callback=lambda _p, text, **_m: output.append(text))
    )

    assert output == ["listing", "listing"]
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
    assert raised.value.detail is not None
    assert "[]" in raised.value.detail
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


def test_a_character_split_across_stderr_writes_stays_one_character(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each character of the scripted stderr is one byte.
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    first, last = "café\n".encode()[:-2], "café\n".encode()[-2:]
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            {"stderr": first.decode("latin-1")},
            {"gate": "echoed"},
            {"stderr": last.decode("latin-1")},
            {**_PROMPT_ACK, "success": False, "error": "no"},
        ),
    )
    backend = open_backend()
    echoed: list[str] = []

    def echo(_phase: AgentOutputPhase, text: str, **_metadata: object) -> None:
        echoed.append(text)
        stub.release("echoed")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello", output_callback=echo))
    backend.close()

    assert "".join(echoed) == "café\n"
    assert raised.value.stderr_tail == "café\n"


def test_a_failure_reports_the_end_of_a_long_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    # An odd number of bytes in all: a tail of any even size starts inside a character.
    written = "é" * 100_000 + "x"
    RpcStub(
        tmp_path,
        monkeypatch,
        _prompt({"stderr": written}, {**_PROMPT_ACK, "success": False, "error": "no"}),
    )
    backend = open_backend(timeout=DEADLOCK_TIMEOUT)

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    backend.close()

    assert raised.value.detail == "no"
    tail = raised.value.stderr_tail
    assert tail.endswith("éx")
    assert written.endswith(tail)
    assert len(tail) < len(written)


def test_sandboxed_spawn_follows_the_process_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A sandboxed Pi RPC child starts in the process's current directory
    (e.g. after `os::chdir`), not the directory the sandbox context was built in.
    """
    stub = RpcStub(tmp_path, monkeypatch)
    write_transparent_sandbox_shims(stub.root, log_dir=tmp_path / "shims")
    home = tmp_path / "home"
    write_sandbox_home(home)
    moved = tmp_path / "moved"
    moved.mkdir()
    monkeypatch.chdir(moved)

    backend = PiRpcSessionBackend.open(
        AgentPi("", "", ""),
        BackendSettings(
            get_sandbox_context=session_sandbox_context(home),
            env=dict(os.environ),
            sandbox=SandboxLimits(),
        ),
    )
    [start] = stub.wait_for("starts.jsonl")
    backend.close()

    assert (tmp_path / "shims" / "srt").exists()
    assert start["cwd"] == str(moved)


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
        PiRpcSessionBackend.open(
            AgentPi("", "", ""),
            BackendSettings(
                get_sandbox_context=session_sandbox_context(home), env={}, sandbox=SandboxLimits()
            ),
        )


def test_a_signal_that_did_not_interrupt_the_poll_still_wakes_an_ask_without_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path, monkeypatch, _prompt({"gate": "reply"}, _PROMPT_ACK, {"type": "agent_settled"})
    )
    backend = open_backend()
    seen: list[int] = []

    def before(call: int) -> None:
        # The first wait for a reply starts with a signal tripped but the system call not
        # interrupted, and Pi replies only once that wait has returned.
        if call == 1:
            trip_signal_off_thread(signal.SIGUSR1)
        elif call > 1:
            stub.release("reply")

    with (
        signal_handler(signal.SIGUSR1, lambda number, frame: seen.append(number)),
        before_each_poll(before),
        fail_if_slow("the ask slept through a signal", seconds=DEADLOCK_TIMEOUT),
    ):
        backend.ask(SessionAskRequest("hello"))

    assert seen == [signal.SIGUSR1]
    backend.close()


def test_a_raising_signal_handler_interrupts_an_ask_and_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch, _prompt({"gate": "never"}))
    fds = open_fd_count()
    backend = open_backend()
    pid = stub.pids()[0]

    def interrupt(number: int, frame: object) -> None:
        raise KeyboardInterrupt

    def before(call: int) -> None:
        if call == 1:
            trip_signal_off_thread(signal.SIGUSR1)

    with (
        signal_handler(signal.SIGUSR1, interrupt),
        before_each_poll(before),
        fail_if_slow("the ask slept through a signal", seconds=DEADLOCK_TIMEOUT),
        pytest.raises(KeyboardInterrupt),
    ):
        backend.ask(SessionAskRequest("hello"))

    assert signal.set_wakeup_fd(-1) == -1
    assert open_fd_count() == fds
    assert_exited(pid)


def test_stderr_written_as_the_answer_completes_is_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is complete once the first echo returns: nothing more is read for it."""
    tool = {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "c1"}
    idle = {**_STATE_ACK, "data": {"sessionId": "root", "isStreaming": False}}
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [_PROMPT_ACK],
            "get_state": [
                {"raw": f"{json.dumps(tool)}\n{json.dumps(idle)}"},
                {"gate": "echoed"},
                {"stderr": "last words\n"},
                {"gate": "written"},
            ],
        },
    )
    backend = open_backend()
    output: list[tuple[str, str]] = []

    def echo(phase: AgentOutputPhase, text: str, **_metadata: object) -> None:
        output.append((phase, text))
        if phase == "progress":
            stub.release("echoed")
            stub.wait_for_file("waiting-written")

    backend.ask(SessionAskRequest("hello", output_callback=echo))
    backend.close()

    assert output == [("progress", "[bash]\n"), ("stderr", "last words\n")]


def test_a_close_is_interrupted_even_if_stderr_keeps_refilling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As by a process that outlives Pi and keeps writing to the stderr it inherited."""
    RpcStub(tmp_path, monkeypatch)
    started = record_popen(monkeypatch)
    fds = open_fd_count()
    backend = open_backend()
    (process,) = started
    assert process.stderr is not None
    stderr = process.stderr.fileno()
    read = os.read
    reads = 0

    def read_refilled(descriptor: int, size: int) -> bytes:
        nonlocal reads
        if descriptor != stderr:
            return read(descriptor, size)
        reads += 1
        if reads == 1:
            signal.raise_signal(signal.SIGINT)
        if reads > 128:
            raise OSError("the close keeps draining a continuously readable pipe")
        return b"diagnostic"

    def interrupt(number: int, frame: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "read", read_refilled)
    with signal_handler(signal.SIGINT, interrupt), pytest.raises(KeyboardInterrupt) as raised:
        backend.close()

    # The traceback keeps the frames alive: nothing is left for garbage collection.
    assert raised.value is not None
    assert 0 < reads <= 128
    assert open_fd_count() == fds
    assert_exited(process.pid)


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
    delta = {"type": "text_delta", "delta": "x" * 5_000_000}
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        _prompt(
            _PROMPT_ACK,
            {"type": "message_update", "assistantMessageEvent": delta},
            {"type": "agent_settled"},
        ),
    )
    backend = open_backend()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))
    assert raised.value.cause == "protocol_failure"
    assert_exited(stub.pids()[0])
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
    stub = RpcStub(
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
    reap_once(monkeypatch, lambda: "get_state" in command_types(stub))
    backend = open_backend()

    response = backend.ask(SessionAskRequest("hello"))

    assert response.content == "answer"
    assert response.call_info is not None
    assert response.call_info.exit_code == 0
    backend.close()


def test_malformed_payload_reports_the_protocol_violation_not_the_child_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed payload is reported alike whether or not Pi has already exited."""
    malformed = _stats_response(_stats_data(tokens="{}"))
    stub = RpcStub(tmp_path, monkeypatch, {"get_session_stats": [malformed]})

    def reported() -> str:
        backend = open_backend()
        with pytest.raises(SessionHostError) as raised:
            backend.stats()
        backend.close()
        # The violation quotes the record, whose request id differs between runs.
        return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "ID", raised.value.message)

    running = reported()
    stub.script({"get_session_stats": [malformed, {"exit": True}]})
    asked = len(command_types(stub))
    reap_once(monkeypatch, lambda: len(command_types(stub)) > asked)

    assert reported() == running
    assert "tokens" in running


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
def low_fds_taken() -> Iterator[None]:
    """Take every descriptor up to ``FD_SETSIZE``, raising the soft limit as needed."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, min(2048, hard)), hard))
    taken = [os.open(os.devnull, os.O_RDONLY)]
    while taken[-1] < 1024:
        taken.append(os.dup(taken[0]))
    yield
    for descriptor in taken:
        os.close(descriptor)
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.usefixtures("low_fds_taken")
def test_a_session_works_on_descriptors_beyond_fd_setsize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "answer"
    backend.close()


def test_an_ask_survives_a_spurious_writable_wakeup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    write = os.write
    refused: list[int] = []

    def refuse_once(descriptor: int, data: bytes | memoryview) -> int:
        if not refused:
            refused.append(descriptor)
            raise BlockingIOError
        return write(descriptor, data)

    monkeypatch.setattr(os, "write", refuse_once)

    assert backend.ask(SessionAskRequest("hello")).content == "answer"
    assert refused
    backend.close()
