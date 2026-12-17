"""Deterministic protocol tests for the persistent Pi RPC session backend."""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import cast

import pytest

from agnette.agent.session import rpc
from agnette.agent.session.protocol import (
    BackendSettings,
    SessionAskError,
    SessionAskRequest,
    SessionHostError,
    SessionStats,
)
from agnette.agent.session.rpc import PiRpcSessionBackend
from agnette.agent.session.service import AglSessionHost, SessionService, create_agl_session_host
from agnette.agent.spec import AgentPi, PermissionMode, SessionTransport
from agnette.agl.runtime.sessions import SessionHostError as AglSessionHostError
from agnette.sandbox.request import SandboxLimits
from tests._agl_helpers import (
    session_sandbox_context,
    unavailable_sandbox_context,
    write_sandbox_home,
    write_transparent_sandbox_shims,
)
from tests._proc_helpers import open_fd_count, reap_child
from tests._rpc_helpers import (
    RpcStub,
    assert_alive,
    assert_exited,
    command_types,
    merged_settings_tempdir,
    open_backend,
    option_value,
)
from tests._signal_helpers import before_each_poll, monitoring, signal_handler


def _install_transparent_sandbox_shims(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the shared transparent sandbox shims on the front of ``PATH``.

    Returns the directory their marker files land in, so a test can confirm
    the wrap chain actually ran, not merely that the wrapped ``pi`` stub
    happened to start anyway.
    """
    log_dir = directory / "log"
    write_transparent_sandbox_shims(directory, log_dir=log_dir)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return log_dir


def test_prompt_handled_without_agent_run_completes_and_keeps_session_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [{"id": "$id", "type": "response", "command": "prompt", "success": True}],
            "get_state": [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "get_state",
                    "success": True,
                    "data": {"sessionId": "root", "isStreaming": False},
                }
            ],
        },
    )
    # The idle timeout here is a deadman switch, not a timing assumption under test: a
    # regression that makes `ask` wait for `agent_settled` even when the state response
    # already reports the agent idle would otherwise hang instead of failing cleanly.
    backend = open_backend(timeout=5)

    assert backend.ask(SessionAskRequest("handled command")).content == ""
    backend.compact("")

    assert command_types(stub) == ["prompt", "get_state", "compact"]
    backend.close()


def test_echo_streams_pi_tool_progress_and_stderr_without_replacing_final_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {"stderr": "pi diagnostic\n"},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "Checking"},
                },
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "toolUse",
                        "content": [{"type": "text", "text": "Checking"}],
                    },
                },
                {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "c1"},
                {
                    "type": "tool_execution_update",
                    "toolCallId": "c1",
                    "partialResult": {"content": [{"type": "text", "text": "one"}]},
                },
                {
                    "type": "tool_execution_update",
                    "toolCallId": "c1",
                    "partialResult": {"content": [{"type": "text", "text": "one two"}]},
                },
                {
                    "type": "tool_execution_end",
                    "toolCallId": "c1",
                    "result": {"content": [{"type": "text", "text": "one two!"}]},
                },
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "done"},
                },
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "done"}],
                    },
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()
    output: list[dict[str, str]] = []

    def collect_output(
        phase: str,
        text: str,
        *,
        event_type: str | None = None,
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        event = {"phase": phase, "text": text}
        for key, value in (
            ("type", event_type),
            ("tool_name", tool_name),
            ("tool_call_id", tool_call_id),
        ):
            if value is not None:
                event[key] = value
        output.append(event)

    response = backend.ask(SessionAskRequest("question", output_callback=collect_output))

    assert response.content == "done"
    assert output == [
        {"phase": "stderr", "text": "pi diagnostic\n"},
        {"phase": "progress", "type": "message", "text": "Checking"},
        {
            "phase": "progress",
            "type": "tool_call",
            "tool_name": "bash",
            "tool_call_id": "c1",
            "text": "[bash]\n",
        },
        {
            "phase": "progress",
            "type": "tool_result",
            "tool_name": "bash",
            "tool_call_id": "c1",
            "text": "one",
        },
        {
            "phase": "progress",
            "type": "tool_result",
            "tool_name": "bash",
            "tool_call_id": "c1",
            "text": " two",
        },
        {
            "phase": "progress",
            "type": "tool_result",
            "tool_name": "bash",
            "tool_call_id": "c1",
            "text": "!",
        },
    ]
    backend.close()


def test_stderr_is_echoed_live_while_the_prompt_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stub holds the answer back until the stderr echo arrives."""
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {"stderr": "pi diagnostic\n"},
                {"gate": "echoed"},
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "answer"}],
                    },
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend(timeout=10)
    output: list[tuple[str, str]] = []

    def echo(phase: str, text: str, **_metadata: object) -> None:
        output.append((phase, text))
        stub.release("echoed")

    try:
        answer = backend.ask(SessionAskRequest("question", output_callback=echo)).content
    finally:
        backend.close()

    assert answer == "answer"
    assert output == [("stderr", "pi diagnostic\n")]


