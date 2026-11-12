"""The name an instance is declared, exported and imported under.

A named instance is declared under its name. An unnamed one is declared under its spelling
(:func:`instance_spelling`): ``instance`` and its head as written, its type parameters
renamed by position, so it is known before anything resolves and names no node.
"""

from __future__ import annotations

from collections.abc import Collection

from agnette.agl.syntax.nodes import BuiltinVarDecl, InstanceDeclaration, ScopedDeclaration
from agnette.agl.syntax.types import AppliedT, NameT, render_type_expr

__all__ = ["declaration_name", "instance_spelling"]


def declaration_name(item: ScopedDeclaration | BuiltinVarDecl) -> str:
    """The name *item* is declared under: its own, else its instance spelling."""
    if item.name is not None:
        return item.name
    assert isinstance(item, InstanceDeclaration)
    return instance_spelling(item.head, item.type_params)


def instance_spelling(head: NameT | AppliedT, type_params: Collection[str]) -> str:
    """``instance`` and *head* as written, each type parameter spelled ``#n`` by first occurrence.

    Two unnamed instances spell alike exactly when they are written alike up to whitespace
    and parameter names.
    """
    positions: dict[str, int] = {}

    def rename(name: str) -> str:
        if name not in type_params:
            return name
        return f"#{positions.setdefault(name, len(positions))}"

    return f"instance {render_type_expr(head, rename=rename)}"
