"""CLI-backed implementations of agent session backends."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Generic, Self, TypeVar, assert_never, cast
from uuid import uuid4

from agnette.agent import runner
from agnette.agent.output_schema import unwrap_native_output
from agnette.agent.runner import (
    PromptDelivery,
    cleanup_temp_files,
    prompt_run_result_error,
    result_stderr_tail,
)
from agnette.agent.session.command_rules import command_session_rules
from agnette.agent.session.protocol import (
    BackendSettings,
    PortableBackend,
    PortableSession,
    SandboxFixture,
    SessionAskError,
    SessionAskRequest,
    SessionAskResponse,
    SessionBackend,
    SessionHostError,
    SessionOpenRequest,
    SessionOperation,
    SessionOperations,
    unsupported_operation,
)
from agnette.agent.spec import AgentClaude, AgentCodex, AgentCommand, AgentPi
from agnette.agent.spec_defaults import AgentConfig, prompt_env
from agnette.agent.stream import (
    ClaudeOutputStream,
    CodexOutputStream,
    claude_schema_unmet,
    decode_claude_stream_json,
)
from agnette.agent.transport import (
    AgentCallInfo,
    AgentOutputCallback,
    AgentTransportFailureCause,
    stderr_tail,
    unreadable_output,
)
from agnette.core.cleanup import preserve_primary_error
from agnette.sandbox.prepare import SandboxContext, sandbox_run_for
from agnette.sandbox.request import PreparedSandboxCommand
from agnette.util.interp import InterpolationError
from agnette.util.unicode import loads_json


@dataclass(slots=True)
class _CommandSession:
    """The command and underlying id held by an open command session."""

    command: list[str]
    session_id: str


_SessionAgentT = TypeVar("_SessionAgentT", AgentClaude, AgentPi)


@dataclass(slots=True)
class _SessionIdCliState(Generic[_SessionAgentT]):
    """The common local lifecycle state for a CLI session with a generated id."""

    agent: _SessionAgentT
    session_id: str
    name: str
    single_prompt: bool
    started: bool = False


@dataclass(slots=True)
class _CodexSession:
    """The state needed to start or resume a Codex CLI transcript."""

    agent: AgentCodex
    single_prompt: bool
    session_id: str | None = None
    started: bool = False


def _creation_not_launched(error: SessionAskError) -> bool:
    """Whether an initial ask failed before a transcript process could start."""
    return error.cause in {"spawn_failure", "sandbox_failure", "interpolation_failure"}


def open_cli_session(
    request: SessionOpenRequest,
    *,
    idle_timeout: float | None,
    get_sandbox_context: Callable[[], SandboxContext],
    agent_config: AgentConfig | None = None,
) -> SessionBackend:
    """Open the CLI session backend for *request*'s agent variant."""
    settings = BackendSettings(
        idle_timeout=idle_timeout,
        get_sandbox_context=get_sandbox_context,
        permission_mode=request.permission_mode,
        sandbox=request.sandbox,
        env=prompt_env(request.agent, request.env, agent_config),
    )
    name = request.name
    single_prompt = request.single_prompt
    match request.agent:
        case AgentCommand() as command:
            return AgentCommandSessionBackend.open(
                command,
                settings,
                ephemeral=request.ephemeral,
                name=name,
                single_prompt=single_prompt,
            )
        case AgentClaude() as claude:
            return ClaudeCliSessionBackend.open(
                claude, settings, name=name, single_prompt=single_prompt
            )
        case AgentCodex() as codex:
            return CodexCliSessionBackend.open(
                codex, settings, name=name, single_prompt=single_prompt
            )
        case AgentPi() as pi:
            return PiCliSessionBackend.open(pi, settings, name=name, single_prompt=single_prompt)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


