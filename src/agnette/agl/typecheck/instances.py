"""Instance headers: head, context, Paterson conditions and same-module overlap."""

from __future__ import annotations

from collections.abc import Iterable

from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.instance_keys import declaration_name, display_name
from agnette.agl.scope.symbols import ModuleResolution
from agnette.agl.semantics.instances import (
    first_paterson_violation,
    heads_equivalent,
    heads_overlap,
)
from agnette.agl.semantics.type_table import DeclKey, InstanceDef
from agnette.agl.semantics.types import TraitType, free_type_vars
from agnette.agl.syntax.nodes import (
    FuncDef,
    InstanceDeclaration,
    InstanceValueDef,
    Item,
    LetDecl,
    VarDecl,
    scope_names,
    static_instance_items,
    static_items,
)
from agnette.agl.typecheck.env import AglTypeError, TypeEnvironment
from agnette.agl.typecheck.function_inference import resolve_constraints


def instance_header(env: TypeEnvironment, mid: ModuleId, item: InstanceDeclaration) -> InstanceDef:
    """Resolve *item*'s head and context, rejecting an ill-formed instance.

    Diagnostics refer to it by :func:`~agnette.agl.scope.instance_keys.display_name`.

    The head is a user trait's application, with every type parameter occurring in it. The
    context obeys the Paterson conditions against the head, which guarantees that resolving
    an instance's context terminates.
    """
    name = display_name(item)
    type_vars = frozenset(item.type_params)
    head = env.resolve_type_expr(item.head, span=item.head.span, type_vars=type_vars)
    if not isinstance(head, TraitType):
        raise AglTypeError(
            f"The head of '{name}' must be a trait application, not '{head!r}'.",
            span=item.head.span,
        )
    builtin = env.type_table.builtin_trait_kind(head)
    if builtin is not None:
        raise AglTypeError(
            f"'{head!r}' is a builtin trait and has no user instances (in '{name}').",
            span=item.head.span,
        )
    absent = next((p for p in item.type_params if p not in free_type_vars(head)), None)
    if absent is not None:
        raise AglTypeError(
            f"Type parameter '{absent}' of '{name}' does not occur in its head '{head!r}'.",
            span=item.head.span,
        )
    context = resolve_constraints(env, name, item.constraints, type_vars)
    violation = first_paterson_violation(head, context)
    if violation is not None:
        entry = context[violation.entry].trait
        reason = (
            "is not smaller than"
            if violation.variable is None
            else f"has '{violation.variable}' occurring more often than in"
        )
        raise AglTypeError(
            f"The context '{entry!r}' of '{name}' {reason} its head '{head!r}'; "
            "a context must be strictly smaller (type constructors and variables) than the head, "
            "with no variable occurring more often.",
            span=item.constraints[violation.entry].span,
        )
    return InstanceDef(
        name=declaration_name(item),
        module_id=mid,
        scope_path=scope_names(item.scope_path),
        decl_node_id=item.node_id,
        type_params=item.type_params,
        context=context,
        head=head,
        is_named=item.is_named,
        display_name=name,
        is_block=not isinstance(item, InstanceValueDef),
    )


def value_declaration_keys(items: Iterable[Item], mid: ModuleId) -> frozenset[DeclKey]:
    """The key of each value declaration among *items*: a ``def``, ``let``, ``var`` or instance.

    A declaration of a key supersedes an instance retained under it by an earlier incremental
    entry, whatever kind it is.
    """
    return frozenset(
        (
            mid,
            scope_names(item.scope_path),
            declaration_name(item),
        )
        for item in items
        if isinstance(item, (FuncDef, LetDecl, VarDecl, InstanceDeclaration))
    )


def same_head_instance(instance: InstanceDef, other: InstanceDef) -> bool:
    """Whether both are declared in one scope with the same head up to renaming parameters."""
    return (
        instance.module_id == other.module_id
        and instance.scope_path == other.scope_path
        and heads_equivalent(instance.head, instance.type_params, other.head, other.type_params)
    )


def prepare_module_instances(
    env: TypeEnvironment, mid: ModuleId, resolved: ModuleResolution
) -> None:
    """Register every instance header of one module, rejecting two whose heads overlap.

    An instance the table retains from an earlier incremental entry is replaced by a
    declaration of the same name (:func:`value_declaration_keys`), or by one of the same scope
    and head up to renaming its parameters, however the heads are spelled, named or not. An
    unnamed instance replaces only by head, so it never replaces another trait's. A
    superseded named instance stays usable as a value. An instance whose head overlaps another
    instance's of the same module is rejected.
    """
    table = env.type_table
    table.forget_replaced_instances()
    items = tuple(static_instance_items(resolved.program.body.items))
    current = {item.node_id for item in items}
    # An unnamed instance's key is its spelling, which names no trait: only the head decides.
    superseding = value_declaration_keys(
        (
            item
            for item in static_items(resolved.program.body.items)
            if not (isinstance(item, InstanceDeclaration) and item.name is None)
        ),
        mid,
    )
    for other in table.instances():
        if other.declaration_key in superseding and other.decl_node_id not in current:
            table.supersede_instance(other)
    for item in items:
        instance = instance_header(env, mid, item)
        for other in table.instances_of(instance.head.decl_id):
            if other.decl_node_id not in current and same_head_instance(instance, other):
                table.supersede_instance(other, by=instance)
        for other in table.instances_of(instance.head.decl_id):
            if (
                other.module_id == mid
                and other.decl_node_id != instance.decl_node_id
                and heads_overlap(instance.head, other.head)
            ):
                raise AglTypeError(
                    f"The instance '{instance.display_name}' overlaps '{other.display_name}' in "
                    f"this module: '{instance.head!r}' and '{other.head!r}' can match the "
                    "same type.",
                    span=item.span,
                )
        env.register_instance(instance)