def test_an_ask_whose_stderr_echo_blocks_is_still_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As an echo to a paused terminal: a signal must interrupt the blocked write."""
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {"stderr": "pi diagnostic\n"},
                {"gate": "never"},
            ]
        },
    )
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    with suppress(BlockingIOError):
        while True:
            os.write(write_fd, bytes(65_536))
    blocking = threading.Event()
    main = threading.get_ident()

    def interrupt_once_blocking() -> None:
        blocking.wait(30)
        signal.pthread_kill(main, signal.SIGINT)

    sender = threading.Thread(target=interrupt_once_blocking)
    unblocked: list[bool] = []

    def echo(phase: str, text: str, **_metadata: object) -> None:
        blocking.set()
        # Waits for the full pipe to drain, as a write to it would; bounded, so a held
        # signal fails the test instead of hanging it.
        select.select([], [write_fd], [], 5)
        unblocked.append(True)

    sender.start()
    try:
        with signal_handler(signal.SIGINT, _interrupt), pytest.raises(KeyboardInterrupt):
            backend.ask(SessionAskRequest("question", output_callback=echo))
    finally:
        blocking.set()
        sender.join()
        os.close(read_fd)
        os.close(write_fd)
        backend.close()

    assert unblocked == []
    assert_exited(pid)


def test_closing_an_interrupted_ask_keeps_its_last_stderr_without_echoing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"stderr": "first words\n"},
                {"gate": "echoed"},
                {"stderr": "last words\n"},
                {"gate": "interrupt"},
            ]
        },
    )
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    echoed: list[str] = []

    def echo(phase: str, text: str, **_metadata: object) -> None:
        # Interrupted as the first echo completes, with the last words still in the pipe.
        echoed.append(text)
        stub.release("echoed")
        stub.wait_for_file("waiting-interrupt")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        backend.ask(SessionAskRequest("question", output_callback=echo))

    # The close runs with signals held, where an echo to a paused terminal could block for good.
    assert echoed == ["first words\n"]
    assert_exited(pid)


def test_events_buffered_while_idle_are_processed_by_the_next_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "late"}
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "compact": [
                {"id": "$id", "type": "response", "command": "compact", "success": True},
                late,
            ]
        },
    )
    backend = open_backend()
    output: list[tuple[str, str]] = []

    try:
        backend.compact("")
        assert (
            backend.ask(
                SessionAskRequest(
                    "question",
                    output_callback=lambda phase, text, **_metadata: output.append((phase, text)),
                )
            ).content
            == "answer"
        )
    finally:
        backend.close()

    assert output == [("progress", "[bash]\n")]


def test_stderr_written_while_idle_is_kept_in_the_tail_not_echoed_to_the_next_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "compact": [
                {"id": "$id", "type": "response", "command": "compact", "success": True},
                {"stderr": "idle noise\n"},
                {"gate": "written"},
            ],
            "prompt": [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "prompt",
                    "success": False,
                    "error": "no",
                }
            ],
        },
    )
    backend = open_backend()
    output: list[tuple[str, str]] = []

    try:
        backend.compact("")
        stub.wait_for_file("waiting-written")
        stub.release("written")
        with pytest.raises(SessionAskError) as raised:
            backend.ask(
                SessionAskRequest(
                    "question",
                    output_callback=lambda phase, text, **_metadata: output.append((phase, text)),
                )
            )
    finally:
        backend.close()

    assert "idle noise" in raised.value.stderr_tail
    assert output == []


def test_rpc_session_operations_start_no_python_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``os.fork`` is only safe in a single-threaded process."""

    def forbid_thread(self: threading.Thread) -> None:
        raise AssertionError("an RPC session started a thread")

    monkeypatch.setattr(threading.Thread, "start", forbid_thread)
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend(timeout=10)
    forked = None

    try:
        assert backend.ask(SessionAskRequest("hello")).content == "answer"
        backend.compact("")
        backend.stats()
        forked = backend.fork()
    finally:
        backend.close()
        if forked is not None:
            forked.close()


def test_process_death_reports_the_stderr_it_left_in_the_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch, {"prompt": [{"stderr": "dying words\n"}, {"exit": True}]})
    backend = open_backend()

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))

    assert raised.value.stderr_tail == "dying words\n"
    with pytest.raises(SessionHostError):
        backend.ask(SessionAskRequest("again"))
    backend.close()


def test_a_lifecycle_failure_reports_the_stderr_pi_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "compact": [{"stderr": "dying words\n"}, {"exit": True}],
            "get_session_stats": [{"raw": "Not logged in"}],
        },
    )

    for run, fragments in (
        (lambda backend: backend.stats(), ["Not logged in"]),
        (lambda backend: backend.compact(""), ["dying words"]),
    ):
        backend = open_backend()
        with pytest.raises(SessionHostError) as raised:
            run(backend)
        backend.close()
        for fragment in fragments:
            assert fragment in raised.value.message


def test_interrupting_prompt_kills_the_active_rpc_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch, {"prompt": [{"gate": "interrupt"}]})
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    main = threading.get_ident()

    def interrupt_once_waiting() -> None:
        stub.wait_for_file("waiting-interrupt")
        signal.pthread_kill(main, signal.SIGINT)

    sender = threading.Thread(target=interrupt_once_waiting)
    sender.start()
    try:
        with signal_handler(signal.SIGINT, _interrupt), pytest.raises(KeyboardInterrupt):
            backend.ask(SessionAskRequest("interrupt"))
    finally:
        sender.join()

    assert_exited(pid)
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


