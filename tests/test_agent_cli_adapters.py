"""Unit tests for CLI-backed agent session adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from agnette.agent.session.cli_adapters import open_cli_session
from agnette.agent.session.protocol import (
    SessionAskError,
    SessionAskRequest,
    SessionHostError,
)
from agnette.agent.session.service import SessionService
from agnette.agent.spec import AgentCommand, SessionTransport
from tests._agent_cli_helpers import AgentOutput, FakeAgentCli, open_cli_backend
from tests._agl_helpers import unavailable_sandbox_context
from tests._timeouts import DEADLOCK_TIMEOUT


def _open(command: str, *, name: str = "", env: dict[str, str] | None = None) -> Any:
    return open_cli_backend(AgentCommand(command), name=name, env=env)


def _command_service() -> SessionService:
    return SessionService(
        lambda request: open_cli_session(
            request, idle_timeout=None, get_sandbox_context=unavailable_sandbox_context
        )
    )


def _non_prompt_args(argv: list[str]) -> list[str]:
    return [arg for arg in argv if not arg.startswith("@")]


def test_open_requires_a_well_formed_command() -> None:
    with pytest.raises(SessionHostError) as raised:
        _open('runner "unterminated %{SESSION_ID}')

    assert raised.value.operation == "open"


def test_open_requires_a_session_id_placeholder() -> None:
    with pytest.raises(SessionHostError) as raised:
        _open("runner --quiet")

    assert raised.value.operation == "open"


def test_single_prompt_command_session_does_not_require_a_session_id_placeholder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("answer")])
    service = _command_service()

    response = service.with_ephemeral(
        AgentCommand("runner --quiet"),
        SessionTransport.CLI,
        lambda handle: service.ask(handle, SessionAskRequest(prompt="question")),
        single_prompt=True,
        env=cli.env,
    )

    assert response.content == "answer"
    [call] = cli.calls
    assert _non_prompt_args(call.argv) == ["runner", "--quiet"]
    assert call.prompt == "question"


def test_a_single_prompt_gets_a_session_id_of_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The placeholder never takes a ``SESSION_ID`` variable of the environment."""
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    backend = open_cli_backend(
        AgentCommand("runner %{SESSION_ID}"),
        single_prompt=True,
        env={**cli.env, "SESSION_ID": "of-the-host"},
    )

    backend.ask(SessionAskRequest(prompt="question"))

    [call] = cli.calls
    UUID(call.argv[1])
    assert call.env["SESSION_ID"] == "of-the-host"


def test_ephemeral_command_session_without_placeholder_serves_independent_prompts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()] * 2)
    service = _command_service()

    def action(handle: str) -> bool:
        service.ask(handle, SessionAskRequest(prompt="first"))
        service.ask(handle, SessionAskRequest(prompt="second"))
        return service.continues_conversation(handle)

    continues = service.with_ephemeral(
        AgentCommand("runner --quiet"),
        SessionTransport.CLI,
        action,
        single_prompt=False,
        env=cli.env,
    )

    assert continues is False
    assert [_non_prompt_args(call.argv) for call in cli.calls] == [["runner", "--quiet"]] * 2
    assert [call.prompt for call in cli.calls] == ["first", "second"]


def test_ephemeral_command_session_with_placeholder_continues_its_conversation() -> None:
    service = _command_service()

    continues = service.with_ephemeral(
        AgentCommand("runner --session %{SESSION_ID}"),
        SessionTransport.CLI,
        service.continues_conversation,
        env={},
    )

    assert continues is True


def test_open_converts_malformed_placeholder_to_an_open_error() -> None:
    with pytest.raises(SessionHostError) as raised:
        _open("runner --session=%{SESSION_ID} --invalid=%{")

    assert raised.value.operation == "open"


def test_open_does_not_accept_an_escaped_session_id_placeholder() -> None:
    with pytest.raises(SessionHostError) as raised:
        _open(r"runner --session='\%{SESSION_ID}'")

    assert raised.value.operation == "open"


