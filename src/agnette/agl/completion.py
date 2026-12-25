"""Completing a value with a program's own ``Complete`` instance, for a shell.

:func:`complete_value` lowers the already checked program and runs the instance in a forked
process, so that no program code, a companion's import included, runs in the caller's.
Only the companions the instance can reach are imported.
The child sees the program through a host interpreter (:mod:`~agnette.agl.host_interpreter`),
with standard streams discarded, no controlling terminal and without the shell's completion
variables. It and whatever
it started have :data:`TIME_LIMIT` seconds; none of them outlives the call.

A shell is waiting at its prompt: nothing is printed, and a failure offers no candidates.
"""

from __future__ import annotations

import json
import os
import signal
import time
import unicodedata
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, cast

from agnette.agl.pipeline import PipelineDriver
from agnette.agl.runtime.fork_participants import StdioFlushParticipant
from agnette.agl.runtime.process_records import Delivered, Ended
from agnette.agl.runtime.processes import Disposition, ProcessHost
from agnette.core.cleanup import preserve_primary_error
from agnette.core.process import TerminationExit, killing_descendants, terminating_signals_exit
from agnette.core.std_streams import redirect_output
from agnette.util.unicode import surrogate_index

if TYPE_CHECKING:
    from collections.abc import Callable

    from agnette.agl.ir.program import ExecutableProgram
    from agnette.agl.ir.static_keys import HostParamKey
    from agnette.agl.matchcompile import MatchCompiledProgram
    from agnette.agl.pipeline import PreparedProgram
    from agnette.agl.runtime.types import ProgramDeclInfo
    from agnette.agl.warning_policy import WarningPolicy
    from agnette.sandbox.prepare import SandboxContext

__all__ = ["TIME_LIMIT", "complete_value"]

# Seconds a completion has, from the fork.
TIME_LIMIT = 2.0
# Seconds its processes have to end once that is over.
_GRACE = 0.25
# The variables through which a shell asks a program for completions.
_COMPLETION_VARIABLES = ("_AGM_COMPLETE", "COMP_", "_TYPER_COMPLETE_")


def complete_value(
    prepared: "PreparedProgram",
    compiled: "MatchCompiledProgram",
    program: "ProgramDeclInfo",
    key: "HostParamKey",
    prefix: str,
    *,
    warning_policy: "WarningPolicy",
    get_sandbox_context: "Callable[[], SandboxContext] | None",
) -> list[str]:
    """Return the candidates for *prefix* that the ``Complete`` of parameter *key* offers.

    *prepared*, *compiled* and *program* are those of the program's discovery, under
    *warning_policy*, and *key* is the ``completion_key`` of one of its parameters. The
    candidates are unfiltered; there are none if the completion fails or runs out of time.
    """
    driver = PipelineDriver(
        get_sandbox_context=get_sandbox_context,
        resolve_agent_spec=None,
        warning_policy=warning_policy,
    )
    executable = driver.lower_selected(prepared, program, compiled=compiled)
    if executable is None:
        return []
    return _in_child(partial(_complete, driver, prepared, compiled, executable, key, prefix))


def _in_child(complete: "Callable[[], bytes]") -> list[str]:
    """Return candidates from a supervisor that owns only the completion's processes."""
    with terminating_signals_exit():
        # Allow the supervisor time to terminate and reap its descendants on interruption.
        host = ProcessHost(grace=2.0)
        host.register(StdioFlushParticipant())
        with preserve_primary_error(
            partial(host.end, Disposition.TERMINATE), label="completion supervisor cleanup"
        ):
            child = host.fork(partial(_supervise, complete), ()).id
            host.settle_any([child], None)
            outcome = host.outcome(child)
    if isinstance(outcome, Ended):
        number = outcome.signal or (outcome.exit_code or 0) - 128
        if number == signal.SIGINT:
            raise KeyboardInterrupt
        if number in (signal.SIGTERM, signal.SIGHUP):
            raise TerminationExit(128 + number)
    if not isinstance(outcome, Delivered):
        return []
    candidates = cast("list[str]", json.loads(outcome.payload))
    return [candidate for candidate in candidates if _is_printable(candidate)]


def _supervise(complete: "Callable[[], bytes]") -> bytes:
    """Run and clean up the completion without adopting the caller's children."""
    # The signal handlers outlast the killing, which holds them back.
    with terminating_signals_exit(), killing_descendants():
        host = ProcessHost(grace=_GRACE)
        host.register(StdioFlushParticipant())
        with preserve_primary_error(
            partial(host.end, Disposition.TERMINATE), label="completion process cleanup"
        ):
            child = host.fork(complete, ()).id
            if host.settle_any([child], time.monotonic() + TIME_LIMIT) is None:
                return b"[]"
            outcome = host.outcome(child)
    return outcome.payload if isinstance(outcome, Delivered) else b"[]"


def _is_printable(candidate: str) -> bool:
    """Whether a shell can be told *candidate*: UTF-8 text without control characters."""
    return surrogate_index(candidate) is None and all(
        unicodedata.category(character) != "Cc" for character in candidate
    )


def _complete(
    driver: PipelineDriver,
    prepared: "PreparedProgram",
    compiled: "MatchCompiledProgram",
    executable: "ExecutableProgram",
    key: "HostParamKey",
    prefix: str,
) -> bytes:
    """Run the completion in the forked process it has to itself; return its candidates."""
    _detach_terminal()
    redirect_output(os.devnull)
    for name in [name for name in os.environ if name.startswith(_COMPLETION_VARIABLES)]:
        del os.environ[name]
    candidates = driver.complete_value(
        prepared,
        compiled.checked,
        executable,
        key,
        prefix,
        process_environment=dict(os.environ),
    )
    return json.dumps(candidates).encode()


def _detach_terminal() -> None:
    """Give up the controlling terminal, if any: the user's prompt is on it."""
    import fcntl
    import termios

    with suppress(OSError):
        terminal = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        try:
            fcntl.ioctl(terminal, termios.TIOCNOTTY)
        finally:
            os.close(terminal)
