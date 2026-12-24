"""Trait member resolution shared by the whole-program pre-pass and single-module headers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from agnette.agl.builtin_traits import builtin_trait_of
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.traits import ConstraintSpec, InheritedMemberIndex
from agnette.agl.semantics.type_table import (
    MethodDef,
    SuperStep,
    TraitBinding,
    TraitDef,
    TraitMember,
    TypeTable,
    qualified_decl_name,
)
from agnette.agl.semantics.types import (
    FunctionType,
    TraitType,
    TypeVarType,
    fresh_type_var,
    iter_distinct_types,
    substitute,
)
from agnette.agl.syntax.nodes import FuncDef, scope_names, static_trait_items
from agnette.agl.syntax.nodes import TraitDef as TraitDeclaration
from agnette.agl.typecheck.builtin_contracts import check_trait_members, check_trait_type_params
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

    The members of a ``builtin trait`` declaration must match the host contract; they are
    bound with it to its seeded def.
    """
    kind = builtin_trait_of(trait)
    if kind is not None and not kind.has_members:
        return
    key = (mid, scope_names(trait.scope_path), trait.name)
    shell = env.type_table.trait_named(key)
    assert shell is not None
    if kind is not None:
        check_trait_type_params(kind, trait, shell.type_params)
    members: list[TraitMember] = []
    signatures: list[FunctionSignature] = []
    for node in trait.members:
        signature, member = resolve_trait_member_header(env, shell, node, attributes=attributes)
        records[node.node_id] = declared_signature_record(
            mid, node, signature, trait.member_scope_path
        )
        members.append(member)
        signatures.append(signature)
    if kind is None:
        env.register_trait(replace(shell, members=tuple(members)))
    else:
        check_trait_members(kind, trait, signatures, env.type_table)
        env.bind_builtin_trait(TraitBinding(trait.node_id, key, kind, tuple(members)))


def reject_member_name_clashes(
    traits: Iterable[tuple[ModuleId, TraitDeclaration]], table: TypeTable
) -> None:
    """Reject a trait of *traits* whose members share a name along its supertraits.

    That is a member a supertrait declares again, or two distinct members of that name
    inherited from different supertraits or from two applications of one supertrait; one
    member reached along several paths at one application is fine.
    """
    index = InheritedMemberIndex(table)
    for mid, trait in traits:
        shell = table.trait_named((mid, scope_names(trait.scope_path), trait.name))
        assert shell is not None
        inherited = index.of(shell)
        if inherited.clash is not None:
            name, earlier, application = inherited.clash
            raise AglTypeError(
                f"Trait '{qualified_decl_name(shell)}' inherits member '{name}' from both "
                f"'{earlier!r}' and '{application!r}'.",
                span=trait.span,
            )
        for node in trait.members:
            if node.name in inherited.declaring:
                raise AglTypeError(
                    f"Member '{node.name}' of trait '{qualified_decl_name(shell)}' is already "
                    f"declared by its supertrait '{inherited.declaring[node.name]!r}'.",
                    span=node.span,
                )


def prepare_module_trait_members(
    env: TypeEnvironment, mid: ModuleId, resolved: ModuleResolution
) -> None:
    """Resolve every trait member of one module into *env*."""
    records: dict[int, FunctionSignatureRecord] = {}
    for trait in static_trait_items(resolved.program.body.items):
        register_trait_members(env, mid, resolved.attributes, trait, records)
    for node_id, record in records.items():
        env.register_function_signature_by_node_id(node_id, record.signature)
        env.set_binding_type(node_id, record.function_type)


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
    taken = {
        part.name
        for part in iter_distinct_types(owner, alias_args=True)
        if isinstance(part, TypeVarType)
    }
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
    module_id, scope_path, name = env.type_table.trait_source_key(owner.decl_node_id)
    return MethodDef(
        module_id=module_id,
        scope_path=(*scope_path, name),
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
    parameters, which is the evidence the call takes. Built once per member signature.
    """
    module_id, scope_path, name = env.type_table.trait_source_key(trait.decl_node_id)
    return env.receiver_method(
        member,
        lambda signature: MethodDef(
            module_id=module_id,
            scope_path=(*scope_path, name),
            name=member.name,
            decl_node_id=member.decl_node_id,
            signature=signature.value_type,
            receiver_type_param_arity=1,
            type_params=signature.type_params,
            trait_owner=trait.decl_node_id,
        ),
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