def test_ask_preserves_interpolation_failures_as_ask_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGM_SESSION_TEST_MISSING", raising=False)
    backend = _open("runner --session=%{SESSION_ID} --option=%{AGM_SESSION_TEST_MISSING}")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    assert raised.value.cause == "interpolation_failure"
    assert raised.value.call_info.argv == [
        "runner",
        "--session=%{SESSION_ID}",
        "--option=%{AGM_SESSION_TEST_MISSING}",
    ]


def test_open_rejects_a_backend_visible_name() -> None:
    with pytest.raises(SessionHostError) as raised:
        _open("runner --session %{SESSION_ID}", name="named")

    assert raised.value.operation == "open"


def test_asks_reuse_one_underlying_id_with_a_symmetric_command_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("one"), AgentOutput("two")])
    backend = _open("runner --session %{SESSION_ID}")

    first = backend.ask(SessionAskRequest(prompt="first"))
    second = backend.ask(SessionAskRequest(prompt="second"))

    assert (first.content, second.content) == ("one", "two")
    started, resumed = (_non_prompt_args(call.argv) for call in cli.calls)
    assert started == resumed
    assert started[:2] == ["runner", "--session"]
    UUID(started[2])


def test_ask_runs_the_process_under_the_environment_fixed_at_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGM_SESSION_TEST_HOST_ONLY", "host")
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    backend = _open("runner --session %{SESSION_ID}", env={"CHOSEN": "this", **cli.env})

    backend.ask(SessionAskRequest(prompt="question"))

    assert [call.env for call in cli.calls] == [{"CHOSEN": "this", **cli.env}]


def test_ask_runs_the_process_under_an_explicitly_empty_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``env = {}`` at open means an empty environment, never the AgM process's own."""
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    backend = _open(f"'{cli.bin / 'runner'}' --session %{{SESSION_ID}}", env={})

    backend.ask(SessionAskRequest(prompt="question"))

    assert [call.env for call in cli.calls] == [{}]


def test_ask_interpolates_mixed_prompt_session_and_escaped_placeholders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    backend = _open(
        r"runner --session=%{SESSION_ID} --literal='\%{SESSION_ID}' "
        "--input=%{PROMPT_FILE}",
    )

    backend.ask(SessionAskRequest(prompt="question"))

    [call] = cli.calls
    _, session, literal, prompt_file = call.argv
    UUID(session.removeprefix("--session="))
    assert literal == "--literal=%{SESSION_ID}"
    assert call.prompt == "question"
    assert not Path(prompt_file.removeprefix("--input=")).exists()


def test_ask_reports_the_diagnostics_of_a_failed_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stderr = "runner failure " * 50
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("partial answer", 2, stderr)])
    backend = _open("runner --session %{SESSION_ID}")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    error = raised.value
    assert error.cause == "nonzero_exit"
    assert error.exit_code == error.call_info.exit_code == 2
    assert stderr.endswith(error.stderr_tail)
    assert 0 < len(error.stderr_tail) < len(stderr)
    assert error.elapsed == error.call_info.elapsed > 0
    [call] = cli.calls
    assert error.call_info.argv == call.argv
    assert error.call_info.prompt_via_stdin is False


def test_ask_reports_an_agent_that_cannot_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [], installed=False)
    backend = _open("runner --session %{SESSION_ID}")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    error = raised.value
    assert error.cause == "spawn_failure"
    assert error.exit_code is error.call_info.exit_code is None
    assert "runner" in error.stderr_tail
    assert error.call_info.argv[:2] == ["runner", "--session"]


def test_ask_reports_an_agent_that_goes_silent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pass_time: Callable[[float], None]
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("", None, "still thinking")])
    backend = open_cli_backend(
        AgentCommand("runner --session %{SESSION_ID}"), idle_timeout=DEADLOCK_TIMEOUT
    )

    with pytest.raises(SessionAskError) as raised:
        backend.ask(
            SessionAskRequest(
                prompt="question", output_callback=lambda *_args, **_: pass_time(DEADLOCK_TIMEOUT)
            )
        )

    assert raised.value.cause == "timeout"
    assert raised.value.stderr_tail == "still thinking"


