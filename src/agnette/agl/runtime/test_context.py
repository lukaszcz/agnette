"""Which effects a test may perform or fakes, and the files it records them in."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum, StrEnum
from pathlib import Path
from typing import TypedDict, cast

from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.agl.ir.ids import Location
from agnette.agl.modules.ids import ModuleId
from agnette.agl.runtime.boundary import AglException
from agnette.agl.runtime.externs import active_call_location
from agnette.agl.semantics.exceptions import make_builtin_exception
from agnette.agl.semantics.values import ExceptionValue, FunctionValue, Value
from agnette.core.record_log import append_record, read_records

__all__ = [
    "EffectKind",
    "EffectState",
    "Refusal",
    "RefusalSite",
    "TestContext",
    "read_refusals",
    "refuse_in_companion",
]


class EffectKind(StrEnum):
    """A kind of effect a test controls."""

    AGENT = "agent"
    SHELL = "shell"
    HTTP = "http"


class EffectState(Enum):
    """What happens to an effect of one kind that no handler fakes."""

    BLOCKED = "blocked"
    REAL = "real"


# The states no handler or test has changed, which also hold while a handler runs.
_UNFAKED = {
    EffectKind.AGENT: EffectState.BLOCKED,
    EffectKind.SHELL: EffectState.REAL,
    EffectKind.HTTP: EffectState.BLOCKED,
}

_REFUSALS = {
    EffectKind.AGENT: (
        "An agent call is blocked in a test; fake it with std/test::fake-agent "
        "or allow it with std/test::allow-real-agents"
    ),
    EffectKind.HTTP: (
        "An HTTP request is blocked in a test; fake it with std/test-http::fake-http "
        "or allow it with std/test-http::allow-real-http"
    ),
}


@dataclass(frozen=True, slots=True)
class RefusalSite:
    """Where a refused effect was performed."""

    module: str
    line: int
    column: int  # 1-based


@dataclass(frozen=True, slots=True)
class Refusal:
    """One refused effect, as logged."""

    kind: EffectKind
    message: str
    location: RefusalSite | None


class _SiteRecord(TypedDict):
    module: str
    line: int
    column: int


class _Record(TypedDict):
    kind: str
    message: str
    location: _SiteRecord | None


def _refusal(record: _Record) -> Refusal:
    site = record["location"]
    return Refusal(
        EffectKind(record["kind"]),
        record["message"],
        None if site is None else RefusalSite(site["module"], site["line"], site["column"]),
    )


def read_refusals(blocked_log: Path) -> tuple[Refusal, ...]:
    """The effects a :class:`TestContext` logging to *blocked_log* refused, in order."""
    return tuple(_refusal(cast("_Record", json.loads(r))) for r in read_records(blocked_log))


class TestContext:
    """One test's effect states, its log of refused effects, and its call logs.

    An effect is blocked, real, or faked by the handler installed for its kind. The
    interpreter running the test binds itself before any effect. All logs lie beside
    *blocked_log*, in a directory the test's processes share.
    """

    _nominals: BuiltinNominals
    _user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]]
    _invoke: Callable[[FunctionValue, tuple[Value, ...], Location | None], Value]

    def __init__(self, blocked_log: Path) -> None:
        self._blocked_log = blocked_log
        self._states: dict[EffectKind, EffectState | FunctionValue] = dict(_UNFAKED)
        self._suspended: frozenset[EffectKind] = frozenset()

    def bind(
        self,
        *,
        nominals: BuiltinNominals,
        user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]],
        invoke: Callable[[FunctionValue, tuple[Value, ...], Location | None], Value],
    ) -> None:
        """Take the running program's exception identities, location attribution and calls."""
        self._nominals = nominals
        self._user_site = user_site
        self._invoke = invoke

    @property
    def nominals(self) -> BuiltinNominals:
        """The running program's builtin type identities; valid once bound."""
        return self._nominals

    def install(self, kind: EffectKind, handler: FunctionValue) -> None:
        """Fake effects of *kind* with *handler*, replacing how they were handled."""
        self._states[kind] = handler

    def allow(self, kind: EffectKind) -> None:
        """Let effects of *kind* through, replacing how they were handled."""
        self._states[kind] = EffectState.REAL

    def allows(self, kind: EffectKind) -> bool:
        """Whether effects of *kind* are real now."""
        return self._state(kind) is EffectState.REAL

    def handler(self, kind: EffectKind) -> FunctionValue | None:
        """Return the handler faking effects of *kind* now, if one does."""
        state = self._state(kind)
        return None if isinstance(state, EffectState) else state

    def call_handler(
        self, handler: FunctionValue, args: tuple[Value, ...], location: Location | None = None
    ) -> Value:
        """Call *handler* for an effect, within :meth:`handling`.

        *location* is where the effect is performed; by default, the active extern call.
        """
        with self.handling():
            return self._invoke(handler, args, location)

    def handling(self) -> contextlib.AbstractContextManager[None]:
        """Suspend every fake and permission while a handler runs."""
        return self.suspended(*EffectKind)

    @contextmanager
    def suspended(self, *kinds: EffectKind) -> Iterator[None]:
        """Treat effects of *kinds* as if no handler or permission had ever applied to them.

        What is installed meanwhile takes effect afterwards.
        """
        previous = self._suspended
        self._suspended = previous.union(kinds)
        try:
            yield
        finally:
            self._suspended = previous

    def new_log(self) -> Path:
        """Create an empty call log of its own, whichever process of the test asks."""
        descriptor, path = tempfile.mkstemp(
            prefix=f"{self._blocked_log.name}.calls-", dir=self._blocked_log.parent
        )
        os.close(descriptor)
        return Path(path)

    def _state(self, kind: EffectKind) -> EffectState | FunctionValue:
        return _UNFAKED[kind] if kind in self._suspended else self._states[kind]

    def refusal(self, kind: EffectKind, location: Location | None = None) -> ExceptionValue | None:
        """Return the ``BlockedEffectError`` to raise for an effect of *kind*, after logging it.

        *location* is where the effect is performed; by default, the active extern call.
        ``None`` means the effect may go ahead.
        """
        if self._state(kind) is not EffectState.BLOCKED:
            return None
        return self.refuse(kind, _REFUSALS[kind], location)

    def refuse(
        self, kind: EffectKind, message: str, location: Location | None = None
    ) -> ExceptionValue:
        """Log an effect of *kind* as refused and return its ``BlockedEffectError``.

        *location* is where the effect is performed; by default, the active extern call.
        """
        site, module = self._user_site(location or active_call_location())
        place: _SiteRecord | None = (
            None
            if site is None or module is None
            else {"module": module.display(), "line": site.start_line, "column": site.start_col}
        )
        record: _Record = {"kind": kind, "message": message, "location": place}
        append_record(self._blocked_log, json.dumps(record).encode())
        return make_builtin_exception("BlockedEffectError", message, nominals=self._nominals)


def refuse_in_companion(tests: TestContext | None, kind: EffectKind) -> None:
    """Raise, from a companion, the refusal *tests* has for an effect of *kind*, if any."""
    if tests is not None and (refused := tests.refusal(kind)) is not None:
        raise AglException(refused)