def test_an_interrupt_from_a_branch_monitor_of_a_command_write_releases_its_wakeup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a handler that runs inside branch coverage's callback: CPython skips the block exit."""
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    raised: list[bool] = []

    def branched(code: object, offset: int, destination: int) -> None:
        # The first branch of the wait, once the wakeup is installed (the caller's frame).
        if not raised and "wakeup" in sys._getframe(1).f_locals:
            raised.append(True)
            raise KeyboardInterrupt

    events = sys.monitoring.events
    callbacks = {events.BRANCH_LEFT: branched, events.BRANCH_RIGHT: branched}
    with monitoring(rpc._write_command.__code__, callbacks), pytest.raises(KeyboardInterrupt):
        backend.ask(SessionAskRequest("interrupt"))

    assert signal.set_wakeup_fd(-1) == -1
    assert_exited(pid)
    backend.close()


def _interrupt(number: int, frame: object) -> None:
    raise KeyboardInterrupt


def test_an_interrupt_as_pi_starts_releases_its_child_and_pipes_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt as ``Popen`` returns, before the session owns the child."""
    RpcStub(tmp_path, monkeypatch)
    pids: list[int] = []

    def started(code: object, offset: int, result: object) -> None:
        if not pids:
            pids.append(sys._getframe(1).f_locals["self"].pid)
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    returned = {sys.monitoring.events.PY_RETURN: started}
    fds = open_fd_count()
    with (
        signal_handler(signal.SIGINT, _interrupt),
        monitoring(subprocess.Popen.__init__.__code__, returned),
        pytest.raises(KeyboardInterrupt) as raised,
    ):
        open_backend()

    # The traceback keeps the frames alive: nothing is left for garbage collection.
    assert raised.value is not None
    assert open_fd_count() == fds
    assert_exited(pids[0])


@pytest.mark.parametrize("resume", [False, True], ids=["open", "resume"])
def test_an_interrupt_at_spawn_handoff_reaps_the_child_and_closes_its_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    RpcStub(tmp_path, monkeypatch)
    children: list[rpc._RpcChild] = []

    def spawned(code: object, offset: int, result: rpc._RpcChild) -> None:
        children.append(result)
        signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    parent = open_backend() if resume else None
    start = parent.portable().materialize if parent is not None else open_backend
    fds = open_fd_count()
    try:
        with (
            signal_handler(signal.SIGINT, _interrupt),
            monitoring(rpc._spawn.__code__, {sys.monitoring.events.PY_RETURN: spawned}),
            pytest.raises(KeyboardInterrupt),
        ):
            start()

        assert_exited(children[0].process.pid)
        assert open_fd_count() == fds
    finally:
        for child in children:
            if child.process.returncode is None:
                rpc._terminate(child)
        if parent is not None:
            parent.close()


def test_interrupted_start_does_not_wait_for_inherited_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    pi = stub.root / "pi"
    descendant = (
        "import pathlib, time; "
        f"ready = pathlib.Path({str(ready)!r}); release = pathlib.Path({str(release)!r}); "
        "ready.touch(); "
        "exec('while not release.exists():\\n time.sleep(0.01)')"
    )
    pi.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], start_new_session=True)\n"
        "time.sleep(30)\n"
    )
    done = threading.Event()
    timed_out: list[bool] = []

    def release_descendant() -> None:
        if not done.wait(10):
            timed_out.append(True)
        release.touch()

    thread = threading.Thread(target=release_descendant)
    thread.start()
    sent: list[bool] = []

    def started(code: object, offset: int, result: object) -> None:
        if not sent:
            sent.append(True)
            deadline = monotonic() + 5
            while not ready.exists() and monotonic() < deadline:
                sleep(0.01)
            assert ready.exists()
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    try:
        with (
            signal_handler(signal.SIGINT, _interrupt),
            monitoring(
                subprocess.Popen.__init__.__code__, {sys.monitoring.events.PY_RETURN: started}
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            open_backend()
    finally:
        done.set()
        thread.join()

    assert not timed_out


def test_an_interrupt_as_a_session_closes_still_closes_every_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    fds = open_fd_count()
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    sent: list[bool] = []

    def called(code: object, offset: int, callable: object, argument: object) -> None:
        if not sent:
            sent.append(True)
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    closing = {sys.monitoring.events.CALL: called}
    with (
        signal_handler(signal.SIGINT, _interrupt),
        monitoring(rpc._close_pipes.__code__, closing),
        pytest.raises(KeyboardInterrupt) as raised,
    ):
        backend.close()

    assert raised.value is not None
    assert open_fd_count() == fds
    assert_exited(pid)


def test_an_interrupt_while_the_prompt_is_written_kills_the_rpc_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])

    def interrupt_first_poll(call: int) -> None:
        # The ask's first wait is for the command pipe to accept the prompt.
        if call == 0:
            signal.raise_signal(signal.SIGINT)

    with (
        signal_handler(signal.SIGINT, _interrupt),
        before_each_poll(interrupt_first_poll),
        pytest.raises(KeyboardInterrupt),
    ):
        backend.ask(SessionAskRequest("interrupt"))

    assert_exited(pid)
    assert command_types(stub) == []
    backend.close()


_ACK = {"id": "$id", "type": "response", "command": "$command", "success": True}


@pytest.mark.parametrize(
    "actions",
    [
        {"compact": [{"close_stdin": True}, _ACK]},
        {"prompt": [{"close_stdin": True}, _ACK, {"gate": "never"}]},
        {
            "prompt": [
                {"close_stdin": True},
                {"type": "extension_ui_request", "id": "ui-1", "method": "confirm"},
                {"gate": "never"},
            ]
        },
    ],
    ids=["prompt", "state-request", "dialog-cancellation"],
)
def test_a_closed_command_pipe_fails_the_ask_and_kills_the_rpc_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: dict[str, object]
) -> None:
    stub = RpcStub(tmp_path, monkeypatch, actions)
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    if "compact" in actions:
        backend.compact("")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("hello"))

    assert raised.value.cause == "nonzero_exit"
    assert_exited(pid)
    with pytest.raises(SessionHostError):
        backend.compact("")
    backend.close()


def test_spawn_prompt_and_lifecycle_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"type": "agent_start"},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "first "},
                },
                {"id": "$id", "type": "response", "command": "$command", "success": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "answer"},
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()
    argv = stub.wait_for("starts.jsonl")[0]["argv"]
    assert argv == [
        "--mode",
        "rpc",
        "--name",
        "named",
        "--provider",
        "provider",
        "--model",
        "model",
        "--thinking",
        "high",
    ]
    assert backend.ask(SessionAskRequest("hello")).content == "first answer"
    backend.compact("")
    backend.compact("retain")
    backend.reset()
    backend.set_name("new")
    assert backend.stats() == SessionStats(11, 7, Decimal("0.125"), Decimal("3.5"))
    commands = stub.records("commands.jsonl")
    assert "customInstructions" not in commands[2]
    assert commands[3]["customInstructions"] == "retain"
    assert command_types(stub) == [
        "prompt",
        "get_state",
        "compact",
        "compact",
        "new_session",
        "set_session_name",
        "get_session_stats",
    ]
    backend.close()


def test_prompt_reply_combines_a_surrogate_escape_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A high+low escape pair in the JSONL event text is one scalar character.

    json.dumps escapes an astral character as an adjacent ``\\uD83D\\uDE00``
    pair (ensure_ascii, the stub's default); ``_next_event`` must accept the
    combined result rather than treat it as a lone surrogate.
    """
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "\U0001f600"},
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "\U0001f600"
    backend.close()


