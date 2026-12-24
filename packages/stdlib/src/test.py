"""The fakes and call logs of the running test, for `std/test`."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

from agl import AglException, array, nominals, runtime, transfer

from agnette.agl.runtime.boundary import decode_boundary_value
from agnette.agl.runtime.effect_policy import EffectKind
from agnette.agl.runtime.test_context import TestContext
from agnette.agl.semantics.values import FunctionValue
from agnette.core.record_log import append_record, count_records, read_records

Calls = nominals.std.test.Calls
OutsideTestError = nominals.std.test.OutsideTestError


def _tests() -> TestContext:
    """Return the running test's context; raise `OutsideTestError` without one."""
    policy = runtime.effect_policy
    if not isinstance(policy, TestContext):
        raise AglException(OutsideTestError(message="Only a test run by `agm test` can do this"))
    return policy


def install(kind: str, handler: object) -> None:
    function = cast(FunctionValue, decode_boundary_value(handler))
    _tests().install(EffectKind(kind), function)


def allow(kind: str) -> None:
    _tests().allow(EffectKind(kind))


def new_log() -> object:
    return Calls(log=str(_tests().new_log()))


def append(log: str, call: object) -> int:
    return append_record(Path(log), transfer.dumps(call))


def count(log: str) -> int:
    return count_records(Path(log))


def entries(log: str) -> object:
    return array([transfer.loads(record) for record in read_records(Path(log))])


def suspended(kind: str, action: Callable[[], object]) -> object:
    with _tests().suspended(EffectKind(kind)):
        return action()