class _CliPromptBackend(SandboxFixture):
    """Shared prepared-runner boundary for CLI session implementations."""

    continues_conversation = True

    @property
    def operations(self) -> SessionOperations:
        """Every CLI backend chats; backends with more native operations override this."""
        return SessionOperations(chat=self.chat)

    @abstractmethod
    def chat(self, prompt: str) -> None:
        """Hand the terminal to the agent on this session's conversation, sending *prompt*."""

    def portable(self) -> PortableSession:
        """Unsupported unless the backend forks natively."""
        raise unsupported_operation(SessionOperation.FORK)

    def close(self) -> None:
        """Nothing to release: a CLI session holds only local state between prompts."""

    def release_inherited(self) -> None:
        """Nothing to drop: a CLI session holds no descriptors between prompts."""

    def _run_prompt(
        self,
        prompt: str,
        command: list[str],
        *,
        delivery: PromptDelivery,
        session_id: str | None = None,
        output_callback: "AgentOutputCallback | None" = None,
        stdout_callback: Callable[[str], None] | None = None,
        stdout_finalizer: Callable[[], None] | None = None,
        decode_stdout: Callable[[str], str] | None = None,
        reported_failure: Callable[[str], _ReportedFailure | None] | None = None,
        schema_unmet: Callable[[str], bool] | None = None,
        stdout_to_file: bool = False,
        output_schema: str | None = None,
        interactive: bool = False,
    ) -> SessionAskResponse:
        """Run one prepared prompt and translate process failures for sessions.

        *reported_failure* reads the failure an agent reported on stdout before
        exiting nonzero; it replaces the stderr tail when present. *schema_unmet*
        recognizes a nonzero exit that only reports an answer not matching
        *output_schema*, which is decoded as a reply. *interactive* hands the
        terminal to the agent, capturing nothing.
        """
        permission_mode = self._settings.permission_mode
        temp_files: list[Path] = []
        with preserve_primary_error(
            lambda: cleanup_temp_files(temp_files), label="Temporary prompt cleanup"
        ):
            if output_schema is not None:
                if command[0] == "codex":
                    with NamedTemporaryFile(
                        "w", encoding="utf-8", delete=False, suffix=".json"
                    ) as handle:
                        temp_files.append(Path(handle.name))
                        handle.write(output_schema)
                    command = [*command[:-1], "--output-schema", handle.name, command[-1]]
                else:
                    # JSON escapes keep schema text out of runner interpolation.
                    command = [*command, "--json-schema", output_schema.replace("%", r"\u0025")]
                    if "--output-format" not in command:
                        command.extend(("--output-format", "json"))
            try:
                prepared = runner.prepare_rendered_prompt_run(
                    prompt,
                    runner=command,
                    temp_files=temp_files,
                    env=self._settings.env,
                    delivery=delivery,
                    session_id=session_id,
                    sandbox=sandbox_run_for(
                        self._settings.sandbox, self._settings.get_sandbox_context
                    ),
                    pty=interactive,
                )
                result = runner.run_prepared_prompt_result(
                    prepared,
                    idle_timeout=self._settings.idle_timeout,
                    interactive=interactive,
                    stdout_callback=stdout_callback,
                    stdout_to_file=stdout_to_file,
                    stderr_callback=(
                        None
                        if output_callback is None
                        else lambda text: output_callback("stderr", text)
                    ),
                )
            except InterpolationError as exc:
                raise SessionAskError(
                    cause="interpolation_failure",
                    exit_code=None,
                    stderr_tail=str(exc),
                    elapsed=0.0,
                    call_info=AgentCallInfo(
                        argv=command.copy(),
                        prompt_via_stdin=delivery is PromptDelivery.STDIN,
                        elapsed=0.0,
                        exit_code=None,
                        sandboxed=False,
                        permission_mode=permission_mode.value,
                    ),
                ) from exc
            if stdout_finalizer is not None:
                stdout_finalizer()
            failure = prompt_run_result_error(result)
            if failure and not (
                schema_unmet is not None
                and failure.cause == "nonzero_exit"
                and schema_unmet(result.stdout.text_or_note("agent output")[0])
            ):
                reported = (
                    reported_failure(result.stdout.text_or_note("agent output")[0])
                    if reported_failure is not None and failure.cause == "nonzero_exit"
                    else None
                )
                raise SessionAskError(
                    cause=failure.cause,
                    exit_code=failure.result.returncode,
                    stderr_tail=(
                        result_stderr_tail(failure.result)
                        if reported is None
                        else stderr_tail(reported.reason)
                    ),
                    elapsed=failure.result.elapsed,
                    call_info=AgentCallInfo(
                        argv=prepared.argv.copy(),
                        prompt_via_stdin=prepared.prompt_via_stdin,
                        elapsed=failure.result.elapsed,
                        exit_code=failure.result.returncode,
                        # A prepared but never-started sandbox (preparation
                        # failed) never actually ran the call under the
                        # sandbox: this must reflect what happened, not
                        # merely what was requested.
                        sandboxed=isinstance(prepared.sandbox, PreparedSandboxCommand),
                        permission_mode=permission_mode.value,
                    ),
                    detail=failure.detail,
                    server_overloaded=reported is not None and reported.server_overloaded,
                ) from failure
            content = result.stdout.text()
            if decode_stdout is not None:
                try:
                    content = decode_stdout(content)
                except ValueError as exc:
                    raise SessionAskError(
                        cause="protocol_failure",
                        exit_code=result.returncode,
                        stderr_tail=result_stderr_tail(result),
                        elapsed=result.elapsed,
                        call_info=AgentCallInfo(
                            argv=prepared.argv.copy(),
                            prompt_via_stdin=prepared.prompt_via_stdin,
                            elapsed=result.elapsed,
                            exit_code=result.returncode,
                            sandboxed=isinstance(prepared.sandbox, PreparedSandboxCommand),
                            permission_mode=permission_mode.value,
                        ),
                        detail=str(exc),
                    ) from exc
            return SessionAskResponse(
                content=content,
                metadata={"elapsed": result.elapsed},
                call_info=AgentCallInfo(
                    argv=prepared.argv.copy(),
                    prompt_via_stdin=prepared.prompt_via_stdin,
                    elapsed=result.elapsed,
                    exit_code=result.returncode,
                    sandboxed=isinstance(prepared.sandbox, PreparedSandboxCommand),
                    permission_mode=permission_mode.value,
                ),
            )


