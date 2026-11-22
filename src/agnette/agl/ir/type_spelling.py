"""Type spelling shared by the checker and runtime-neutral terms."""

from collections.abc import Sequence


def spell_function(params: Sequence[str], result: str, *, unary_higher_order: bool) -> str:
    """Spell an arrow type, parenthesizing a single parameter if it is itself a function."""
    if len(params) == 1 and not unary_higher_order:
        return f"{params[0]} -> {result}"
    return f"({', '.join(params)}) -> {result}"
