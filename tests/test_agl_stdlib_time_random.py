"""Companion contracts for the ``std/time`` and ``std/random`` modules."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import ModuleType, SimpleNamespace
from typing import Protocol, cast
from uuid import UUID

import pytest

from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.ids import FunctionId
from agnette.agl.ir.program import ExecutableProgram
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.runtime.externs import ExternRegistry
from agnette.agl.semantics.values import IntValue
from tests._timeouts import DEADLOCK_TIMEOUT
from tests.agl.ir_harness import load_linked_companion, lower_ir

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


@dataclass(frozen=True)
class _LoadedProgram:
    """An AgL entry lowered with ``std/random`` and its own Python companion loaded."""

    executable: ExecutableProgram
    registry: ExternRegistry
    companion: ModuleType
    entry: FunctionId

    def run(self, *arguments: IntValue) -> None:
        IrInterpreter(self.executable, extern_registry=self.registry).run(
            entry=self.entry, arguments=arguments
        )


def _load_program(tmp_path: Path, source: str, companion_source: str) -> _LoadedProgram:
    entry_path = tmp_path / "entry.agl"
    entry_path.write_text(source)
    entry_path.with_suffix(".py").write_text(companion_source)
    executable = lower_ir(source, origin_path=entry_path)
    registry = ExternRegistry()
    registry.set_nominals(executable.nominals)
    load_linked_companion(registry, executable, _RANDOM_MODULE, _STDLIB_ROOT / "src" / "random.py")
    companion = load_linked_companion(registry, executable, ENTRY_ID, entry_path.with_suffix(".py"))
    [entry] = executable.program_functions.values()
    return _LoadedProgram(executable, registry, companion, entry)


def test_random_state_is_isolated_between_concurrent_real_interpreters(tmp_path: Path) -> None:
    program = _load_program(
        tmp_path,
        "import std/random\n"
        "extern def checkpoint() -> unit\n"
        "extern def report(seed: int, first: int, second: int) -> unit\n"
        "program def main(run-seed: int) -> unit =\n"
        "  random::seed(run-seed)\n"
        "  checkpoint()\n"
        "  let first = random::below(1000000)\n"
        "  let second = random::below(1000000)\n"
        "  report(run-seed, first, second)\n",
        "from threading import Barrier\n"
        "barrier = None\n"
        "results = {}\n"
        "def checkpoint():\n"
        "    if barrier is not None:\n"
        f"        barrier.wait(timeout={DEADLOCK_TIMEOUT})\n"
        "def report(seed, first, second):\n"
        "    results[seed] = (first, second)\n",
    )
    state_companion = cast(_StateCompanion, program.companion)

    def run(seed: int) -> tuple[int, int]:
        program.run(IntValue(seed))
        return state_companion.results.pop(seed)

    expected = {seed: run(seed) for seed in (713, 91)}
    state_companion.barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as executor:
        actual = dict(zip((713, 91), executor.map(run, (713, 91))))

    assert actual == expected
    assert all(0 <= value < 1_000_000 for sequence in actual.values() for value in sequence)
