"""Counting the modules a flow actually hands to the AgL parser.

Every AgL source is meant to reach the parser once per process: the module
loader, package command discovery, and package discipline validation all serve
their parses from one cache. Tests that guard that share the counter here.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from agnette.agl.modules.parsed_module_cache import clear_parsed_module_cache
from agnette.agl.parser import parser
from agnette.agl.syntax.nodes import Program
from agnette.agl.syntax.spans import SourceId

__all__ = ["parse_counts"]


@contextmanager
def parse_counts(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter[str]]:
    """Count parses of each module path while the block runs.

    The parsed-module cache is cleared on entry so the count is of this block's
    own work rather than of whatever an earlier test left warm.
    """
    counts: Counter[str] = Counter()
    parse = parser.parse_program_seeded

    def counting(
        source_text: str, *, start_id: int, source: SourceId | None = None
    ) -> tuple[Program, int]:
        if source is not None:
            counts[source.label] += 1
        return parse(source_text, start_id=start_id, source=source)

    monkeypatch.setattr(parser, "parse_program_seeded", counting)
    clear_parsed_module_cache()
    yield counts