class AgentCommandSessionBackend(_CliPromptBackend):
    """Run an ``AgentCommand`` repeatedly with its generated session id."""

    def __init__(
        self,
        session: _CommandSession,
        settings: BackendSettings,
    ) -> None:
        super().__init__(settings)
        self._session = session

    @classmethod
    def open(
        cls,
        agent: AgentCommand,
        settings: BackendSettings,
        *,
        name: str = "",
        single_prompt: bool = False,
        ephemeral: bool = False,
    ) -> Self:
        """Validate *agent*'s command and open a session over it."""
        rules = command_session_rules(agent, name=name, single_use=single_prompt or ephemeral)
        backend = cls(
            _CommandSession(command=rules.command, session_id=str(uuid4())),
            settings,
        )
        backend.continues_conversation = rules.continues_conversation
        return backend

    def ask(self, request: SessionAskRequest) -> SessionAskResponse:
        """Run the command with this session's id and the rendered prompt."""
        return self._run_prompt(
            request.prompt,
            self._session.command,
            delivery=PromptDelivery.FILE,
            session_id=self._session.session_id,
            output_callback=request.output_callback,
        )

    def chat(self, prompt: str) -> None:
        """Run the command in the foreground with this session's id and the rendered prompt.

        A command chats as it is asked: its author makes it interactive.
        """
        self._run_prompt(
            prompt,
            self._session.command,
            delivery=PromptDelivery.FILE,
            session_id=self._session.session_id,
            interactive=True,
        )

    def reset(self) -> None:
        """Replace the underlying id while retaining this backend instance."""
        self._session.session_id = str(uuid4())


