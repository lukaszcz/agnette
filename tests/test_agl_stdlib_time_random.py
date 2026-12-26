"""Companion contracts for the ``std/time`` and ``std/random`` modules."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import ModuleType, SimpleNamespace
from typing import Protocol, cast
from uuid import UUID

import pytest

from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.runtime.externs import ExternRegistry
from agnette.agl.semantics.values import Value
from tests._agl_helpers import eval_ok, repl_session
from tests.agl.ir_harness import lower_ir

_STDLIB_ROOT = Path(__file__).resolve().parents[1] / "packages" / "stdlib"
_RANDOM_MODULE = ModuleId(("std", "random"))


class _TimeCompanion(Protocol):
    def now(self) -> Decimal: ...

    def now_iso(self) -> str: ...

    def monotonic(self) -> Decimal: ...

    def sleep(self, seconds: Decimal) -> None: ...


class _RandomCompanion(Protocol):
    def uuid(self) -> str: ...

    def seed(self, value: int) -> None: ...


class _StateCompanion(Protocol):
    barrier: Barrier | None
    results: dict[int, tuple[int, int]]


def _companion(name: str) -> ModuleType:
    """Load ``std/<name>``'s companion with the nominals a program importing it declares."""
    registry = ExternRegistry()
    registry.set_nominals(lower_ir(f"import std/{name}\n").nominals)
    return registry.load_companion(ModuleId(("std", name)), _STDLIB_ROOT / "src" / f"{name}.py")


def test_time_clocks_use_distinct_nanosecond_sources_without_float_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    companion = cast(_TimeCompanion, _companion("time"))
    monkeypatch.setattr(
        companion,
        "time",
        SimpleNamespace(
            time_ns=lambda: 1_704_164_645_123_456_789,
            monotonic_ns=lambda: 987_654_321_012_345,
        ),
    )

    assert companion.now() == Decimal("1704164645.123456789")
    assert companion.monotonic() == Decimal("987654.321012345")


def test_time_now_iso_preserves_the_current_utc_instant(monkeypatch: pytest.MonkeyPatch) -> None:
    companion = cast(_TimeCompanion, _companion("time"))
    instant = datetime(2024, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)

    def now(tz: tzinfo | None = None) -> datetime:
        return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(companion, "datetime", SimpleNamespace(now=now))

    assert companion.now_iso() == "2024-01-02T03:04:05.123456+00:00"


def test_time_sleep_forwards_each_requested_duration_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    companion = cast(_TimeCompanion, _companion("time"))
    durations: list[float] = []
    monkeypatch.setattr(companion, "time", SimpleNamespace(sleep=durations.append))

    for seconds in (Decimal(0), Decimal("0.125"), Decimal("2.5")):
        assert companion.sleep(seconds) is None

    assert durations == [0.0, 0.125, 2.5]


def test_random_uuid_propagates_fresh_entropy_source_values_despite_reseeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    companion = cast(_RandomCompanion, _companion("random"))
    expected = (
        "12345678-1234-4abc-8def-123456789abc",
        "87654321-4321-4fed-9cba-cba987654321",
    )
    generated = iter(UUID(value) for value in expected)
    monkeypatch.setattr(companion, "uuid_module", SimpleNamespace(uuid4=lambda: next(generated)))

    companion.seed(713)
    first = companion.uuid()
    companion.seed(713)
    second = companion.uuid()

    assert (first, second) == expected


def test_sessions_open_at_once_draw_from_their_own_random_sequences() -> None:
    def drawn(sessions: Sequence[ReplSession]) -> list[list[Value | None]]:
        for session, seed in zip(sessions, (713, 91), strict=True):
            eval_ok(session, f"import std/random\nrandom::seed({seed})")
        draws = [
            [eval_ok(session, "random::below(1000000)").value for session in sessions]
            for _ in range(2)
        ]
        return [list(sequence) for sequence in zip(*draws, strict=True)]

    first, second = drawn([repl_session(), repl_session()])
    alone = repl_session()
    eval_ok(alone, "import std/random\nrandom::seed(713)")

    assert [eval_ok(alone, "random::below(1000000)").value for _ in range(2)] == first
    assert first != second
