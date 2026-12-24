"""The tests an entry module declares."""

from __future__ import annotations

from dataclasses import dataclass

from agnette.agl.syntax.spans import SourceSpan


@dataclass(frozen=True, slots=True)
class DiscoveredTest:
    """A test the entry module declares, with the labels of its cases.

    ``case_labels`` is ``None`` without ``@cases``.
    """

    path: tuple[str, ...]  # declaration path: scope segments, then the function's name
    node_id: int  # its declaration's
    span: SourceSpan
    doc: str | None
    case_labels: tuple[str, ...] | None