@pytest.mark.parametrize("method", ["confirm", "select", "input", "editor"])
def test_prompt_cancels_extension_ui_dialog_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "prompt": [
                {"id": "$id", "type": "response", "command": "prompt", "success": True},
                {"type": "extension_ui_request", "id": "ui-1", "method": method},
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "answer"},
                },
                {"type": "agent_settled"},
            ]
        },
    )
    backend = open_backend()

    assert backend.ask(SessionAskRequest("hello")).content == "answer"

    assert stub.wait_for("commands.jsonl", 3)[2] == {
        "id": "ui-1",
        "type": "extension_ui_response",
        "cancelled": True,
    }
    backend.close()


def test_clone_immediately_after_open_keeps_parent_and_child_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()

    child = backend.fork()

    starts = stub.wait_for("starts.jsonl", 2)
    parent_argv, replacement_argv = (record["argv"] for record in starts)
    assert parent_argv == [
        "--mode",
        "rpc",
        "--name",
        "named",
        "--provider",
        "provider",
        "--model",
        "model",
        "--thinking",
        "high",
    ]
    assert option_value(replacement_argv, "--session-id") == "root"
    assert command_types(stub) == ["get_state", "get_state", "clone", "get_state"]
    assert child.ask(SessionAskRequest("child")).content == "answer"
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()
    child.close()


def test_clone_does_not_reapply_the_startup_name_to_the_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    backend.set_name("renamed")

    child = backend.fork()

    replacement_argv = stub.wait_for("starts.jsonl", 2)[1]["argv"]
    assert "--name" not in replacement_argv
    assert option_value(replacement_argv, "--session-id") == "root"
    backend.close()
    child.close()


def test_clone_snapshots_current_branch_and_keeps_both_children_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    backend.ask(SessionAskRequest("before"))
    child = backend.fork()
    starts = stub.wait_for("starts.jsonl", 2)
    assert option_value(starts[1]["argv"], "--session-id") == "root"
    assert command_types(stub) == [
        "prompt",
        "get_state",
        "get_state",
        "get_state",
        "clone",
        "get_state",
    ]
    assert child.ask(SessionAskRequest("child")).content == "answer"
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()
    child.close()


@pytest.mark.parametrize("command", ["new_session", "clone"])
def test_cancelled_session_operations_are_rejected_and_do_not_transfer_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            command: [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "$command",
                    "success": True,
                    "data": {"cancelled": True},
                }
            ]
        },
    )
    backend = open_backend()
    with pytest.raises(SessionHostError):
        backend.reset() if command == "new_session" else backend.fork()
    assert backend.ask(SessionAskRequest("still parent")).content == "answer"
    if command == "clone":
        assert command_types(stub) == ["get_state", "get_state", "clone", "prompt", "get_state"]
    backend.close()


@pytest.mark.parametrize(
    ("action", "error"),
    [
        (
            [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "prompt",
                    "success": False,
                    "error": "bad",
                }
            ],
            SessionAskError,
        ),
        (
            [
                {
                    "id": "$id",
                    "type": "response",
                    "command": "get_session_stats",
                    "success": False,
                    "error": "bad",
                }
            ],
            SessionHostError,
        ),
    ],
)
def test_error_ack_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: list[object], error: type[Exception]
) -> None:
    command = "prompt" if error is SessionAskError else "get_session_stats"
    RpcStub(tmp_path, monkeypatch, {command: action})
    backend = open_backend()
    with pytest.raises(error):
        backend.ask(SessionAskRequest("hello")) if command == "prompt" else backend.stats()
    backend.close()


