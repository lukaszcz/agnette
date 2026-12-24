"""Instance headers: head, context, home rule, Paterson conditions and program-wide overlap."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.instance_keys import declaration_name, display_name
from agnette.agl.scope.symbols import DeclarationKey, ModuleResolution
from agnette.agl.semantics.instances import (
    first_paterson_violation,
    heads_equivalent,
    heads_overlap,
)
from agnette.agl.semantics.type_table import DeclKey, InstanceDef, TypeTable
from agnette.agl.semantics.types import (
    EnumType,
    ExceptionType,
    RecordType,
    TraitType,
    Type,
    free_type_vars,
)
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
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.env import AglTypeError, TypeEnvironment
from agnette.agl.typecheck.function_inference import resolve_constraints


def head_home(typ: Type, table: TypeTable) -> ModuleId | None:
    """The module whose instances may name *typ* in their head, ``None`` if it has none.

    A nominal or trait type's is the module declaring it, so only those of a user or
    standard-library declaration have one.
    """
    if isinstance(typ, TraitType):
        kind = table.builtin_trait_kind(typ)
        if kind is not None:
            return next((b.key[0] for b in table.trait_bindings() if b.kind is kind), None)
    if isinstance(typ, (RecordType, EnumType, ExceptionType, TraitType)):
        return None if typ.module_id.is_reserved else typ.module_id
    return None


def _require_home(
    head: TraitType, mid: ModuleId, table: TypeTable, name: str, span: SourceSpan
) -> None:
    """Reject an instance declared in neither its trait's module nor a head type's."""
    homes = [head_home(part, table) for part in (head, *head.type_args)]
    if mid in homes:
        return
    modules = " or ".join(sorted({f"'{home.display()}'" for home in homes if home}))
    raise AglTypeError(
        f"'{name}' must be declared in the module of its trait or of a type in its head: "
        f"{modules}.",
        span=span,
    )


def instance_header(env: TypeEnvironment, mid: ModuleId, item: InstanceDeclaration) -> InstanceDef:
    """Resolve *item*'s head and context, rejecting an ill-formed instance.

    Diagnostics refer to it by :func:`~agnette.agl.scope.instance_keys.display_name`.

    The head is a user trait's application, with every type parameter occurring in it, and
    *mid* is the home of the trait or of one of its arguments (:func:`head_home`). The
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
    _require_home(head, mid, env.type_table, name, item.head.span)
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
    """Whether both are declared in one module with the same head up to renaming parameters."""
    return instance.module_id == other.module_id and heads_equivalent(
        instance.head, instance.type_params, other.head, other.type_params
    )


def prepare_module_instances(
    env: TypeEnvironment, mid: ModuleId, resolved: ModuleResolution
) -> None:
    """Register every instance header of one module.

    An instance the table retains from an earlier incremental entry is replaced by a
    declaration of the same name (:func:`value_declaration_keys`), or by one of the same head
    up to renaming its parameters, however the heads are spelled, named or not. An
    unnamed instance replaces only by head, so it never replaces another trait's. A
    superseded named instance stays usable as a value.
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
        env.register_instance(instance)


def validate_instances(
    own_modules: Mapping[ModuleId, ModuleResolution],
    env_of: Mapping[ModuleId, TypeEnvironment],
    table: TypeTable,
    spans: Mapping[DeclarationKey, SourceSpan],
) -> None:
    """Reject an instance of *own_modules* whose head overlaps another instance's.

    Every registered instance is compared, so overlap is program-wide; instances of other
    modules were compared among themselves when those were prepared. The error is raised
    at the later instance in module order (*own_modules*' own, after all others), spelled
    as its module writes types (*env_of*).
    """
    ranks = {mid: rank for rank, mid in enumerate(own_modules)}

    def position(instance: InstanceDef) -> tuple[int, int, int]:
        # One retained from an earlier incremental entry has no span and precedes all.
        span = spans.get(instance.declaration_key)
        rank = -1 if span is None else ranks.get(instance.module_id, -1)
        return rank, 0 if span is None else span.start_offset, instance.decl_node_id

    earlier: dict[int, list[InstanceDef]] = {}
    for instance in sorted(table.instances(), key=position):
        seen = earlier.setdefault(instance.head.decl_id, [])
        for other in seen:
            if (instance.module_id in ranks or other.module_id in ranks) and heads_overlap(
                instance.head, other.head
            ):
                with env_of[instance.module_id].module_spelling():
                    message = (
                        f"The instance '{instance.display_name}' overlaps "
                        f"'{other.display_name}': '{instance.head!r}' and '{other.head!r}' "
                        "can match the same type."
                    )
                other_span = spans.get(other.declaration_key)
                raise AglTypeError(
                    message,
                    span=spans[instance.declaration_key],
                    related=()
                    if other_span is None
                    else ((f"'{other.display_name}' is declared here", other_span),),
                )
        seen.append(instance)
