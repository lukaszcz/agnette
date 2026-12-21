"""Which effects a test may perform, and the record of those it was refused."""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import Enum, StrEnum
from pathlib import Path

from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.agl.ir.ids import Location
from agnette.agl.modules.ids import ModuleId
from agnette.agl.runtime.boundary import AglException
from agnette.agl.runtime.externs import active_call_location
from agnette.agl.semantics.exceptions import make_builtin_exception
from agnette.agl.semantics.values import ExceptionValue
from agnette.core.record_log import append_record

__all__ = ["EffectKind", "EffectState", "TestContext", "refuse_in_companion"]


class EffectKind(StrEnum):
    """A kind of effect a test controls."""

    AGENT = "agent"
    SHELL = "shell"
    HTTP = "http"


class EffectState(Enum):
    """What happens to an effect of one kind."""

    BLOCKED = "blocked"
    REAL = "real"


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


class TestContext:
    """One test's effect states and its log of refused effects.

    The interpreter running the test binds itself before any effect.
    """

    _nominals: BuiltinNominals
    _user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]]

    def __init__(self, blocked_log: Path) -> None:
        self._blocked_log = blocked_log
        self._states = {
            EffectKind.AGENT: EffectState.BLOCKED,
            EffectKind.SHELL: EffectState.REAL,
            EffectKind.HTTP: EffectState.BLOCKED,
        }

    def bind(
        self,
        *,
        nominals: BuiltinNominals,
        user_site: Callable[[Location | None], tuple[Location | None, ModuleId | None]],
    ) -> None:
        """Take the running program's exception identities and location attribution."""
        self._nominals = nominals
        self._user_site = user_site

    def refusal(self, kind: EffectKind, location: Location | None = None) -> ExceptionValue | None:
        """Return the ``BlockedEffectError`` to raise for an effect of *kind*, after logging it.

        *location* is where the effect is performed; by default, the active extern call.
        ``None`` means the effect may go ahead.
        """
        if self._states[kind] is not EffectState.BLOCKED:
            return None
        message = _REFUSALS[kind]
        site, module = self._user_site(location or active_call_location())
        place = (
            None
            if site is None or module is None
            else {"module": module.display(), "line": site.start_line, "column": site.start_col + 1}
        )
        record = {"kind": kind, "message": message, "location": place}
        append_record(self._blocked_log, json.dumps(record).encode())
        return make_builtin_exception("BlockedEffectError", message, nominals=self._nominals)


def refuse_in_companion(tests: TestContext | None, kind: EffectKind) -> None:
    """Raise, from a companion, the refusal *tests* has for an effect of *kind*, if any."""
    if tests is not None and (refused := tests.refusal(kind)) is not None:
        raise AglException(refused)
