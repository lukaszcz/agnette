"""The members a block instance defines, matched against its trait's member signatures.

A block instance is sugar for constructing its trait value: each member def stands for the
member's argument, so it is checked at the member's signature with the head's arguments
substituted for the trait's parameters. The def may omit annotations the signature supplies;
what it writes must agree with it.
"""

from __future__ import annotations

from collections.abc import Mapping

from agnette.agl.semantics.traits import InheritedMemberIndex, on_the_variable
from agnette.agl.semantics.type_table import (
    InstanceDef,
    TraitDef,
    TraitMember,
    qualified_decl_name,
)
from agnette.agl.semantics.types import Type, TypeVarType, same_identity, substitute
from agnette.agl.syntax.nodes import FuncDef
from agnette.agl.syntax.nodes import InstanceDef as InstanceBlock
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import TypeExpr
from agnette.agl.typecheck.env import AglTypeError, FunctionSignature, ParamSpec, TypeEnvironment
from agnette.agl.typecheck.function_inference import resolve_constraint_entries
from agnette.util.text import counted

__all__ = ["instance_member_signatures"]


def instance_member_signatures(
    env: TypeEnvironment, instance: InstanceDef, block: InstanceBlock
) -> tuple[FunctionSignature, ...]:
    """Return the signature each member def of *block* is checked at, in source order.

    The signature is the trait member's, at the head's arguments and the def's own type
    parameter names. Its type parameters and constraints lead with those of the instance,
    which the body sees beside its own. The defs must be exactly the trait's own members,
    each at most once, except that a member with a default body may be left out.
    """
    trait = env.type_table.traits_by_id()[instance.head.decl_id]
    arguments = dict(zip(trait.type_params, instance.head.type_args, strict=True))
    members = {member.name: member for member in trait.members}
    defined: set[str] = set()
    signatures: list[FunctionSignature] = []
    for node in block.members:
        if node.name in defined:
            raise AglTypeError(
                f"Member '{node.name}' is defined twice in '{instance.display_name}'.",
                span=node.span,
            )
        defined.add(node.name)
        member = members.get(node.name)
        if member is None:
            raise AglTypeError(_extra_member_message(env, trait, instance, node), span=node.span)
        signatures.append(_member_signature(env, instance, arguments, member, node))
    missing = [
        member.name
        for member in trait.members
        if not member.has_default_body and member.name not in defined
    ]
    if missing:
        raise AglTypeError(
            f"'{instance.display_name}' is missing "
            f"{'the member' if len(missing) == 1 else 'the members'} "
            f"{', '.join(f"'{name}'" for name in missing)} of '{qualified_decl_name(trait)}', "
            f"which {'has' if len(missing) == 1 else 'have'} no default body.",
            span=block.span,
        )
    return tuple(signatures)


def _extra_member_message(
    env: TypeEnvironment, trait: TraitDef, instance: InstanceDef, node: FuncDef
) -> str:
    """Describe why *node* is no member the instance of *trait* may define."""
    if node.name in InheritedMemberIndex(env.type_table).of(trait).declaring:
        return (
            f"'{node.name}' is a member of a supertrait of '{qualified_decl_name(trait)}'; "
            f"'{instance.display_name}' defines only the members of its own trait."
        )
    return (
        f"'{qualified_decl_name(trait)}' has no member '{node.name}' "
        f"for '{instance.display_name}' to define."
    )


def _member_signature(
    env: TypeEnvironment,
    instance: InstanceDef,
    arguments: Mapping[str, Type],
    member: TraitMember,
    node: FuncDef,
) -> FunctionSignature:
    """Match *node* with *member*'s signature at *arguments*; return the one it is checked at."""
    scheme = env.member_signature(member)
    own = scheme.type_params[len(arguments) :]
    where = f"member '{node.name}' of '{instance.display_name}'"
    if len(node.type_params) != len(own):
        raise AglTypeError(
            f"The {where} must declare {counted(len(own), 'type parameter')}, as the trait "
            f"member does, not {len(node.type_params)}.",
            span=node.span,
        )
    substitution = {
        **arguments,
        **{name: TypeVarType(written) for name, written in zip(own, node.type_params)},
    }
    rigid = frozenset((*instance.type_params, *node.type_params))
    # Specialization can make one required entry entail another; match both in order.
    constraints = resolve_constraint_entries(env, node.constraints, rigid)
    expected = tuple(spec.trait for spec in scheme.constraints[1:])
    if tuple(spec.trait for spec in constraints) != tuple(
        on_the_variable(substitute(trait, substitution), env.type_table) for trait in expected
    ):
        raise AglTypeError(
            f"The constraints of the {where} must be those of the trait member, "
            "up to the renaming of type parameters.",
            span=node.span,
        )
    if len(node.params) != len(scheme.params):
        raise AglTypeError(
            f"The {where} takes {counted(len(node.params), 'parameter')}, but the trait member "
            f"takes {len(scheme.params)}.",
            span=node.span,
        )
    params: list[ParamSpec] = []
    for param, spec in zip(node.params, scheme.params):
        if param.name != spec.name:
            raise AglTypeError(
                f"Parameter '{param.name}' of the {where} must be named '{spec.name}', "
                "as in the trait member.",
                span=param.span,
            )
        if param.default is not None:
            raise AglTypeError(
                f"Parameter '{param.name}' of the {where} has a default: defaults belong to "
                "the trait member.",
                span=param.span,
            )
        typ = substitute(spec.type, substitution)
        if param.type_expr is not None:
            _require_annotation(env, param.type_expr, typ, rigid, where, param.span)
        params.append(ParamSpec(spec.name, typ, spec.kind, has_default=False))
    result = substitute(scheme.result, substitution)
    if node.return_type is not None:
        _require_annotation(env, node.return_type, result, rigid, where, node.span)
    return FunctionSignature(
        params=tuple(params),
        result=result,
        type_params=(*instance.type_params, *node.type_params),
        constraints=(*instance.context, *constraints),
    )


def _require_annotation(
    env: TypeEnvironment,
    annotation: TypeExpr,
    expected: Type,
    rigid: frozenset[str],
    where: str,
    span: SourceSpan,
) -> None:
    """Require the written type *annotation* to be *expected*, the trait member's own."""
    written = env.resolve_type_expr(annotation, span=span, type_vars=rigid)
    if not same_identity(written, expected):
        raise AglTypeError(
            f"The annotation '{written!r}' in the {where} must be '{expected!r}', "
            "the type the trait member gives it.",
            span=span,
        )
