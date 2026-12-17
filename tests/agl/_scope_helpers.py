"""Shared helpers for the scope-pass tests."""

from __future__ import annotations

from agnette.agl.syntax.nodes import VarRef
from agnette.agl.syntax.visitor import SyntaxNode, walk


def find_varref(node: SyntaxNode, name: str, occurrence: int = 0) -> VarRef:
    """The *occurrence*-th ``VarRef`` spelled *name* beneath *node*, in source pre-order."""
    found: list[VarRef] = []

    def visit(child: object) -> None:
        if isinstance(child, VarRef) and child.name == name:
            found.append(child)

    walk(node, visit)
    assert found, f"no reference named {name!r}"
    return found[occurrence]
