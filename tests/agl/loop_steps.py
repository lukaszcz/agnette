"""Deterministic cost of an action: how many loop steps the product's code takes in it."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from types import CodeType

import agnette

_SOURCE_ROOT = str(Path(agnette.__file__).parent)


def loop_steps_in(action: Callable[[], object]) -> int:
    """Return how many jumps, one per loop iteration, `agnette`'s own code takes in *action*."""
    monitoring = sys.monitoring
    tool = monitoring.PROFILER_ID
    event = monitoring.events.JUMP
    steps = 0

    def on_jump(code: CodeType, _offset: int, _destination: int) -> None:
        nonlocal steps
        steps += code.co_filename.startswith(_SOURCE_ROOT)

    monitoring.use_tool_id(tool, "loop-steps")
    try:
        monitoring.register_callback(tool, event, on_jump)
        monitoring.set_events(tool, event)
        action()
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)
    return steps


def loop_step_growth(action: Callable[[int], object], size: int) -> float:
    """Return how fast the loop steps of *action* grow between *size* and four times *size*.

    The steps the second doubling of *size* adds over those the first adds:
    about 2 for linear work, 4 for quadratic and 8 for cubic. Compares growth,
    not totals, so a small superlinear part shows beside a large fixed cost.
    """
    # Loading the standard library, then sharing it, happens once a process. The
    # sizes measured are not run, as a repeated source is cheaper.
    for warming in (size - 2, size - 1):
        action(warming)
    once, twice, fourfold = (
        loop_steps_in(lambda factor=factor: action(factor * size)) for factor in (1, 2, 4)
    )
    return (fourfold - twice) / (twice - once)


def assert_linear(action: Callable[[int], object], size: int) -> None:
    """Assert that the loop steps of *action* grow linearly from *size* to four times *size*."""
    assert loop_step_growth(action, size) < 2.2
