"""The effect policy of a test, and the files it records effects in."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from agnette.agl.runtime.effect_policy import EffectKind, EffectPolicy, EffectState

if TYPE_CHECKING:
    from agnette.agl.semantics.values import FunctionValue

__all__ = ["TestContext"]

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

_UNANSWERED = {
    EffectKind.AGENT: (
        "An agent call is blocked in a test: no fake answers it, and it cannot reach a real agent"
    ),
    EffectKind.HTTP: (
        "An HTTP request is blocked in a test: no fake answers it; "
        "allow it with std/test-http::allow-real-http"
    ),
}


class TestContext(EffectPolicy):
    """One test's effect policy, its log of refused effects, and its call logs.

    All logs lie beside *blocked_log*, in a directory the test's processes share.
    """

    def __init__(self, blocked_log: Path) -> None:
        super().__init__(_UNFAKED, blocked=_REFUSALS, unanswered=_UNANSWERED, log=blocked_log)
        self._blocked_log = blocked_log

    def install(self, kind: EffectKind, handler: FunctionValue) -> None:
        """Fake effects of *kind* with *handler*, replacing how they were handled."""
        self._states[kind] = handler

    def allow(self, kind: EffectKind) -> None:
        """Let effects of *kind* through, replacing how they were handled."""
        self._states[kind] = EffectState.REAL

    def new_log(self) -> Path:
        """Create an empty call log of its own, whichever process of the test asks."""
        descriptor, path = tempfile.mkstemp(
            prefix=f"{self._blocked_log.name}.calls-", dir=self._blocked_log.parent
        )
        os.close(descriptor)
        return Path(path)