@contextmanager
def _failing_unlink(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Path]]:
    """Make each file removal raise after removing the file; yield the removed paths."""
    removed: list[Path] = []
    unlink = Path.unlink

    def failing_unlink(path: Path, missing_ok: bool = False) -> None:
        unlink(path, missing_ok)
        removed.append(path)
        raise OSError("cleanup failed")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", failing_unlink)
        yield removed


def _assert_cleaned(removed: list[Path]) -> None:
    assert removed
    assert not any(path.exists() for path in removed)


def test_ask_preserves_failed_process_diagnostics_when_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("partial answer", 2, "runner failure")])
    backend = _open("runner --session %{SESSION_ID}")

    with _failing_unlink(monkeypatch) as removed, pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    assert raised.value.cause == "nonzero_exit"
    assert raised.value.exit_code == 2
    assert raised.value.stderr_tail == "runner failure"
    _assert_cleaned(removed)


def test_an_answer_that_is_not_utf8_is_a_protocol_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput(b"ok \xff bad")])
    backend = _open("runner --session %{SESSION_ID}")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    assert raised.value.cause == "protocol_failure"


def test_a_stderr_that_is_not_utf8_has_no_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("", 1, b"\xff bad")])
    backend = _open("runner --session %{SESSION_ID}")

    with pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    assert raised.value.cause == "nonzero_exit"
    assert raised.value.stderr_tail == ""


def test_ask_preserves_an_interpolation_failure_when_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGM_SESSION_TEST_MISSING", raising=False)
    backend = _open("runner --session=%{SESSION_ID} --option=%{AGM_SESSION_TEST_MISSING}")

    with _failing_unlink(monkeypatch) as removed, pytest.raises(SessionAskError) as raised:
        backend.ask(SessionAskRequest(prompt="question"))

    assert raised.value.cause == "interpolation_failure"
    _assert_cleaned(removed)


def test_ask_cleans_up_after_an_interrupt_without_masking_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput("", None, "started")])
    backend = _open("runner --session %{SESSION_ID}")

    def interrupt(*_args: object, **_metadata: object) -> None:
        raise KeyboardInterrupt

    with _failing_unlink(monkeypatch) as removed, pytest.raises(KeyboardInterrupt):
        backend.ask(SessionAskRequest(prompt="question", output_callback=interrupt))

    _assert_cleaned(removed)


def test_ask_surfaces_cleanup_failure_after_a_successful_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()])
    backend = _open("runner --session %{SESSION_ID}")

    with _failing_unlink(monkeypatch) as removed, pytest.raises(OSError, match="cleanup failed"):
        backend.ask(SessionAskRequest(prompt="question"))

    _assert_cleaned(removed)


def test_reset_mints_a_new_underlying_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cli = FakeAgentCli(monkeypatch, tmp_path, [AgentOutput()] * 2)
    backend = _open("runner --session %{SESSION_ID}")

    backend.ask(SessionAskRequest(prompt="first"))
    backend.reset()
    backend.ask(SessionAskRequest(prompt="second"))

    first, second = cli.calls
    assert first.argv[2] != second.argv[2]


@pytest.mark.parametrize(
    ("operation", "invoke"),
    [
        ("compact", lambda service, handle: service.compact(handle)),
        ("fork", lambda service, handle: service.fork(handle)),
        ("stats", lambda service, handle: service.stats(handle)),
        ("set-name", lambda service, handle: service.set_name(handle, "renamed")),
    ],
)
def test_unsupported_operations_are_rejected_by_the_session_service(
    operation: str,
    invoke: object,
) -> None:
    service = _command_service()
    handle = service.open(
        AgentCommand("runner --session %{SESSION_ID}"), SessionTransport.CLI, env={}
    )

    if not callable(invoke):
        raise AssertionError("test operation must be callable")
    with pytest.raises(SessionHostError) as raised:
        invoke(service, handle)

    assert raised.value.operation == operation