def test_idle_timeout_waits_for_explicit_child_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch, {"prompt": "wait"})
    backend = open_backend(timeout=0.5)
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    done = threading.Event()
    errors: list[Exception] = []

    def ask() -> None:
        try:
            backend.ask(SessionAskRequest("hello"))
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    thread = threading.Thread(target=ask)
    thread.start()
    stub.wait_for_file("waiting-prompt")
    assert done.wait(2)
    thread.join()
    assert isinstance(errors[0], SessionAskError)
    assert errors[0].cause == "timeout"
    with pytest.raises(SessionHostError):
        backend.stats()
    backend.close()
    # Regression: an idle timeout must not leave the stuck child running.
    assert_exited(pid)


def test_idle_timeout_covers_blocked_rpc_stdin_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pi = tmp_path / "pi"
    pi.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    backend = open_backend(timeout=0.05)

    started = monotonic()
    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest("x" * 1_000_000))

    assert raised.value.cause == "timeout"
    assert monotonic() - started < 2
    with pytest.raises(SessionHostError):
        backend.stats()
    backend.close()


_FLOOD = 300_000


def test_large_prompt_is_written_while_idle_stdout_events_are_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child blocked writing events never reads stdin, so the write must drain stdout."""
    late = {"type": "tool_execution_start", "toolName": "bash", "toolCallId": "late"}
    pad = json.dumps({**late, "pad": "x" * _FLOOD})
    RpcStub(
        tmp_path,
        monkeypatch,
        {
            "compact": [
                {"id": "$id", "type": "response", "command": "compact", "success": True},
                {"raw": pad},
            ]
        },
    )
    backend = open_backend(timeout=5)
    output: list[tuple[str, str]] = []

    try:
        backend.compact("")
        answer = backend.ask(
            SessionAskRequest(
                "p" * _FLOOD,
                output_callback=lambda phase, text, **_metadata: output.append((phase, text)),
            )
        ).content
    finally:
        backend.close()

    assert answer == "answer"
    assert output == [("progress", "[bash]\n")]


def test_large_prompt_is_written_while_the_child_floods_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(
        tmp_path,
        monkeypatch,
        {
            "compact": [
                {"id": "$id", "type": "response", "command": "compact", "success": True},
                {"gate": "flood"},
                {"stderr": "e" * _FLOOD},
            ]
        },
    )
    backend = open_backend(timeout=5)
    write_command = rpc._write_command

    def release_then_write(
        child: rpc._RpcChild, command: dict[str, object], idle_timeout: float | None
    ) -> None:
        if command["type"] == "prompt":
            stub.release("flood")
        write_command(child, command, idle_timeout)

    monkeypatch.setattr(rpc, "_write_command", release_then_write)

    try:
        backend.compact("")
        assert backend.ask(SessionAskRequest("p" * _FLOOD)).content == "answer"
    finally:
        backend.close()


def test_process_death_between_asks_makes_later_operations_lifecycle_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    assert backend.ask(SessionAskRequest("first")).content == "answer"
    child = backend._child
    assert child is not None
    child.process.terminate()
    child.process.wait(timeout=5)

    with pytest.raises(SessionHostError) as compact_error:
        backend.compact("")
    assert compact_error.value.operation == "compact"
    with pytest.raises(SessionHostError) as ask_error:
        backend.ask(SessionAskRequest("second"))
    assert ask_error.value.operation == "ask"
    backend.close()


@pytest.mark.parametrize("payload_size", [0, 64_000], ids=["small-env", "large-env"])
def test_close_and_close_all_terminate_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload_size: int
) -> None:
    payload = "x" * payload_size
    monkeypatch.setenv("RPC_TEST_PAYLOAD", payload)
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    started = stub.wait_for("starts.jsonl")[0]
    environment = started["env"]
    assert isinstance(environment, dict)
    assert environment["RPC_TEST_PAYLOAD"] == payload
    pid = started["pid"]
    assert isinstance(pid, int)
    backend.close()
    backend.close()
    assert_exited(pid)
    service = SessionService(
        lambda _request: PiRpcSessionBackend.open(
            AgentPi("", "", ""),
            BackendSettings(get_sandbox_context=unavailable_sandbox_context, env=dict(os.environ)),
        )
    )
    handle = service.open(AgentPi("", "", ""), SessionTransport.RPC, env={})
    child_pid = stub.wait_for("starts.jsonl", 2)[1]["pid"]
    service.close_all()
    service.close_all()
    assert isinstance(child_pid, int)
    assert_exited(child_pid)
    with pytest.raises(SessionHostError):
        service.ask(handle, SessionAskRequest("no"))


def test_session_sweep_finishes_when_sandbox_cleanup_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_sigint: None
) -> None:
    _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    write_sandbox_home(home)
    stub = RpcStub(tmp_path, monkeypatch)
    host = create_agl_session_host(
        idle_timeout=None, get_sandbox_context=session_sandbox_context(home)
    )
    agent = AgentPi("provider", "model", "high")
    host.open(agent, "Rpc", sandbox=SandboxLimits(), env=dict(os.environ))
    host.open(agent, "Rpc", env=dict(os.environ))
    starts = stub.wait_for("starts.jsonl", count=2)

    def expire_cleanup(cmd: list[str], *, timeout: float | None = None, **kwargs: object) -> None:
        assert cmd[0] == "systemctl"
        assert timeout is not None and 0 < timeout < float("inf")
        signal.raise_signal(signal.SIGINT)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", expire_cleanup)
    with pytest.raises(KeyboardInterrupt):
        host.close_all()

    for start in starts:
        pid = start["pid"]
        assert isinstance(pid, int)
        assert_exited(pid)
    host.close_all()  # The timed-out cleanup is not retried.


def test_production_host_routes_every_rpc_lifecycle_operation_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    host = create_agl_session_host(
        idle_timeout=None, get_sandbox_context=unavailable_sandbox_context
    )
    handle = host.open(AgentPi("provider", "model", "high"), "Rpc", env=dict(os.environ))

    host.compact(handle, "retain")
    host.set_name(handle, "renamed")
    host.stats(handle)
    child = host.fork(handle)
    host.close_all()

    assert command_types(stub) == [
        "compact",
        "set_session_name",
        "get_session_stats",
        "get_state",
        "get_state",
        "clone",
        "get_state",
    ]
    for start in stub.records("starts.jsonl"):
        pid = start["pid"]
        assert isinstance(pid, int)
        assert_exited(pid)
    with pytest.raises(AglSessionHostError):
        host.ask(child, "closed")


def test_close_terminates_rpc_process_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descendant_file = tmp_path / "descendant"
    pi = tmp_path / "pi"
    pi.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, time\n"
        f"path = {str(descendant_file)!r}\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "with open(path + '.tmp', 'w') as file: file.write(str(child.pid))\n"
        "os.replace(path + '.tmp', path)\n"
        "while True: time.sleep(1)\n"
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    backend = open_backend()
    deadline = monotonic() + 5
    while not descendant_file.exists() and monotonic() < deadline:
        sleep(0.01)
    descendant_pid = int(descendant_file.read_text())

    backend.close()

    deadline = monotonic() + 5
    while monotonic() < deadline:
        try:
            os.kill(descendant_pid, 0)
        except ProcessLookupError:
            break
        status = Path(f"/proc/{descendant_pid}/stat")
        if status.exists() and status.read_text().split()[2] == "Z":
            break
        sleep(0.01)
    else:
        os.kill(descendant_pid, 9)
        raise AssertionError("RPC descendant survived backend close")


def test_stats_accepts_unavailable_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    RpcStub(
        tmp_path,
        monkeypatch,
        stats={"tokens": {"input": 0, "output": 0}, "cost": 0, "contextUsage": None},
    )
    backend = open_backend()
    assert backend.stats().context_percent == Decimal(0)
    backend.close()


def test_open_spawns_the_rpc_child_wrapped_under_sandbox_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The persistent RPC child is prepared once, at spawn time, under the
    session's fixed sandbox mode -- the whole systemd-run/srt chain reaches
    the real ``pi`` process before any prompt is ever sent."""
    log_dir = _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    write_sandbox_home(home)
    stub = RpcStub(tmp_path, monkeypatch)

    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"),
        BackendSettings(
            get_sandbox_context=session_sandbox_context(home),
            permission_mode=PermissionMode.UNRESTRICTED,
            sandbox=SandboxLimits(),
            env=dict(os.environ),
        ),
        name="named",
    )

    stub.wait_for("starts.jsonl")
    assert (log_dir / "systemd-run").exists()
    assert (log_dir / "srt").exists()
    backend.close()


