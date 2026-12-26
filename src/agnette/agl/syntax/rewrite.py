"""Structural rewrites of immutable syntax trees."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import Field, fields, is_dataclass, replace
from typing import TYPE_CHECKING, TypeGuard, cast

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

    from agnette.agl.syntax.nodes import Program


def rewrite_children(
    node: object,
    rewrite: Callable[[object], object],
    *,
    rewrite_id: Callable[[int], int] | None = None,
) -> object:
    """Apply a rewrite to a node's children, reusing unchanged objects."""
    if isinstance(node, tuple):
        written = cast("tuple[object, ...]", node)
        items = tuple(rewrite(item) for item in written)
        return node if all(new is old for new, old in zip(items, written)) else items
    if not _is_dataclass_instance(node):
        return node
    changes: dict[str, object] = {}
    for spec in cast(tuple[Field[object], ...], fields(node)):
        name = spec.name
        old = cast(object, getattr(node, name))
        new = (
            rewrite_id(cast(int, old))
            if rewrite_id is not None and name in ("node_id", "callee_node_id")
            else rewrite(old)
        )
        if new is not old:
            changes[name] = new
    return replace(node, **changes) if changes else node


def _is_dataclass_instance(node: object) -> TypeGuard[DataclassInstance]:
    return is_dataclass(type(node))


def refresh_node_ids(program: Program, start_id: int) -> tuple[Program, int]:
    """Copy parsed syntax into a fresh id range, preserving scope's ordering by id."""
    originals: set[int] = set()

    def record(node_id: int) -> int:
        originals.add(node_id)
        return node_id

    def collect(node: object) -> object:
        return rewrite_children(node, collect, rewrite_id=record)

    def refresh(node: object) -> object:
        return rewrite_children(node, refresh, rewrite_id=ids.__getitem__)

    collect(program)
    ids = {old: new for new, old in enumerate(sorted(originals), start_id)}
    return cast("Program", refresh(program)), start_id + len(ids)
