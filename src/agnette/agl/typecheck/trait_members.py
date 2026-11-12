"""Trait member resolution shared by the whole-program pre-pass and single-module headers."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.traits import ConstraintSpec, inherited_members
from agnette.agl.semantics.type_table import (
    MethodDef,
    SuperStep,
    TraitDef,
    TraitMember,
    TypeTable,
)
from agnette.agl.semantics.types import FunctionType, TraitType, Type, TypeVarType, substitute
from agnette.agl.syntax.nodes import FuncDef, scope_names, static_trait_items
from agnette.agl.syntax.nodes import TraitDef as TraitDeclaration
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.builder import reject_builtin_type_name
from agnette.agl.typecheck.env import (
    AglTypeError,
    ConstructorSignature,
    FunctionSignature,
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

    A member cannot have a default body, so one is rejected, nor can it be named
    after a built-in type.
    """
    shell = env.type_table.trait_named((mid, scope_names(trait.scope_path), trait.name))
    assert shell is not None
    members: list[TraitMember] = []
    for node in trait.members:
        reject_builtin_type_name(node, "trait member")
        signature, member = resolve_trait_member_header(env, shell, node, attributes=attributes)
        if member.has_default_body:
            raise AglTypeError("A trait member cannot have a default body.", span=node.span)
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
                f"Trait '{trait.name}' inherits member '{member.name}' from both "
                f"'{earlier!r}' and '{application!r}'.",
                span=trait.span,
            )
    for node in trait.members:
        if node.name in declaring:
            raise AglTypeError(
                f"Member '{node.name}' of trait '{trait.name}' is already declared "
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


def reject_unconstructible_trait(env: TypeEnvironment, trait: TraitDef, span: SourceSpan) -> None:
    """Reject, at *span*, constructing *trait* when a member forbids it.

    A member with its own type parameters or constraints does.
    """
    for member in trait.members:
        signature = env.member_signature(member)
        if len(signature.type_params) > len(trait.type_params) or len(signature.constraints) > 1:
            raise AglTypeError(
                f"Member '{member.name}' of trait '{trait.name}' has its own type parameters "
                "or constraints, so the trait cannot be constructed.",
                span=span,
            )


def trait_constructor_signature(
    env: TypeEnvironment,
    owner: TraitType,
    type_params: tuple[str, ...],
    span: SourceSpan,
    *,
    gated: bool = True,
) -> ConstructorSignature:
    """Return the constructor of *owner*, a trait applied over *type_params*.

    Each member is a named-only field whose type is the member's function type at *owner*'s
    arguments; a supertrait is a constraint. When *gated*, a trait that cannot be constructed
    is rejected at *span*; a description of the trait passes ``gated=False``.
    """
    trait = env.type_table.traits_by_id()[owner.decl_id]
    arguments = dict(zip(trait.type_params, owner.type_args, strict=True))
    if gated:
        reject_unconstructible_trait(env, trait, span)
    members = trait_member_types(env, owner)
    return ConstructorSignature(
        field_names=tuple(members),
        field_templates=tuple(members.values()),
        field_zones=(ParamZone.NAMED_ONLY,) * len(members),
        field_has_default=(False,) * len(members),
        result_template=owner,
        type_params=type_params,
        constraints=tuple(
            ConstraintSpec(substitute(supertrait, arguments), None)
            for supertrait in trait.supertraits
        ),
    )


def trait_member_types(env: TypeEnvironment, owner: TraitType) -> dict[str, Type]:
    """Return the function type of each member of the trait *owner* applies, by name."""
    trait = env.type_table.traits_by_id()[owner.decl_id]
    arguments = dict(zip(trait.type_params, owner.type_args, strict=True))
    return {
        member.name: substitute(env.member_signature(member).value_type, arguments)
        for member in trait.members
    }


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
    receiver = owner.handle(tuple(TypeVarType(param) for param in owner.type_params))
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