def test_open_spawns_the_rpc_child_under_the_environment_given_at_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real spawned Pi RPC child process sees exactly the env given at
    open -- never a silent fallback to the test process's own environment."""
    stub = RpcStub(tmp_path, monkeypatch)
    fixed_env = {**os.environ, "ONLY_FOR_THIS_SESSION": "fixed-at-open"}
    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"),
        BackendSettings(get_sandbox_context=unavailable_sandbox_context, env=fixed_env),
    )

    started = stub.wait_for("starts.jsonl")

    assert started[0]["env"] == fixed_env
    backend.close()


def test_fork_spawns_the_replacement_under_the_same_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forking a session spawns its replacement Pi RPC child under the exact
    same environment fixed at open, never the ambient process's own."""
    stub = RpcStub(tmp_path, monkeypatch)
    fixed_env = {**os.environ, "ONLY_FOR_THIS_SESSION": "fixed-at-open"}
    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"),
        BackendSettings(get_sandbox_context=unavailable_sandbox_context, env=fixed_env),
    )

    stub.wait_for("starts.jsonl")

    child = backend.fork()

    started = stub.wait_for("starts.jsonl", count=2)
    assert started[1]["env"] == fixed_env
    backend.close()
    child.close()


def test_ephemeral_host_ask_spawns_the_rpc_child_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ephemeral, one-shot ask (the shape a free/explicit-agent ``ask`` opens)
    reaches the real sandboxed spawn through the full ``AglSessionHost`` ->
    ``SessionService`` -> backend chain -- not only when a test opens the
    backend directly -- proving the mode a one-shot session opens under
    actually governs its Pi RPC child."""
    log_dir = _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    write_sandbox_home(home)
    RpcStub(tmp_path, monkeypatch)

    host = AglSessionHost(
        SessionService(
            lambda request: PiRpcSessionBackend.open(
                request.agent,
                BackendSettings(
                    get_sandbox_context=session_sandbox_context(home),
                    permission_mode=request.permission_mode,
                    sandbox=request.sandbox,
                    env=request.env,
                ),
            )
        )
    )

    answer = host.with_ephemeral(
        AgentPi("provider", "model", "high"),
        "Rpc",
        lambda handle: host.ask(handle, "hi"),
        single_prompt=True,
        permission_mode=PermissionMode.UNRESTRICTED,
        sandbox=SandboxLimits(),
        env=dict(os.environ),
    )

    assert answer == "answer"
    assert (log_dir / "systemd-run").exists()
    assert (log_dir / "srt").exists()


def test_open_prepare_failure_unavailable_becomes_a_session_host_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox backend that cannot run at all -- no ``systemd-run``/``srt``
    reachable -- is a session lifecycle failure, never a bare spawn of an
    unsandboxed child.

    ``shutil.which`` is patched directly (rather than relying on the test
    machine's own ``PATH``) so this fails the same way whether or not those
    binaries happen to be installed.
    """
    stub = RpcStub(tmp_path, monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: None)
    home = tmp_path / "home"
    write_sandbox_home(home)  # Settings would resolve if the backend were ever reached.

    with pytest.raises(SessionHostError) as raised:
        PiRpcSessionBackend.open(
            AgentPi("provider", "model", "high"),
            BackendSettings(
                get_sandbox_context=session_sandbox_context(home),
                permission_mode=PermissionMode.UNRESTRICTED,
                sandbox=SandboxLimits(),
                env={},
            ),
        )
    assert raised.value.operation == "open"
    assert stub.records("starts.jsonl") == []