class _SessionIdCliBackend(_CliPromptBackend, Generic[_SessionAgentT], ABC):
    """Common lifecycle for CLI backends that generate and retain a session id."""

    def __init__(
        self,
        session: _SessionIdCliState[_SessionAgentT],
        settings: BackendSettings,
    ) -> None:
        super().__init__(settings)
        self._session: _SessionIdCliState[_SessionAgentT] = session

    @classmethod
    def open(
        cls,
        agent: _SessionAgentT,
        settings: BackendSettings,
        *,
        name: str = "",
        single_prompt: bool = False,
    ) -> Self:
        """Allocate the id used by the backend's first prompt."""
        return cls(
            _SessionIdCliState(agent, str(uuid4()), name, single_prompt),
            settings,
        )

    def ask(self, request: SessionAskRequest) -> SessionAskResponse:
        """Start or resume this backend's transcript for one prompt."""
        session = self._session
        stream_output = request.output_callback is not None
        command = self._prompt_command(session, stream_output=stream_output)
        stdout_stream = None
        if request.output_callback is not None and isinstance(session.agent, AgentClaude):
            stdout_stream = ClaudeOutputStream(request.output_callback)
        with self._starting_transcript():
            return self._run_prompt(
                request.prompt,
                command,
                delivery=PromptDelivery.FILE,
                output_callback=request.output_callback,
                stdout_callback=None if stdout_stream is None else stdout_stream.feed,
                stdout_finalizer=None if stdout_stream is None else stdout_stream.finish,
                decode_stdout=(
                    partial(_decode_claude_reply, structured=request.output_schema is not None)
                    if isinstance(session.agent, AgentClaude)
                    and (stdout_stream is not None or request.output_schema is not None)
                    else None
                ),
                schema_unmet=(
                    claude_schema_unmet
                    if isinstance(session.agent, AgentClaude) and request.output_schema is not None
                    else None
                ),
                output_schema=request.output_schema,
            )

    def chat(self, prompt: str) -> None:
        """Start or resume this backend's transcript in the agent's terminal UI.

        A transcript the UI was to start exists only once it holds a message: a later prompt
        cannot resume one the user left empty.
        """
        command = self._chat_command(self._session)
        with self._starting_transcript():
            self._run_prompt(prompt, command, delivery=PromptDelivery.LITERAL, interactive=True)

    @contextmanager
    def _starting_transcript(self) -> Iterator[None]:
        """Count the transcript as started, unless the process that was to start it never ran."""
        session = self._session
        was_started, session.started = session.started, True
        try:
            yield
        except SessionAskError as error:
            if not was_started and _creation_not_launched(error):
                session.started = False
            raise

    def reset(self) -> None:
        """Discard the transcript while retaining this backend instance."""
        self._session.session_id = str(uuid4())
        self._session.started = False

    @abstractmethod
    def fork(self) -> SessionBackend:
        """Fork the transcript into a data-only backend, which needs no live process."""

    def portable(self) -> PortableSession:
        """The native fork is the snapshot: it holds only an id, so it crosses processes as is."""
        return PortableBackend(self.fork())

    @abstractmethod
    def _prompt_command(
        self,
        session: _SessionIdCliState[_SessionAgentT],
        *,
        stream_output: bool,
    ) -> list[str]:
        """Build the backend-specific command for the current session state."""

    @abstractmethod
    def _chat_command(self, session: _SessionIdCliState[_SessionAgentT]) -> list[str]:
        """Build the backend-specific interactive command for the current session state."""

    @classmethod
    def attach(cls, agent: _SessionAgentT, session_id: str, settings: BackendSettings) -> Self:
        """Return a backend for a transcript that already exists natively."""
        return cls(_SessionIdCliState(agent, session_id, "", False, started=True), settings)

    def _forked(self, session_id: str) -> Self:
        """Return a backend for an already-created native fork of this transcript."""
        return self.attach(self._session.agent, session_id, self._settings)

    def _unstarted_fork(self) -> Self:
        """Fork deferred local state before either transcript exists natively."""
        session = self._session
        return type(self)(
            _SessionIdCliState(
                session.agent, str(uuid4()), "", session.single_prompt, started=False
            ),
            self._settings,
        )


