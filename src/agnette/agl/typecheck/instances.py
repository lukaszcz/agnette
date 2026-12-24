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
from agnette.agl.semantics.type_table import ConstraintSpec, DeclKey, InstanceDef, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    UnitType,
    free_type_vars,
    with_aliases,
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

    It is the module declaring the outermost alias *typ* is reached through, else the one
    declaring a nominal or trait type, so only those of a user or standard-library
    declaration have one.
    """
    if typ.aliases:
        module = typ.aliases[0].module_id
    elif isinstance(typ, TraitType):
        module = table.trait_source_key(typ.decl_id)[0]
    elif isinstance(typ, (RecordType, EnumType, ExceptionType)):
        module = typ.module_id
    else:
        return None
    return None if module.is_reserved else module


def _require_home(
    head: TraitType, mid: ModuleId, table: TypeTable, name: str, span: SourceSpan
) -> None:
    """Reject an instance declared in neither its trait's module nor a head type's.

    An alias of the whole trait application gives no home.
    """
    homes = [head_home(part, table) for part in (with_aliases(head, ()), *head.type_args)]
    if mid in homes:
        return
    modules = " or ".join(sorted({f"'{home.display()}'" for home in homes if home}))
    raise AglTypeError(
        f"'{name}' must be declared in the module of its trait or of a type in its head: "
        f"{modules}.",
        span=span,
    )


def applies_to_distinct_variables(typ: Type) -> bool:
    """Whether *typ* is a whole declared type: a type or alias applied to distinct variables.

    Built-in types count, a container applying to its element (and key) types. A variable
    written through an alias is not a plain one.
    """
    if typ.aliases:
        arguments = typ.aliases[0].type_args
    else:
        match typ:
            case RecordType() | EnumType() | TraitType():
                arguments = typ.type_args
            case ArrayType():
                arguments = (typ.elem,)
            case DictType():
                arguments = (typ.key, typ.value)
            case (
                ExceptionType()
                | TextType()
                | JsonType()
                | BoolType()
                | IntType()
                | DecimalType()
                | UnitType()
            ):
                arguments = ()
            case _:
                return False
    names = {
        argument.name
        for argument in arguments
        if isinstance(argument, TypeVarType) and not argument.aliases
    }
    return len(names) == len(arguments)


def _check_whole_type_instance(
    head: TraitType,
    context: tuple[ConstraintSpec, ...],
    item: InstanceDeclaration,
    table: TypeTable,
    name: str,
) -> None:
    """Reject an instance of a builtin trait that is not for every value of one declared type.

    Its head applies the trait to whole types. If the trait is implied, its context names
    only implied traits, which every type has.
    """
    for argument in head.type_args:
        if not applies_to_distinct_variables(argument):
            raise AglTypeError(
                f"The head '{head!r}' of '{name}' must apply its trait to a type applied to "
                f"distinct type parameters, not '{argument!r}'; declare a type alias for a "
                "specific application and give the instance to that.",
                span=item.head.span,
            )
    if not table.is_implied(head.decl_id):
        return
    for constraint, spec in zip(item.constraints, context, strict=True):
        if not table.is_implied(spec.trait.decl_id):
            raise AglTypeError(
                f"The context '{spec.trait!r}' of '{name}' is not allowed: every type has "
                f"'{head.name}', so its instances may only require traits every type has.",
                span=constraint.span,
            )


def instance_header(env: TypeEnvironment, mid: ModuleId, item: InstanceDeclaration) -> InstanceDef:
    """Resolve *item*'s head and context, rejecting an ill-formed instance.

    Diagnostics refer to it by :func:`~agnette.agl.scope.instance_keys.display_name`.

    The head is the application of a user trait, or of a builtin one that accepts instances,
    with every type parameter occurring in it (a builtin one's obeys
    :func:`_check_whole_type_instance`), and *mid* is the home of the trait or of one of
    its arguments (:func:`head_home`). The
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
    if builtin is not None and not builtin.accepts_instances:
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
    if builtin is not None:
        _check_whole_type_instance(head, context, item, env.type_table, name)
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
    """Reject an instance declared in *own_modules* whose head overlaps another instance's.

    Every registered instance is compared, so overlap is program-wide; two that *own_modules*
    declare neither of were compared when theirs was checked. The error is raised at the
    later instance in module order (*own_modules*' own, after all others), spelled as its
    module writes types (*env_of*).
    """
    declared = {
        item.node_id: (rank, item.span.start_offset)
        for rank, resolved in enumerate(own_modules.values())
        for item in static_instance_items(resolved.program.body.items)
    }

    def position(instance: InstanceDef) -> tuple[tuple[int, int], int]:
        return declared.get(instance.decl_node_id, (-1, 0)), instance.decl_node_id

    earlier: dict[int, list[InstanceDef]] = {}
    for instance in sorted(table.instances(), key=position):
        seen = earlier.setdefault(instance.head.decl_id, [])
        for other in seen:
            if instance.decl_node_id in declared and heads_overlap(instance.head, other.head):
                with env_of[instance.module_id].module_spelling():
                    message = (
                        f"The instance '{instance.display_name}' overlaps "
                        f"'{other.display_name}': '{instance.head!r}' and '{other.head!r}' "
                        "can match the same type."
                    )
                related: tuple[tuple[str, SourceSpan], ...] = ()
                if other.decl_node_id in declared:
                    where = f"'{other.display_name}' is declared here"
                    related = ((where, spans[other.declaration_key]),)
                raise AglTypeError(
                    message,
                    span=spans[instance.declaration_key],
                    related=related,
                )
        seen.append(instance)
