"""Trait member resolution shared by the whole-program pre-pass and single-module headers."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.traits import inherited_members
from agnette.agl.semantics.type_table import TraitMember, TypeTable
from agnette.agl.semantics.types import TraitType
from agnette.agl.syntax.nodes import FuncDef, scope_names, static_trait_items
from agnette.agl.syntax.nodes import TraitDef as TraitDeclaration
from agnette.agl.typecheck.builder import reject_builtin_type_name
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, TypeEnvironment
from agnette.agl.typecheck.function_inference import (
    FunctionReturnSource,
    FunctionSignatureRecord,
    resolve_trait_member_header,
)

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