class ClaudeCliSessionBackend(_SessionIdCliBackend[AgentClaude]):
    """Continue Claude conversations through its CLI session flags."""

    @property
    def operations(self) -> SessionOperations:
        """Claude chats, compacts and forks natively."""
        return SessionOperations(chat=self.chat, compact=self.compact, fork=self.fork)

    def _prompt_command(
        self,
        session: _SessionIdCliState[AgentClaude],
        *,
        stream_output: bool,
    ) -> list[str]:
        permission_mode = self._settings.permission_mode
        return (
            session.agent.argv(
                permission_mode=permission_mode,
                verbose=stream_output,
                stream_output=stream_output,
            )
            if session.single_prompt
            else session.agent.session_argv(
                session.session_id,
                resume=session.started,
                name=session.name if not session.started else "",
                permission_mode=permission_mode,
                verbose=stream_output,
                stream_output=stream_output,
            )
        )

    def _chat_command(self, session: _SessionIdCliState[AgentClaude]) -> list[str]:
        return session.agent.interactive_session_argv(
            session.session_id,
            resume=session.started,
            name=session.name if not session.started else "",
            permission_mode=self._settings.permission_mode,
        )

    def compact(self, instructions: str) -> None:
        """Ask Claude to compact the current transcript and confirm the result."""
        session = self._session
        if not session.started:
            return
        prompt = "/compact" if not instructions else f"/compact {instructions}"
        response = self._run_prompt(
            prompt,
            session.agent.session_argv(
                session.session_id,
                resume=True,
                json_output=True,
                permission_mode=self._settings.permission_mode,
            ),
            delivery=PromptDelivery.LITERAL,
        )
        _require_claude_compaction_confirmation(response.content)
        session.started = True

    def fork(self) -> ClaudeCliSessionBackend:
        """Fork the current Claude transcript and return its child backend."""
        session = self._session
        if not session.started:
            return self._unstarted_fork()
        response = self._run_prompt(
            "",
            session.agent.session_argv(
                session.session_id,
                resume=True,
                fork=True,
                json_output=True,
                permission_mode=self._settings.permission_mode,
            ),
            delivery=PromptDelivery.NONE,
        )
        return self._forked(_require_claude_session_id(response.content))


class CodexCliSessionBackend(_CliPromptBackend):
    """Start and resume Codex threads, reading every turn from Codex's JSONL events.

    File capture avoids EAGAIN on large writes to nonblocking stdout pipes.
    """

    def __init__(
        self,
        session: _CodexSession,
        settings: BackendSettings,
    ) -> None:
        super().__init__(settings)
        self._session = session

    @classmethod
    def open(
        cls,
        agent: AgentCodex,
        settings: BackendSettings,
        *,
        name: str = "",
        single_prompt: bool = False,
    ) -> Self:
        """Allocate a deferred Codex session without starting a thread."""
        if name:
            raise SessionHostError("Codex CLI sessions do not support names", "open")
        return cls(
            _CodexSession(agent, single_prompt),
            settings,
        )

    def ask(self, request: SessionAskRequest) -> SessionAskResponse:
        """Start a Codex thread once, then resume its captured id.

        A failed turn is a recoverable agent failure: the ask still fails, but
        the session stays usable, resuming the announced thread when the stream
        named one and otherwise starting a fresh thread on the next ask.
        """
        session = self._session
        if session.single_prompt:
            starting = False
            command = session.agent.argv(
                permission_mode=self._settings.permission_mode, json_output=True
            )
        else:
            if session.session_id is None and session.started:
                raise SessionHostError(
                    "The first ask of this Codex session failed before Codex reported a session "
                    "id, so the session cannot continue; reset it or open a new one",
                    SessionOperation.ASK.value,
                )
            starting = session.session_id is None
            session.started = True
            command = session.agent.session_argv(
                session.session_id, permission_mode=self._settings.permission_mode
            )
        stdout_stream = (
            CodexOutputStream(request.output_callback)
            if request.output_callback is not None
            else None
        )

        def reported_failure(output: str) -> _ReportedFailure | None:
            try:
                turn = _parse_codex_jsonl(output)
            except _CodexProtocolError:
                return None
            return self._settle_failed_turn(turn, starting=starting)

        try:
            response = self._run_prompt(
                request.prompt,
                command,
                delivery=PromptDelivery.STDIN,
                stdout_to_file=True,
                output_callback=request.output_callback,
                stdout_callback=None if stdout_stream is None else stdout_stream.feed,
                stdout_finalizer=None if stdout_stream is None else stdout_stream.finish,
                reported_failure=reported_failure,
                output_schema=request.output_schema,
            )
        except SessionAskError as error:
            if starting and _creation_not_launched(error):
                session.started = False
            raise
        try:
            turn = _parse_codex_jsonl(response.content)
            if failure := self._settle_failed_turn(turn, starting=starting):
                raise _codex_ask_error(response, "nonzero_exit", failure)
            if turn.thread_id is None:
                raise _codex_violation("Codex reported no session id", response.content)
            if turn.reply is None:
                raise _CodexProtocolError("Codex ended its turn without an assistant message")
        except _CodexProtocolError as exc:
            raise _codex_ask_error(
                response, "protocol_failure", _ReportedFailure(str(exc))
            ) from exc
        if starting:
            session.session_id = turn.thread_id
        return replace(
            response,
            content=(
                turn.reply if request.output_schema is None else unwrap_native_output(turn.reply)
            ),
        )

    def chat(self, prompt: str) -> None:
        """Resume the thread in Codex's terminal UI.

        Only an ask reports the id of the thread it starts, so a chat cannot start one.
        """
        session_id = self._session.session_id
        if session_id is None:
            raise SessionHostError(
                "A Codex session can chat only after its first ask", SessionOperation.CHAT.value
            )
        self._run_prompt(
            prompt,
            self._session.agent.interactive_session_argv(
                session_id, permission_mode=self._settings.permission_mode
            ),
            delivery=PromptDelivery.LITERAL,
            interactive=True,
        )

    def _settle_failed_turn(self, turn: _CodexTurn, *, starting: bool) -> _ReportedFailure | None:
        """Keep a failed starting turn's thread resumable; return the turn's failure."""
        if turn.failure is not None and starting:
            if turn.thread_id is None:
                self._session.started = False
            else:
                self._session.session_id = turn.thread_id
        return turn.failure

    def reset(self) -> None:
        """Forget the captured thread so the next prompt starts a new one."""
        self._session.session_id = None
        self._session.started = False


