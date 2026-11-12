"""The codecs a type kind can be read and written with."""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["CODEC_KINDS", "select_codec"]

#: Codec name -> the type kind strings that codec can encode and decode.
CODEC_KINDS: Mapping[str, frozenset[str]] = {
    "text": frozenset({"text"}),
    "json": frozenset({"json", "record", "enum", "array", "dict", "int", "decimal", "bool"}),
}


def select_codec(kind: str) -> str | None:
    """Return the codec a type of *kind* defaults to, or ``None`` if no codec supports it."""
    return next((name for name, kinds in CODEC_KINDS.items() if kind in kinds), None)
