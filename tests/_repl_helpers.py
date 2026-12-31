"""Drive a REPL session as its front ends do."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from pathlib import Path

from agnette.agl.repl import ReplSession
from agnette.agl.repl.loop import run_repl_loop


def scripted_reader(entries: Iterable[str]) -> Callable[[], str]:
    """A loop reader returning *entries* in turn, then the end of input."""
    remaining = iter(entries)

    def read() -> str:
        try:
            return next(remaining)
        except StopIteration:
            raise EOFError from None

    return read


def loop_output(session: ReplSession, *entries: str) -> list[str]:
    """What the loop prints for *entries* and meta-commands, without its banner."""
    written: list[str] = []
    run_repl_loop(session, reader=scripted_reader(entries), writer=written.append)
    return written[1:]


def trace_records(path: Path) -> list[dict[str, object]]:
    """The records of the trace file at *path*."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
