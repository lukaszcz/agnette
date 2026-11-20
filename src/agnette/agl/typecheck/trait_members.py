"""Trait member resolution shared by the whole-program pre-pass and single-module headers."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from agnette.agl.builtin_traits import builtin_trait_of
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.traits import ConstraintSpec, inherited_members
from agnette.agl.semantics.type_table import (
    MethodDef,
    SuperStep,
    TraitDef,
    TraitMember,
    TypeTable,
    qualified_decl_name,
)
from agnette.agl.semantics.types import (
    ExceptionType,
    FunctionType,
    RecordType,
    TraitType,
    Type,
    TypeVarType,
    free_type_vars,
    fresh_type_var,
    substitute,
)
from agnette.agl.syntax.nodes import FuncDef, scope_names, static_trait_items
from agnette.agl.syntax.nodes import TraitDef as TraitDeclaration
from agnette.agl.typecheck.builder import reject_builtin_type_name
from agnette.agl.typecheck.env import (
    AglTypeError,
    ConstructorSignature,
    FunctionSignature,
    MemberScheme,
    ParamSpec,
    TypeEnvironment,
)
from agnette.agl.typecheck.function_inference import (
    FunctionReturnSource,
    FunctionSignatureRecord,
    resolve_trait_member_header,
)
from agnette.agl.zones import ParamZone

if TYPE_CHECKING:
    from agnette.agl.scope.symbols import AttributeFacts, ModuleResolution


def declared_signature_record(
    mid: ModuleId, item: FuncDef, signature: FunctionSignature, scope_path: tuple[str, ...]
) -> FunctionSignatureRecord:
    """The pre-pass record of *item*, declared beneath *scope_path*, with its *signature*."""
    return FunctionSignatureRecord(
        declaration_node_id=item.node_id,
        name=item.name,
        signature=signature,
        function_type=signature.value_type,
        is_builtin=item.is_builtin,
        return_source=FunctionReturnSource.DECLARED,
        module_id=mid,
        declaration_span=item.span,
        scope_path=scope_path,
    )


def register_trait_members(
    env: TypeEnvironment,
    mid: ModuleId,
    attributes: AttributeFacts,
    trait: TraitDeclaration,
    records: dict[int, FunctionSignatureRecord],
) -> None:
    """Resolve *trait*'s member signatures into *records* and its registered members.

    A ``builtin trait`` declaration registers nothing: its seeded def has no members.
    A member that does not lead with `self` cannot be named after a built-in type, as for
    a function; a method may be.
    """
    if builtin_trait_of(trait) is not None:
        return
    shell = env.type_table.trait_named((mid, scope_names(trait.scope_path), trait.name))
    assert shell is not None
    members: list[TraitMember] = []
    for node in trait.members:
        reject_builtin_type_name(node, "trait member", is_method=node.leads_with_self)
        signature, member = resolve_trait_member_header(env, shell, node, attributes=attributes)
        records[node.node_id] = declared_signature_record(
            mid, node, signature, trait.member_scope_path
        )
        members.append(member)
    env.register_trait(replace(shell, members=tuple(members)))


def reject_member_name_clashes(mid: ModuleId, trait: TraitDeclaration, table: TypeTable) -> None:
    """Reject a trait whose members share a name along its supertraits.

    That is a member a supertrait declares again, or two distinct members of that name
    inherited from different supertraits or from two applications of one supertrait; one
    member reached along several paths at one application is fine.
    """
    shell = table.trait_named((mid, scope_names(trait.scope_path), trait.name))
    assert shell is not None
    declaring: dict[str, TraitType] = {}
    for application, member in inherited_members(shell, table):
        earlier = declaring.setdefault(member.name, application)
        if earlier != application:
            raise AglTypeError(
                f"Trait '{qualified_decl_name(shell)}' inherits member '{member.name}' from both "
                f"'{earlier!r}' and '{application!r}'.",
                span=trait.span,
            )
    for node in trait.members:
        if node.name in declaring:
            raise AglTypeError(
                f"Member '{node.name}' of trait '{qualified_decl_name(shell)}' is already declared "
                f"by its supertrait '{declaring[node.name]!r}'.",
                span=node.span,
            )


def prepare_module_trait_members(
    env: TypeEnvironment, mid: ModuleId, resolved: ModuleResolution
) -> None:
    """Resolve every trait member of one module into *env*, for a module checked alone."""
    records: dict[int, FunctionSignatureRecord] = {}
    traits = tuple(static_trait_items(resolved.program.body.items))
    for trait in traits:
        register_trait_members(env, mid, resolved.attributes, trait, records)
    for node_id, record in records.items():
        env.register_function_signature_by_node_id(node_id, record.signature)
        env.set_binding_type(node_id, record.function_type)
    for trait in traits:
        reject_member_name_clashes(mid, trait, env.type_table)


def trait_constructor_signature(
    env: TypeEnvironment, owner: TraitType, type_params: tuple[str, ...]
) -> ConstructorSignature:
    """Return the constructor of *owner*, a trait applied over *type_params*.

    Each member is a named-only field whose type is the member's function type at *owner*'s
    arguments, optional when it has a default body; a supertrait is a constraint.
    """
    trait = env.type_table.traits_by_id()[owner.decl_id]
    arguments = dict(zip(trait.type_params, owner.type_args, strict=True))
    fields = trait_member_fields(env, owner)
    return ConstructorSignature(
        field_names=tuple(fields),
        field_templates=tuple(typ for typ, _scheme in fields.values()),
        field_zones=(ParamZone.NAMED_ONLY,) * len(fields),
        field_has_default=tuple(member.has_default_body for member in trait.members),
        field_schemes=tuple(scheme for _typ, scheme in fields.values()),
        result_template=owner,
        type_params=type_params,
        constraints=tuple(
            ConstraintSpec(substitute(supertrait, arguments), None)
            for supertrait in trait.supertraits
        ),
    )


def trait_member_fields(
    env: TypeEnvironment, owner: TraitType
) -> dict[str, tuple[FunctionType, MemberScheme | None]]:
    """Return each member of the trait *owner* applies, by name, as a constructor field.

    A field is the member's function type and, if the member has type parameters or
    constraints of its own, its scheme. Those parameters are renamed apart from the free
    type variables of *owner*, so they stay distinct from the type arguments substituted
    for the trait's own.
    """
    trait = env.type_table.traits_by_id()[owner.decl_id]
    arguments = dict(zip(trait.type_params, owner.type_args, strict=True))
    taken = free_type_vars(owner)
    fields: dict[str, tuple[FunctionType, MemberScheme | None]] = {}
    for member in trait.members:
        signature = env.member_signature(member)
        own = signature.type_params[len(trait.type_params) :]
        renamed = {name: TypeVarType(fresh_type_var(name, taken)) for name in own}
        substitution = {**arguments, **renamed}
        constraints = tuple(spec.substituted(substitution) for spec in signature.constraints[1:])
        fields[member.name] = (
            substitute(signature.value_type, substitution),
            MemberScheme(tuple(var.name for var in renamed.values()), constraints)
            if own or constraints
            else None,
        )
    return fields


def constructor_fields(
    env: TypeEnvironment, owner: RecordType | ExceptionType | TraitType
) -> dict[str, tuple[Type, MemberScheme | None]]:
    """Each field of the constructor producing *owner* by name: its type, and its scheme.

    An exception's fields include its bases'; a trait's are its members (see
    :func:`trait_member_fields`), the only fields with a scheme.
    """
    if isinstance(owner, TraitType):
        return dict(trait_member_fields(env, owner))
    table = env.type_table
    fields = (
        table.record_fields(owner)
        if isinstance(owner, RecordType)
        else table.exception_fields(owner)
    )
    return {name: (field_type, None) for name, field_type in fields.items()}


def trait_member_method(
    env: TypeEnvironment,
    trait: TraitDef,
    member: TraitMember,
    declaring: TraitType,
    path: tuple[SuperStep, ...],
) -> MethodDef:
    """Return the method *member* is selected as on a value of *trait*.

    *declaring* is the application of the trait declaring *member* over *trait*'s own
    parameters, reached from *trait* by *path* (both trivial for *trait*'s own member).
    The receiver is the declaring trait applied to its own parameters, over which the
    member's scheme is generic like a nominal method's receiver prefix.
    """
    signature = env.member_signature(member)
    owner = env.type_table.traits_by_id()[declaring.decl_id]
    receiver = owner.generic_handle()
    inherited = declaring.decl_id != trait.decl_node_id
    return MethodDef(
        module_id=owner.module_id,
        scope_path=(*owner.scope_path, owner.name),
        name=member.name,
        decl_node_id=member.decl_node_id,
        signature=FunctionType(
            params=(receiver, *signature.value_type.params), result=signature.result
        ),
        receiver_type_param_arity=len(owner.type_params),
        type_params=signature.type_params,
        is_trait_member=True,
        supertrait_application=declaring if inherited else None,
        supertrait_path=path,
    )


def trait_receiver_method(env: TypeEnvironment, trait: TraitDef, member: TraitMember) -> MethodDef:
    """Return the self-member *member* of *trait* as a method of a receiver of its first parameter.

    Like a derived method, its scheme leads with the receiver (``self`` has the trait's first
    type parameter, the only one the receiver binds) and the trait applied to the scheme's
    parameters, which is the evidence the call takes.
    """
    signature = env.member_signature(member)
    return MethodDef(
        module_id=trait.module_id,
        scope_path=(*trait.scope_path, trait.name),
        name=member.name,
        decl_node_id=member.decl_node_id,
        signature=signature.value_type,
        receiver_type_param_arity=1,
        type_params=signature.type_params,
        trait_owner=trait.decl_node_id,
    )


def method_call_signature(env: TypeEnvironment, method: MethodDef) -> FunctionSignature:
    """Return the declared signature of *method*, receiver first.

    A trait member's trait value is its receiver and fills the scheme's first constraint,
    so the signature leads with a receiver parameter and drops that constraint: the
    remaining ones are the evidence a call takes besides the receiver.
    """
    signature = env.function_signature_of(method.decl_node_id)
    if not method.is_trait_member:
        return signature
    receiver = ParamSpec(
        name="self",
        type=method.signature.params[0],
        kind=ParamZone.STANDARD,
        has_default=False,
    )
    return replace(
        signature, params=(receiver, *signature.params), constraints=signature.constraints[1:]
    )