class PiCliSessionBackend(_SessionIdCliBackend[AgentPi]):
    """Continue Pi conversations through its CLI session flags."""

    @property
    def operations(self) -> SessionOperations:
        """Pi's CLI chats and forks natively."""
        return SessionOperations(chat=self.chat, fork=self.fork)

    def _prompt_command(
        self,
        session: _SessionIdCliState[AgentPi],
        *,
        stream_output: bool,
    ) -> list[str]:
        del stream_output
        permission_mode = self._settings.permission_mode
        return (
            session.agent.argv(permission_mode=permission_mode)
            if session.single_prompt
            else session.agent.session_argv(
                session.session_id,
                name=session.name if not session.started else "",
                permission_mode=permission_mode,
            )
        )

    def _chat_command(self, session: _SessionIdCliState[AgentPi]) -> list[str]:
        return session.agent.interactive_session_argv(
            session.session_id,
            name=session.name if not session.started else "",
            permission_mode=self._settings.permission_mode,
        )

    def fork(self) -> PiCliSessionBackend:
        """Snapshot this transcript natively and return the live child backend."""
        session = self._session
        if not session.started:
            return self._unstarted_fork()
        child_id = str(uuid4())
        self._run_prompt(
            "",
            session.agent.session_argv(
                child_id,
                fork_from=session.session_id,
                permission_mode=self._settings.permission_mode,
            ),
            delivery=PromptDelivery.NONE,
        )
        return self._forked(child_id)


def _require_claude_compaction_confirmation(output: str) -> None:
    """Require Claude's JSON result to confirm a successful compaction."""
    payload = _json_object(output, operation=SessionOperation.COMPACT)
    if payload.get("is_error") is not False:
        reason = payload.get("result")
        raise SessionHostError(
            "Claude did not confirm session compaction"
            + (f": {reason}" if isinstance(reason, str) and reason else ""),
            SessionOperation.COMPACT.value,
        )


def _require_claude_session_id(output: str) -> str:
    """Extract the new session id from Claude's JSON fork result."""
    payload = _json_object(output, operation=SessionOperation.FORK)
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise SessionHostError(
            unreadable_output("claude", "Claude did not report the fork's session id", output),
            SessionOperation.FORK.value,
        )
    return session_id


@dataclass(frozen=True, slots=True)
class _ReportedFailure:
    """A failure the agent reported in its own output."""

    reason: str
    server_overloaded: bool = False


@dataclass(frozen=True, slots=True)
class _CodexTurn:
    """What one Codex JSONL stream reported: its thread, last reply, and failure."""

    thread_id: str | None
    reply: str | None
    failure: _ReportedFailure | None


#: Codex events whose ``error`` object fails the turn (``task_complete`` only when non-null).
_CODEX_FAILURE_EVENTS = frozenset({"turn.failed", "task_complete"})


