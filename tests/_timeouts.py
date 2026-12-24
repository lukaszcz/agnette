"""Test deadlines for regressions whose failure mode is nontermination."""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

DEADLOCK_TIMEOUT = 300.0
"""Seconds to wait for something that always comes unless the code under test is stuck.

Only a deadlock may reach it: a loaded or briefly stalled machine must not, however slow.
"""

OUTLIVES_DEADLOCK = 600
"""Seconds a process sleeps that a test expects to be killed.

Longer than `DEADLOCK_TIMEOUT`, so that no wait for its end takes its own exit for the kill.
"""


class DeadlineExceeded(BaseException):
    """Raised when a guarded block outlives its deadline.

    Deliberately a :class:`BaseException` rather than an ``AssertionError``:
    guarded blocks run production code whose broad ``except Exception``
    handlers adapt unexpected failures into diagnostics. Such a handler would
    absorb the deadline and let the test continue against corrupted state,
    turning a nontermination bug into an unrelated assertion failure further
    down the test.
    """


@contextmanager
def fail_if_slow(message: str, *, seconds: float = 60.0) -> Iterator[None]:
    """Fail the current main-thread test if its guarded block does not terminate.

    The guarded regressions fail by running forever, so the deadline only has
    to tell finite from infinite -- a distinction any finite budget makes.  The
    default is therefore generous rather than tight: it costs a passing run
    nothing, while a budget close to the work involved would eventually report
    a loaded machine as a hang.  The whole parallel suite shares one host, and
    a starved block can take orders of magnitude longer than an idle one.
    """

    def fail(_signum: int, _frame: FrameType | None) -> None:
        raise DeadlineExceeded(message)

    previous = signal.signal(signal.SIGALRM, fail)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, previous)
