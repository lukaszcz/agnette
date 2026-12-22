"""Built-in :class:`~agnette.agl.runtime.processes.ForkParticipant` implementations."""

from __future__ import annotations

import sys
from collections.abc import Callable

from agnette.agent.session.protocol import PortableSet
from agnette.agl.runtime.externs import ExternRuntimeState, ForkedEntries, active_call_site
from agnette.agl.runtime.processes import (
    TERMINATION_GRACE,
    Disposition,
    ForkParticipant,
    ForkRequest,
    ProcessHost,
    ProcessInfo,
)
from agnette.agl.runtime.sessions import SessionHost

__all__ = [
    "build_process_host",
    "register_built_ins",
    "CompanionStateParticipant",
    "SessionParticipant",
    "StdioFlushParticipant",
]


class StdioFlushParticipant(ForkParticipant[None]):
    """Flushes stdout and stderr before the fork, so the child never repeats buffered output."""

    def prepare(self, request: ForkRequest) -> None:
        # A stream is ``None`` when its descriptor was closed at startup.
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()


class CompanionStateParticipant(ForkParticipant[ForkedEntries]):
    """Carries companion state across the fork through its registered fork hooks.

    The child keeps only the hook-made entries and closes them as it exits, honouring the
    run's final ``debug`` setting as read by *debug* at that time.
    """

    def __init__(self, state: ExternRuntimeState, debug: Callable[[], bool]) -> None:
        self._state = state
        self._debug = debug

    def prepare(self, request: ForkRequest) -> ForkedEntries:
        return self._state.prepare_fork()

    def abort(self, state: ForkedEntries) -> None:
        state.abort()

    def child(self, state: ForkedEntries) -> None:
        self._state.enter_forked_child(state)

    def child_exit(self, disposition: Disposition) -> None:
        self._state.close_all(debug=self._debug())


class SessionParticipant(ForkParticipant[PortableSet]):
    """Carries the requested sessions into the child as snapshots; all others become inert.

    Sessions belong to their opener. ``prepare`` snapshots the sessions the request lists;
    the child resolves each listed handle to its snapshot. Snapshots hold no live resource,
    so no hook releases them: ``abort`` has nothing to undo, and the parent drops its copy.
    """

    def __init__(self, sessions: SessionHost) -> None:
        self._sessions = sessions

    def prepare(self, request: ForkRequest) -> PortableSet:
        return self._sessions.portable(request.sessions)

    def child(self, state: PortableSet) -> None:
        self._sessions.enter_forked_child(state)

    def child_exit(self, disposition: Disposition) -> None:
        self._sessions.close_all()


def build_process_host(
    *,
    state: ExternRuntimeState,
    sessions: SessionHost,
    debug: Callable[[], bool],
    reporter: Callable[[ProcessInfo, str], None],
    grace: float = TERMINATION_GRACE,
) -> ProcessHost:
    """A process host with the built-in participants (:func:`register_built_ins`).

    Its warnings name a process by the AgL site of the extern call that forked it.
    """
    host = ProcessHost(grace=grace, reporter=reporter, locator=active_call_site)
    register_built_ins(host, state=state, sessions=sessions, debug=debug)
    return host


def register_built_ins(
    host: ProcessHost,
    *,
    state: ExternRuntimeState,
    sessions: SessionHost,
    debug: Callable[[], bool],
) -> None:
    """Register the built-in participants on *host*, in order, after those already registered.

    A child's ``child_exit`` hooks run in reverse registration order, after the host has ended
    the child's own processes: sessions close first, then companion state, as in a run's end.
    Stdio goes last so it is flushed right before ``os.fork``, after every other participant's
    ``prepare`` (a fork hook's output included); it has no exit hook, so it does not affect
    the order of the others.
    """
    host.register(CompanionStateParticipant(state, debug))
    host.register(SessionParticipant(sessions))
    host.register(StdioFlushParticipant())