def _parse_codex_jsonl(output: str) -> _CodexTurn:
    """Validate Codex's JSONL event stream and summarize its turn.

    The stream belongs to Codex, not to AgM, so unrecognized event types are
    ignored rather than rejected; a malformed stream raises. The first
    failure event wins; a rollout-style ``event_msg`` is read through its
    ``payload``.
    """
    thread_id: str | None = None
    reply: str | None = None
    failure: _ReportedFailure | None = None
    for line in output.split("\n"):
        if not line.strip():
            continue
        try:
            event = loads_json(line)
        except json.JSONDecodeError as exc:
            raise _codex_violation("Codex printed a line that is not JSON", line) from exc
        if not isinstance(event, dict):
            raise _codex_violation("Codex printed an event that is not an object", line)
        event_object = cast(dict[str, object], event)
        payload = event_object.get("payload")
        if event_object.get("type") == "event_msg" and isinstance(payload, dict):
            event_object = cast(dict[str, object], payload)
        event_type = event_object.get("type")
        if not isinstance(event_type, str):
            raise _codex_violation("Codex printed an event without a type", line)
        if event_type == "thread.started":
            candidate = event_object.get("thread_id")
            if thread_id is not None or not isinstance(candidate, str) or not candidate:
                raise _codex_violation("Codex reported an invalid or second thread id", line)
            thread_id = candidate
        elif event_type in _CODEX_FAILURE_EVENTS:
            error = event_object.get("error")
            if failure is None and (event_type == "turn.failed" or error is not None):
                failure = _codex_failure(error)
        elif event_type == "item.completed":
            item = event_object.get("item")
            if not isinstance(item, dict):
                raise _codex_violation("Codex reported a completed item without a type", line)
            item_object = cast(dict[str, object], item)
            item_type = item_object.get("type")
            if not isinstance(item_type, str):
                raise _codex_violation("Codex reported a completed item without a type", line)
            if item_type == "agent_message":
                text = item_object.get("text")
                if not isinstance(text, str):
                    raise _codex_violation("Codex reported an assistant message without text", line)
                reply = text
    return _CodexTurn(thread_id, reply, failure)


def _codex_failure(error: object) -> _ReportedFailure:
    """Return the reason and overload state of a Codex failure event's ``error``."""
    error_object = cast(dict[str, object], error) if isinstance(error, dict) else {}
    message = error_object.get("message")
    info = error_object.get("codex_error_info")
    return _ReportedFailure(
        message
        if isinstance(message, str) and message
        else "Codex reported a failed turn without a reason",
        # Unit variants serialize as a string, data-carrying ones as a one-key object.
        server_overloaded=info == "server_overloaded"
        or (isinstance(info, dict) and "server_overloaded" in info),
    )


def _codex_ask_error(
    response: SessionAskResponse, cause: AgentTransportFailureCause, failure: _ReportedFailure
) -> SessionAskError:
    """Build the ask failure for a Codex run that produced no reply."""
    call_info = cast(AgentCallInfo, response.call_info)
    return SessionAskError(
        cause=cause,
        exit_code=call_info.exit_code,
        stderr_tail=stderr_tail(failure.reason),
        elapsed=call_info.elapsed,
        call_info=call_info,
        detail=failure.reason,
        server_overloaded=failure.server_overloaded,
    )


class _CodexProtocolError(Exception):
    """Codex output did not satisfy its JSONL response protocol."""


def _codex_violation(problem: str, output: str) -> _CodexProtocolError:
    return _CodexProtocolError(unreadable_output("codex", problem, output))


def _json_object(output: str, *, operation: SessionOperation) -> dict[str, object]:
    """Decode the one JSON object returned by a Claude lifecycle command."""
    try:
        payload: object = loads_json(output)
    except json.JSONDecodeError as exc:
        raise SessionHostError(
            unreadable_output(
                "claude", f"Claude did not return JSON for {operation.value}", output
            ),
            operation.value,
        ) from exc
    if not isinstance(payload, dict):
        raise SessionHostError(
            unreadable_output(
                "claude", f"Claude did not return a JSON object for {operation.value}", output
            ),
            operation.value,
        )
    return cast(dict[str, object], payload)


def _decode_claude_reply(output: str, *, structured: bool) -> str:
    """Read either Claude's ordinary text result or its structured value."""
    reply = decode_claude_stream_json(output, structured=structured)
    return unwrap_native_output(reply) if structured else reply