def test_open_prepare_failure_no_settings_becomes_a_session_host_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox backend that is available but has no resolvable settings file
    is likewise a session lifecycle failure, never a bare spawn.

    Installs the shared transparent shims so ``srt`` is deterministically
    reachable regardless of the test machine's own ``PATH``, then leaves no
    settings file for it to find.
    """
    _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    stub = RpcStub(tmp_path, monkeypatch)
    home = tmp_path / "home"  # No `.agm/sandbox/default.json` written.

    with pytest.raises(SessionHostError) as raised:
        PiRpcSessionBackend.open(
            AgentPi("provider", "model", "high"),
            BackendSettings(
                get_sandbox_context=session_sandbox_context(home),
                permission_mode=PermissionMode.UNRESTRICTED,
                sandbox=SandboxLimits(),
                env=dict(os.environ),
            ),
        )
    assert raised.value.operation == "open"
    assert stub.records("starts.jsonl") == []


def _sandboxed_settings(home: Path) -> BackendSettings:
    return BackendSettings(
        get_sandbox_context=session_sandbox_context(home),
        permission_mode=PermissionMode.UNRESTRICTED,
        sandbox=SandboxLimits(),
        env=dict(os.environ),
    )


def test_close_and_fork_replacement_remove_their_sandbox_settings_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each live Pi process keeps its own prepared settings file until that process closes."""
    _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    temp = merged_settings_tempdir(home, home, monkeypatch)
    RpcStub(tmp_path, monkeypatch)

    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"), _sandboxed_settings(home)
    )
    assert len(list(temp.iterdir())) == 1

    child = backend.fork()
    assert len(list(temp.iterdir())) == 2

    backend.close()
    assert len(list(temp.iterdir())) == 1
    child.close()
    assert list(temp.iterdir()) == []


def test_spawn_removes_the_sandbox_settings_file_when_popen_itself_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spawn failure after a successful sandbox preparation still releases the preparation."""
    _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    temp = merged_settings_tempdir(home, home, monkeypatch)

    def fail_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        raise OSError("no such file")

    monkeypatch.setattr(subprocess, "Popen", fail_popen)

    with pytest.raises(SessionHostError) as raised:
        PiRpcSessionBackend.open(AgentPi("provider", "model", "high"), _sandboxed_settings(home))
    assert raised.value.operation == "open"
    assert list(temp.iterdir()) == []


def test_close_releases_resources_without_retrying_a_failed_cleanup_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_transparent_sandbox_shims(tmp_path / "shims", monkeypatch)
    home = tmp_path / "home"
    temp = merged_settings_tempdir(home, home, monkeypatch)
    stub = RpcStub(tmp_path, monkeypatch)
    cleanups: list[list[str]] = []

    def missing_helper(cmd: list[str], **kwargs: object) -> None:
        cleanups.append(cmd)
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(subprocess, "run", missing_helper)
    fds = open_fd_count()
    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"), _sandboxed_settings(home)
    )
    pid = stub.pids()[0]

    with pytest.raises(FileNotFoundError):
        backend.close()
    assert_exited(pid)
    assert open_fd_count() == fds
    assert list(temp.iterdir()) == []
    assert [cmd[0] for cmd in cleanups] == ["systemctl"]

    backend.close()
    assert len(cleanups) == 1


def test_close_retries_after_an_interrupt_before_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    pid = stub.pids()[0]
    sent: list[bool] = []

    def started(code: object, offset: int) -> None:
        if not sent:
            sent.append(True)
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)

    with (
        signal_handler(signal.SIGINT, _interrupt),
        monitoring(rpc._terminate.__code__, {sys.monitoring.events.PY_START: started}),
        pytest.raises(KeyboardInterrupt),
    ):
        backend.close()
    assert_alive(pid)

    backend.close()
    assert_exited(pid)


def test_release_inherited_closes_only_descriptor_copies_of_the_live_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    pid = int(str(stub.wait_for("starts.jsonl")[0]["pid"]))
    # The test plays the process's real owner, so it reaches the backend's private child.
    child = backend._child
    assert child is not None
    owner_stdin = os.dup(child.stdin.fileno())
    try:
        backend.release_inherited()
        backend.close()
        child.process.kill()
        child.process.wait()

        assert os.waitpid(pid, os.WNOHANG) == (0, 0)
        with pytest.raises(SessionHostError):
            backend.ask(SessionAskRequest("question"))
    finally:
        os.close(owner_stdin)
        status = reap_child(pid)
    assert status == 0


def test_release_inherited_after_close_is_harmless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    backend.close()

    backend.release_inherited()


def test_portable_clones_in_a_temporary_process_and_leaves_the_parent_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    backend.ask(SessionAskRequest("before"))
    parent_pid = int(str(stub.wait_for("starts.jsonl")[0]["pid"]))

    backend.portable()

    starts = stub.records("starts.jsonl")
    assert len(starts) == 2
    assert option_value(starts[1]["argv"], "--session-id") == "root"
    assert_exited(int(str(starts[1]["pid"])))
    os.kill(parent_pid, 0)
    # The parent only reports its session id; the temporary process clones.
    assert command_types(stub)[-4:] == ["get_state", "get_state", "clone", "get_state"]
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    assert len(stub.records("starts.jsonl")) == 2
    backend.close()
    assert_exited(parent_pid)


def test_a_failed_portable_closes_the_temporary_process_and_leaves_the_parent_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled = {"id": "$id", "type": "response", "command": "clone", "success": True}
    stub = RpcStub(tmp_path, monkeypatch, {"clone": [{**cancelled, "data": {"cancelled": True}}]})
    backend = open_backend()
    parent_pid = int(str(stub.wait_for("starts.jsonl")[0]["pid"]))

    with pytest.raises(SessionHostError):
        backend.portable()

    starts = stub.records("starts.jsonl")
    assert len(starts) == 2
    assert_exited(int(str(starts[1]["pid"])))
    os.kill(parent_pid, 0)
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    backend.close()


def test_materialize_spawns_a_process_resuming_the_cloned_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    fixed_env = {**os.environ, "ONLY_FOR_THIS_SESSION": "fixed-at-open"}
    backend = PiRpcSessionBackend.open(
        AgentPi("provider", "model", "high"),
        BackendSettings(get_sandbox_context=unavailable_sandbox_context, env=fixed_env),
    )
    snapshot = backend.portable()

    child = snapshot.materialize()

    started = stub.wait_for("starts.jsonl", 3)
    assert started[2]["session"] == "child"
    assert option_value(started[2]["argv"], "--session-id") == "child"
    assert started[2]["env"] == fixed_env
    assert child.ask(SessionAskRequest("child")).content == "answer"
    assert backend.ask(SessionAskRequest("parent")).content == "answer"
    # Every materialization is an independent process.
    other = snapshot.materialize()
    assert stub.wait_for("starts.jsonl", 4)[3]["pid"] != started[2]["pid"]
    for live in (backend, child, other):
        live.close()


def test_portable_of_a_closed_session_is_a_session_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    backend.close()

    with pytest.raises(SessionHostError):
        backend.portable()


_CHAT_ARGV = ["pi", "--session-id", "root", "--provider", "provider", "--model", "model"]


def _chat_terminal(
    monkeypatch: pytest.MonkeyPatch, during: object = None, *, status: int = 0
) -> list[list[str]]:
    """Stand in for the terminal hand-over; run *during* while the chat holds the terminal."""
    chats: list[list[str]] = []

    def foreground(argv: list[str], **_options: object) -> int:
        chats.append(argv)
        if callable(during):
            during()
        return status

    monkeypatch.setattr("agnette.core.process.run_foreground_ignoring_signals", foreground)
    return chats


def test_chat_hands_the_session_to_the_terminal_and_resumes_it_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    pid = cast(int, stub.wait_for("starts.jsonl")[0]["pid"])
    chats = _chat_terminal(monkeypatch, lambda: assert_exited(pid))

    backend.chat("hello")

    assert chats == [[*_CHAT_ARGV, "--thinking", "high", "--", "hello"]]
    resumed = stub.wait_for("starts.jsonl", count=2)[1]
    assert option_value(resumed["argv"], "--session-id") == "root"
    assert backend.ask(SessionAskRequest("again")).content == "answer"
    backend.close()


def test_a_failed_chat_still_resumes_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    _chat_terminal(monkeypatch, status=3)

    with pytest.raises(SessionAskError) as failure:
        backend.chat("hello")

    assert (failure.value.cause, failure.value.exit_code) == ("nonzero_exit", 3)
    assert backend.ask(SessionAskRequest("again")).content == "answer"
    assert len(stub.records("starts.jsonl")) == 2
    backend.close()


def test_a_session_that_cannot_be_resumed_after_a_chat_is_left_terminated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = RpcStub(tmp_path, monkeypatch)
    backend = open_backend()
    another = {"id": "$id", "type": "response", "command": "get_state", "success": True}
    another["data"] = {"sessionId": "another", "isStreaming": False}
    script = json.dumps({"actions": {"get_state": [another]}, "stats": None})
    _chat_terminal(monkeypatch, lambda: (stub.root / "script.json").write_text(script))

    with pytest.raises(SessionHostError) as failure:
        backend.chat("hello")
    with pytest.raises(SessionHostError) as later:
        backend.chat("again")

    assert failure.value.operation == later.value.operation == "chat"
    for start in stub.records("starts.jsonl"):
        assert_exited(cast(int, start["pid"]))
