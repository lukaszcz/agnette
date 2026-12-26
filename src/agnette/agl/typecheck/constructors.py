"""Constructor (record/enum-variant/exception, generic + cross-module) call/value checker.

Driven by ``_Checker`` via the narrow ``ConstructorCheckCtx`` Protocol.  All
logic lives here; the host checker instantiates ``ConstructorChecker(self)``
and delegates the constructor dispatch branches in ``_check_varref`` and
``_check_call`` to the public entry points.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Protocol, TypeGuard, cast
from weakref import proxy

from agnette.agl.diagnostics import type_name_not_a_value, wrong_type_argument_count
from agnette.agl.scope.symbols import ConstructorRef
from agnette.agl.semantics.traits import ConstraintSpec
from agnette.agl.semantics.type_table import has_widening_sources
from agnette.agl.semantics.types import (
    EnumType,
    ExceptionType,
    FunctionType,
    RecordType,
    TraitType,
    Type,
    TypeTemplate,
    TypeVarType,
    contains_inference_var,
    drop_aliases_mentioning,
    has_aliases,
    significant_type_vars,
    substitute,
)
from agnette.agl.syntax.nodes import (
    Call,
    CallArg,
    Expr,
    NamedArg,
    Placeholder,
    QualifierChain,
    VarRef,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import TypeExpr, render_qualified_name
from agnette.agl.typecheck.arguments import bind_constructor_args
from agnette.agl.typecheck.env import (
    AglTypeError,
    ConstructorSignature,
    MemberScheme,
    PartialCalleeKind,
    TypeEnvironment,
)
from agnette.agl.typecheck.inference import ConstraintRole, InferenceEngine
from agnette.agl.typecheck.trait_members import trait_constructor_signature
from agnette.agl.zones import ParamZone


def _nominal_fields(env: TypeEnvironment, owner: RecordType | ExceptionType) -> Mapping[str, Type]:
    """Each field of *owner*'s constructor by name; an exception's include its bases'."""
    table = env.type_table
    return (
        table.record_fields(owner)
        if isinstance(owner, RecordType)
        else table.exception_fields(owner)
    )


def constructor_signature_of_nominal(
    env: TypeEnvironment,
    owner: RecordType | ExceptionType | TraitType,
    type_params: tuple[str, ...],
) -> ConstructorSignature:
    """Return the signature of the constructor producing *owner*.

    *owner* applies its declaration to arguments over *type_params*; the
    fields -- an exception's including its bases' -- are read by *owner*'s
    declaration identity with those arguments substituted. A trait's fields
    are its members.
    """
    if isinstance(owner, TraitType):
        return trait_constructor_signature(env, owner, type_params)
    table = env.type_table
    fields = _nominal_fields(env, owner)
    return ConstructorSignature(
        field_names=tuple(fields),
        field_templates=tuple(fields.values()),
        field_zones=tuple(zone for _name, zone in table.field_kinds(owner)),
        field_has_default=tuple(flag for _name, flag in table.field_has_default(owner)),
        field_schemes=(None,) * len(fields),
        result_template=owner,
        type_params=type_params,
    )


def instantiated_signature(
    sig: ConstructorSignature, variables: Mapping[str, Type]
) -> ConstructorSignature:
    """*sig* at the occurrence that instantiates its type parameters as *variables*."""
    return sig.mapped(lambda typ: substitute(typ, variables))


def with_checked_members(
    sig: ConstructorSignature, members: Mapping[str, tuple[Type, MemberScheme]]
) -> ConstructorSignature:
    """*sig* with each field in *members* given the type and scheme its argument was checked at."""
    return replace(
        sig,
        field_templates=tuple(
            members[name][0] if name in members else typ
            for name, typ in zip(sig.field_names, sig.field_templates, strict=True)
        ),
        field_schemes=tuple(
            members[name][1] if name in members else scheme
            for name, scheme in zip(sig.field_names, sig.field_schemes, strict=True)
        ),
    )


def _constructible_nominal(
    template: Type, spelling: str, span: SourceSpan
) -> RecordType | ExceptionType | TraitType:
    """Return *template*, the record, exception or trait a constructor written *spelling* denotes.

    Scope presumes an alias constructible when it selects no declaration for
    the alias's target; the checked target decides.
    """
    if not isinstance(template, (RecordType, ExceptionType, TraitType)):
        raise type_name_not_a_value(spelling, span)
    return template


def constructed_template(
    env: TypeEnvironment, ctor_ref: ConstructorRef, *, applied: bool = False
) -> TypeTemplate:
    """Return the type *ctor_ref* constructs, quantified over its type parameters.

    A declaration is read by its identity. An alias is its checked template,
    or the member ``ctor_ref.member`` of that template for an alias of an
    enum; only the alias parameters the result mentions quantify it, since
    a parameter it does not mention is neither inferable nor significant
    (:func:`significant_type_vars`).
    An alias applied to such a parameter does not name the result, unless the
    constructor is *applied* to explicit type arguments, which supply it.
    """
    declaration = env.type_table.get_by_id(
        ctor_ref.owner_decl_node_id
    ) or env.type_table.trait_declared_at(ctor_ref.owner_decl_node_id)
    if declaration is not None:
        return TypeTemplate(
            declaration.generic_handle(),
            declaration.type_params,
        )
    # Scope publishes an alias constructor only for a declared, checked alias.
    source = env.declared_type_template(
        ctor_ref.owner_module_id, ctor_ref.owner_name, scope_path=ctor_ref.owner_path
    )
    template = source.template
    if ctor_ref.member is not None:
        # Scope selects a member only through an alias whose target is an enum
        # declaring it.
        template = env.type_table.enum_member_names(cast(EnumType, template))[ctor_ref.member]
    mentioned = significant_type_vars(template)
    if not applied:
        template = drop_aliases_mentioning(
            template,
            lambda node: isinstance(node, TypeVarType) and node.name not in mentioned,
        )
    type_params = tuple(param for param in source.type_params if param in mentioned)
    return TypeTemplate(template, type_params)


def constructor_signature_of(
    env: TypeEnvironment,
    ctor_ref: ConstructorRef,
    span: SourceSpan,
    *,
    spelling: str,
    applied: bool = False,
) -> tuple[ConstructorRef, ConstructorSignature]:
    """Return *ctor_ref*, written *spelling*, with its type's parameters and its signature.

    Scope owns the source spelling and identity; :func:`constructed_template`
    reads the constructed type from that identity.
    """
    template = constructed_template(env, ctor_ref, applied=applied)
    owner = _constructible_nominal(template.template, spelling, span)
    return replace(ctor_ref, type_params=template.type_params), constructor_signature_of_nominal(
        env, owner, template.type_params
    )


def applies_owner(qualifier: QualifierChain | None) -> TypeGuard[QualifierChain]:
    """Whether *qualifier* applies its final owner to explicit type arguments."""
    return (
        qualifier is not None
        and bool(qualifier.segments)
        and qualifier.segments[-1].type_args is not None
    )


def applied_owner_member(
    env: TypeEnvironment,
    qualifier: QualifierChain | None,
    member: str,
    *,
    type_vars: frozenset[str],
    span: SourceSpan,
) -> RecordType | TraitType | None:
    """Return the member ``Owner[A]::member`` selects when *qualifier* applies its owner.

    A record's or trait's own constructor spelling (``Box[int]::Box``) selects it
    at those arguments.
    """
    if not applies_owner(qualifier):
        return None
    selection = env.owner_type_for_qualifier(qualifier, span=span, type_vars=type_vars)
    owner = None if selection is None else selection[0]
    if owner is None or isinstance(owner, (RecordType, TraitType)):
        return owner
    return env.owner_inline_member(cast(EnumType, owner), member)


def selected_constructor_signature(
    env: TypeEnvironment,
    ref: VarRef,
    ctor_ref: ConstructorRef,
    span: SourceSpan,
    *,
    type_vars: frozenset[str],
    applied: bool = False,
) -> tuple[ConstructorRef, ConstructorSignature]:
    """Return the constructor *ctor_ref* that *ref* spells, and its signature.

    An applied owner ``Owner[A]::Member`` selects the member concretely at
    those arguments; any other spelling constructs what *ctor_ref* identifies.
    """
    member = applied_owner_member(
        env, ref.qualifier, ctor_ref.member or ctor_ref.owner_name, type_vars=type_vars, span=span
    )
    if member is None:
        return constructor_signature_of(
            env,
            ctor_ref,
            span,
            spelling=render_qualified_name(ref.qualifier, ref.name),
            applied=applied,
        )
    return replace(ctor_ref, type_params=()), constructor_signature_of_nominal(env, member, ())


# ---------------------------------------------------------------------------
# Narrow context Protocol
# ---------------------------------------------------------------------------


class ConstructorCheckCtx(Protocol):
    """The minimal _Checker surface the constructor checker needs."""

    _env: TypeEnvironment
    _current_type_vars: frozenset[str]

    def _record_constructor_call_binding(self, node_id: int, binding: dict[str, Expr]) -> None: ...

    def _record_constructor_signature(
        self, node_id: int, signature: ConstructorSignature
    ) -> None: ...

    def _register_trait_obligation(
        self,
        constraints: tuple[ConstraintSpec, ...],
        type_args: Mapping[str, Type],
        *,
        node_id: int,
        span: SourceSpan,
        subject: str,
        reading: Type | None = None,
    ) -> None: ...

    def _parse_reading(self, value_type: Type) -> Type | None: ...

    def _record_partial_call(
        self,
        node: Call,
        binding: Sequence[CallArg | None],
        hole_indices: Mapping[int, int],
        *,
        callee_kind: PartialCalleeKind = "declared",
    ) -> None: ...

    def _check_expr(self, expr: Expr, *, expected: Type | None) -> Type: ...

    def _assert_assignable_from(
        self, value_type: Type, target_type: Type, span: SourceSpan, expr: Expr
    ) -> None: ...

    def _argument_check_order(self, binding: Sequence[CallArg | None]) -> tuple[int, ...]: ...

    def _constrain_argument(
        self,
        slot_type: Type,
        arg_expr: Expr,
        *,
        role: ConstraintRole,
        subject: str,
        error_subject: str,
        widens_to: Type | None = None,
        solved_context: bool = False,
    ) -> Type: ...

    def _constrain_polymorphic_argument(
        self,
        template: Type,
        scheme: MemberScheme,
        variables: Mapping[str, Type],
        arg_expr: Expr,
        *,
        subject: str,
        error_subject: str,
    ) -> tuple[Type, MemberScheme]: ...

    def _instantiate_generic_constructor_value(
        self,
        *,
        type_params: tuple[str, ...],
        field_templates: tuple[Type, ...],
        result_template: Type,
        constraints: tuple[ConstraintSpec, ...],
        node_id: int,
        span: SourceSpan,
        expected: Type | None,
        subject: str,
        all_defaulted: bool = False,
    ) -> tuple[Type, Mapping[str, Type]]: ...

    def _zonk_constructor_owner[N: RecordType | EnumType | ExceptionType | TraitType](
        self, owner: N
    ) -> N: ...

    def _active_inference_engine(self) -> InferenceEngine: ...

    def _set_generic_constructor_result_provenance(
        self,
        node_id: int,
        result_template: Type,
        field_templates: Mapping[str, Type],
        bound_exprs: Mapping[str, CallArg],
    ) -> None: ...

    def _frame_generic_constraint_error(
        self, exc: AglTypeError, exprs: tuple[Expr, ...]
    ) -> AglTypeError: ...


# ---------------------------------------------------------------------------
# Collaborator class
# ---------------------------------------------------------------------------


class ConstructorChecker:
    """Type-checking collaborator for constructor call and value nodes.

    Instantiated once per ``_Checker`` instance (``self._constructors``).
    Handles record, enum-variant, exception, generic, and cross-module
    constructor checking; ``_Checker`` delegates the relevant branches in
    ``_check_varref`` and ``_check_call`` here.
    """

    def __init__(self, ctx: ConstructorCheckCtx) -> None:
        # The checker owns this helper; do not keep the checker alive.
        self._ctx = cast(ConstructorCheckCtx, proxy(ctx))

    # --- Generic constructor as value ---

    def check_generic_constructor_as_value(
        self,
        *,
        ctor_ref: ConstructorRef,
        node_id: int,
        span: SourceSpan,
        expected: Type | None,
        sig: ConstructorSignature,
    ) -> Type:
        """Handle a constructor instantiated by the solver, used as a bare value.

        For nullary variants (no fields) and for a payload constructor whose
        fields all have declared defaults: instantiate from the expected
        nominal type. For a constructor with a required field: instantiate to
        a FunctionType from expected FunctionType.
        """
        self._reject_polymorphic_function_value(sig, span)
        result, variables = self._ctx._instantiate_generic_constructor_value(
            type_params=ctor_ref.type_params,
            field_templates=sig.field_templates,
            result_template=sig.result_template,
            constraints=sig.constraints,
            node_id=node_id,
            span=span,
            expected=expected,
            subject=ctor_ref.owner_name,
            all_defaulted=all(sig.field_has_default),
        )
        self._ctx._record_constructor_signature(node_id, instantiated_signature(sig, variables))
        return self._contextualize_member_result(result, expected, span, ctor_ref.owner_name)

    def _contextualize_member_result(
        self, result: Type, expected: Type | None, span: SourceSpan, owner_name: str
    ) -> Type:
        """Apply an enum result context to a constructor function value only."""
        if (
            isinstance(result, FunctionType)
            and isinstance(expected, FunctionType)
            and self._unify_member_with_expected(result.result, expected.result, span, owner_name)
        ):
            return replace(result, result=expected.result)
        return result

    def _unify_member_with_expected(
        self, result: Type, expected: Type | None, span: SourceSpan, owner_name: str
    ) -> bool:
        """Specialize a member constructor's record result against an expected enum slot.

        Returns whether *result* is a member of *expected* and was unified with
        the enum's own instantiation of it -- the step that lets an expected
        enum type settle the member's type arguments.
        """
        if not isinstance(result, RecordType) or not isinstance(expected, EnumType):
            return False
        expected_member = self._ctx._env.type_table.enum_member_by_decl(expected, result.decl_id)
        if expected_member is None:
            return False
        engine = self._inference_engine()
        engine.unify(
            result,
            expected_member,
            engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=owner_name),
        )
        return True

    @staticmethod
    def _reject_polymorphic_function_value(sig: ConstructorSignature, span: SourceSpan) -> None:
        """Reject a constructor value that would take a polymorphic member as a parameter.

        A function parameter has a monomorphic type, so a trait whose member has type
        parameters or constraints of its own is built by a call that supplies it. A constructor
        whose members all have defaults is no function and takes no member.
        """
        if all(sig.field_has_default):
            return
        for name, scheme in zip(sig.field_names, sig.field_schemes, strict=True):
            if scheme is not None:
                raise AglTypeError(
                    f"Member '{name}' of trait '{sig.result_template!r}' has type parameters "
                    "or constraints of its own, so the constructor cannot be used as a function "
                    "value; call it with the members.",
                    span=span,
                )

    # --- Generic constructor type-apply as value (explicit type args) ---

    def _instantiate_constructor_value(
        self,
        *,
        type_params: tuple[str, ...],
        type_args: tuple[TypeExpr, ...],
        sig: ConstructorSignature,
        node_id: int,
        span: SourceSpan,
    ) -> Type:
        """Instantiate a generic constructor value from explicit type arguments.

        Shared core of the bare and qualified type-apply-as-value paths. A
        constructor with a required field yields a ``FunctionType`` from its
        field types to its concrete member record; a fieldless one, or one
        whose fields all have declared defaults, constructs that record
        immediately.
        """
        self._reject_polymorphic_function_value(sig, span)
        subst = {
            p: self._ctx._env.resolve_type_expr(
                ta, span=span, type_vars=self._ctx._current_type_vars
            )
            for p, ta in zip(type_params, type_args)
        }
        instantiated = instantiated_signature(sig, subst)
        self._ctx._record_constructor_signature(node_id, instantiated)
        concrete_params = instantiated.field_templates
        concrete_result = instantiated.result_template
        self._ctx._register_trait_obligation(
            sig.constraints,
            subst,
            node_id=node_id,
            span=span,
            subject=sig.result_template.name,
            reading=self._ctx._parse_reading(concrete_result),
        )
        if not concrete_params or all(sig.field_has_default):
            return concrete_result
        return FunctionType(params=concrete_params, result=concrete_result)

    def _inline_enum_owner_type_params(self, ctor_ref: ConstructorRef) -> tuple[str, ...] | None:
        """Return the generic owner parameters for an inline member constructor.

        A direct member reference normally applies just the parameters captured
        by that member record. Its enclosing enum is a second, unambiguous
        application target only when the member's captured parameters agree
        with the selected constructor metadata.
        """
        if not ctor_ref.owner_path:
            return None
        enum_name = ctor_ref.owner_path[-1]
        enum_path = ctor_ref.owner_path[:-1]
        enum_gdef = self._ctx._env.get_generic_type_from_module(
            ctor_ref.owner_module_id, enum_name, scope_path=enum_path
        )
        if enum_gdef is None:
            scoped_name = "::".join((*enum_path, enum_name))
            enum_gdef = self._ctx._env.get_generic_type(scoped_name)
        if enum_gdef is None or not isinstance(enum_gdef.template, EnumType):
            return None
        member = self._ctx._env.type_table.enum_member_by_decl(
            enum_gdef.template, ctor_ref.owner_decl_node_id
        )
        if member is None:
            return None
        captured = tuple(
            argument.name for argument in member.type_args if isinstance(argument, TypeVarType)
        )
        return enum_gdef.type_params if captured == ctor_ref.type_params else None

    def _explicit_constructor_type_params(
        self, ctor_ref: ConstructorRef, type_args: tuple[TypeExpr, ...], span: SourceSpan
    ) -> tuple[str, ...]:
        """Select direct-member or owner parameters for explicit type arguments.

        An alias constructor takes the alias's declared parameters.
        """
        if len(type_args) == len(ctor_ref.type_params):
            return ctor_ref.type_params
        owner_type_params = self._inline_enum_owner_type_params(ctor_ref)
        if owner_type_params is not None and len(type_args) == len(owner_type_params):
            return owner_type_params
        if not ctor_ref.type_params and owner_type_params is None:
            raise AglTypeError(
                f"'{ctor_ref.owner_name}' is not a generic constructor and does not accept "
                "type arguments.",
                span=span,
            )
        raise AglTypeError(
            wrong_type_argument_count(
                f"'{ctor_ref.owner_name}'", len(ctor_ref.type_params), len(type_args)
            )
            + ".",
            span=span,
        )

    def check_constructor_type_apply(
        self,
        *,
        ref: VarRef,
        ctor_ref: ConstructorRef,
        type_args: tuple[TypeExpr, ...],
        span: SourceSpan,
        expected: Type | None,
    ) -> Type:
        """Type the constructor *ref* spells, explicitly instantiated and used as a value.

        Direct members accept their captured parameters.  An inline generic
        enum member also accepts its owner's complete parameter list, which is
        substituted through the member's captured result and field templates.
        """
        type_params = self._explicit_constructor_type_params(ctor_ref, type_args, span)
        ctor_ref, sig = constructor_signature_of(
            self._ctx._env,
            ctor_ref,
            span,
            spelling=render_qualified_name(ref.qualifier, ref.name),
            applied=True,
        )
        self.reject_opaque_constructor(sig.result_template, span)
        result = self._instantiate_constructor_value(
            type_params=type_params, type_args=type_args, sig=sig, node_id=ref.node_id, span=span
        )
        return self._contextualize_member_result(result, expected, span, ctor_ref.owner_name)

    # --- Generic constructor call (private helper) ---

    def _check_generic_constructor_call(
        self,
        *,
        node_type_args: tuple[TypeExpr, ...],
        ctor_ref: ConstructorRef,
        node: Call,
        expected: Type | None,
        hole_indices: Mapping[int, int],
        sig: ConstructorSignature,
    ) -> Type:
        """Check a generic constructor call through the expression-region solver."""
        span = node.span
        owner_name = ctor_ref.owner_name
        type_params = ctor_ref.type_params
        field_kinds = sig.field_kinds
        bound_exprs = bind_constructor_args(
            field_kinds,
            node.args,
            node.named_args,
            has_default=sig.field_has_default,
            call_span=span,
            context_desc=lambda: f"constructor '{owner_name}'",
        )

        # The fields the context fixes to a type that other types widen to.
        widened: Mapping[str, Type] = {}
        # Whether the context has solved parameters the arguments are checked against.
        solved_context = False
        if node_type_args:
            subst = {
                type_param: self._ctx._env.resolve_type_expr(
                    type_arg, span=span, type_vars=self._ctx._current_type_vars
                )
                for type_param, type_arg in zip(type_params, node_type_args, strict=True)
            }
            variables: Mapping[str, Type] = subst
            instantiated = instantiated_signature(sig, variables)
            result = instantiated.result_template
        else:
            engine = self._inference_engine()
            inferred = engine.fresh_variables(type_params)
            variables = inferred
            instantiated = instantiated_signature(sig, variables)
            result = instantiated.result_template
            self._unify_member_with_expected(result, expected, span, owner_name)
            # The expected type fixes the parameters before the arguments are checked: a
            # lambda without annotations takes its parameter types from it, and other
            # arguments widen to them.
            if expected is not None and not hole_indices:
                engine.complete_from_context(
                    result,
                    expected,
                    engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=owner_name),
                )
                solved_context = True
                # An alias the context states holds as if written out: siblings of it do not
                # join past it. One collected from other values is not in *expected*.
                stated = {
                    param: solved
                    for param, typ in inferred.items()
                    if has_aliases(solved := engine.zonk(typ))
                    and not contains_inference_var(solved)
                }
                if stated:
                    variables = {**inferred, **stated}
                    instantiated = instantiated_signature(sig, variables)
                    result = instantiated.result_template
                widened = {
                    name: target
                    for name, template in zip(sig.field_names, instantiated.field_templates)
                    if (target := self._widening_target(template)) is not None
                }
            for type_param in type_params:
                engine.require_solved(
                    inferred[type_param],
                    engine.origin(
                        span,
                        role=ConstraintRole.EXPECTED_RESULT,
                        subject=owner_name,
                        type_param=type_param,
                    ),
                )

        self._ctx._register_trait_obligation(
            sig.constraints,
            variables,
            node_id=node.node_id,
            span=span,
            subject=owner_name,
            reading=self._ctx._parse_reading(instantiated.result_template),
        )
        field_types = instantiated.field_templates
        fields_by_name = dict(zip(sig.field_names, field_types, strict=True))
        # What each polymorphic member's argument was checked against, in place of the
        # declaration's own parameters.
        checked_members: dict[str, tuple[Type, MemberScheme]] = {}
        participants = tuple(
            expr for expr in bound_exprs.values() if not isinstance(expr, Placeholder)
        )
        # A polymorphic member's argument is checked last, once the others have fixed the
        # trait's parameters its scheme may mention.
        arguments = tuple(bound_exprs.get(name) for name, _kind in field_kinds)
        by_context = tuple(field_kinds[i] for i in self._ctx._argument_check_order(arguments))
        in_order = (
            *(kind for kind in by_context if sig.scheme_of(kind[0]) is None),
            *(kind for kind in field_kinds if sig.scheme_of(kind[0]) is not None),
        )
        try:
            for field_name, _field_kind in in_order:
                bound_expr = bound_exprs.get(field_name)
                if bound_expr is None:
                    continue
                scheme = sig.scheme_of(field_name)
                if scheme is None:
                    if not isinstance(bound_expr, Placeholder):
                        self._ctx._constrain_argument(
                            fields_by_name[field_name],
                            bound_expr,
                            role=ConstraintRole.CONSTRUCTOR_FIELD,
                            subject=field_name,
                            error_subject=f"constructor '{owner_name}'",
                            widens_to=widened.get(field_name),
                            solved_context=solved_context,
                        )
                elif isinstance(bound_expr, Placeholder) or hole_indices:
                    raise AglTypeError(
                        f"Member '{field_name}' of trait '{owner_name}' has type parameters or "
                        "constraints of its own, so it cannot be part of a partial application.",
                        span=bound_expr.span,
                    )
                else:
                    checked_members[field_name] = self._ctx._constrain_polymorphic_argument(
                        sig.field_templates[sig.field_names.index(field_name)],
                        scheme,
                        variables,
                        bound_expr,
                        subject=field_name,
                        error_subject=f"constructor '{owner_name}'",
                    )
        except AglTypeError as exc:
            framed = self._ctx._frame_generic_constraint_error(exc, participants)
            if framed is exc:
                raise
            raise framed from exc
        self._ctx._record_constructor_signature(
            node.node_id, with_checked_members(instantiated, checked_members)
        )

        produced = self._constructor_call_result_type(
            field_kinds, fields_by_name, result, bound_exprs, hole_indices
        )
        contextualized = self._contextualize_member_result(produced, expected, span, owner_name)
        if expected is not None and not node_type_args:
            engine = self._inference_engine()
            if contextualized is produced:
                engine.complete_from_context(
                    produced,
                    expected,
                    engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=owner_name),
                )
        self._record_call_binding(node, bound_exprs, hole_indices, field_kinds)
        if not node_type_args:
            self._ctx._set_generic_constructor_result_provenance(
                node.node_id,
                sig.result_template,
                dict(zip(sig.field_names, sig.field_templates, strict=True)),
                bound_exprs,
            )
        return contextualized

    def _inference_engine(self) -> InferenceEngine:
        """Return the active shared solver for a generic constructor occurrence."""
        return self._ctx._active_inference_engine()

    def _widening_target(self, field_type: Type) -> Type | None:
        """The type the context fixed *field_type* to, if other types widen to it."""
        engine = self._inference_engine()
        fixed = engine.zonk(engine.expectation(field_type, keep_params=False))
        if contains_inference_var(field_type) and not contains_inference_var(fixed):
            if has_widening_sources(self._ctx._env.type_table, fixed):
                return fixed
        return None

    # --- Constructor call helpers ---

    def _record_call_binding(
        self,
        node: Call,
        bound_exprs: Mapping[str, CallArg],
        hole_indices: Mapping[int, int],
        field_kinds: tuple[tuple[str, ParamZone], ...],
    ) -> None:
        """Record a complete call's field binding, or a partial call's."""
        supplied = {
            name: arg for name, arg in bound_exprs.items() if not isinstance(arg, Placeholder)
        }
        if len(supplied) == len(bound_exprs):
            self._ctx._record_constructor_call_binding(node.node_id, supplied)
        else:
            self._ctx._record_partial_call(
                node,
                tuple(bound_exprs.get(name) for name, _kind in field_kinds),
                hole_indices,
                callee_kind="constructor",
            )

    @staticmethod
    def _constructor_call_result_type(
        field_kinds: tuple[tuple[str, ParamZone], ...],
        field_types: Mapping[str, Type],
        result: Type,
        bound_exprs: Mapping[str, CallArg],
        hole_indices: Mapping[int, int],
    ) -> Type:
        if not hole_indices:
            return result
        hole_types = {
            hole_indices[bound_expr.node_id]: field_types[fname]
            for fname, _fkind in field_kinds
            if isinstance(bound_expr := bound_exprs.get(fname), Placeholder)
        }
        return FunctionType(
            params=tuple(hole_types[index] for index in range(len(hole_indices))),
            result=result,
        )

    def _finish_constructor_call(
        self,
        *,
        owner: RecordType | ExceptionType,
        field_kinds: tuple[tuple[str, ParamZone], ...],
        bound_exprs: Mapping[str, CallArg],
        node: Call | None,
        hole_indices: Mapping[int, int],
    ) -> Type:
        owner = self._ctx._zonk_constructor_owner(owner)
        fields = _nominal_fields(self._ctx._env, owner)

        if node is not None:
            self._record_call_binding(node, bound_exprs, hole_indices, field_kinds)

        # Type-check each supplied field. Placeholder fields are checked when
        # the produced function is invoked.
        for fname, _fkind in field_kinds:
            expected_field_type = fields[fname]
            arg_expr = bound_exprs.get(fname)
            if arg_expr is None or isinstance(arg_expr, Placeholder):
                continue
            arg_type = self._ctx._check_expr(arg_expr, expected=expected_field_type)
            self._ctx._assert_assignable_from(
                arg_type, expected_field_type, arg_expr.span, arg_expr
            )

        return self._constructor_call_result_type(
            field_kinds, fields, owner, bound_exprs, hole_indices
        )

    # --- Resolve constructor owner (public entry point) ---

    def normalize_constructor_ref(self, ref: ConstructorRef) -> ConstructorRef:
        """Use generic metadata from the resolved owner identity.

        Scope records inline-member parameters from syntax so it can publish
        constructor candidates before types are built. Aliases can
        erase such a parameter, however, so the completed record template is
        authoritative once checking begins.
        """
        typedef = self._ctx._env.type_table.get_by_id(ref.owner_decl_node_id)
        if typedef is not None and typedef.kind in {"record", "enum"}:
            return replace(ref, type_params=typedef.type_params)
        return ref

    # --- Constructor as value (public entry point) ---

    def check_constructor_as_value(
        self,
        *,
        owner: RecordType | ExceptionType,
        span: SourceSpan,
        expected: Type | None,
    ) -> Type:
        """Type a non-generic constructor used in value position (not directly called).

        A constructor with a required field becomes a ``FunctionType`` (field
        types → owner type) so it can be passed around and called
        positionally.  A zero-field record, a nullary variant, or a record
        whose every field has a default keeps its bare nominal value (a
        zero-arg construction using each field's default).  An exception
        constructor is rejected — its construction has special trace-id
        semantics and is out of scope as a first-class value.
        """
        owner = self._ctx._zonk_constructor_owner(owner)
        if isinstance(owner, ExceptionType):
            raise AglTypeError(
                "Exception constructors cannot be used as a first-class value; "
                "construct the exception directly (e.g. 'Abort(message = ...)').",
                span=span,
            )
        sig = constructor_signature_of_nominal(self._ctx._env, owner, ())
        if sig.field_names and not all(sig.field_has_default):
            return self._contextualize_member_result(
                FunctionType(params=sig.field_templates, result=owner), expected, span, owner.name
            )
        return self._check_constructor_call(owner=owner, positional=(), named=(), span=span)

    # --- Constructor callee calls (public entry points) ---

    def check_constructor_callee_call(
        self,
        node: Call,
        *,
        ctor_ref: ConstructorRef,
        sig: ConstructorSignature,
        expected: Type | None,
        hole_indices: Mapping[int, int],
    ) -> Type:
        """Handle a Call whose callee is a constructor VarRef.

        *ctor_ref* is scope's reference, whose declared parameters explicit
        type arguments apply to; *sig* is its signature, quantified over the
        parameters the constructed type mentions.
        """
        if node.type_args:
            type_params = self._explicit_constructor_type_params(
                ctor_ref, node.type_args, node.span
            )
            return self._check_generic_constructor_call(
                node_type_args=node.type_args,
                ctor_ref=replace(ctor_ref, type_params=type_params),
                node=node,
                expected=expected,
                hole_indices=hole_indices,
                sig=sig,
            )
        if sig.type_params or isinstance(sig.result_template, TraitType):
            return self._check_generic_constructor_call(
                node_type_args=(),
                ctor_ref=replace(ctor_ref, type_params=sig.type_params),
                node=node,
                expected=expected,
                hole_indices=hole_indices,
                sig=sig,
            )
        owner = sig.result_template
        self._reject_abstract_exception_constructor(owner, node.span)
        return self._check_constructor_call(
            owner=owner,
            positional=node.args,
            named=node.named_args,
            span=node.span,
            node=node,
            hole_indices=hole_indices,
        )

    # --- Constructor call validation (private helper) ---

    def reject_opaque_constructor(
        self, owner: RecordType | ExceptionType | TraitType, span: SourceSpan
    ) -> None:
        """Reject a source reference to an ``@opaque`` record's constructor."""
        if (
            isinstance(owner, RecordType)
            and owner.decl_id in self._ctx._env.type_table.opaque_declaration_ids()
        ):
            raise AglTypeError(
                f"'{owner!r}' is an opaque record and cannot be constructed in source.",
                span=span,
            )

    def _reject_abstract_exception_constructor(
        self, owner: RecordType | EnumType | ExceptionType, span: SourceSpan
    ) -> None:
        owner = self._ctx._zonk_constructor_owner(owner)
        if (
            isinstance(owner, ExceptionType)
            and self._ctx._env.type_table.exception_def(owner).abstract
        ):
            raise AglTypeError(
                "The abstract 'Exception' base type is not constructible. "
                "Use a concrete exception type (e.g. 'Abort').",
                span=span,
            )

    def _check_constructor_call(
        self,
        *,
        owner: RecordType | ExceptionType,
        positional: tuple[CallArg, ...],
        named: tuple[NamedArg[CallArg], ...],
        span: SourceSpan,
        node: Call | None = None,
        hole_indices: Mapping[int, int] | None = None,
    ) -> Type:
        owner = self._ctx._zonk_constructor_owner(owner)
        noun = "constructor" if isinstance(owner, RecordType) else "exception"

        sig = constructor_signature_of_nominal(self._ctx._env, owner, ())
        if node is not None:
            self._ctx._record_constructor_signature(node.node_id, sig)
        field_kinds = sig.field_kinds

        # Bind positional and named args to field names via the shared helper.
        # A field with a declared default may be omitted, exactly like a
        # function parameter default.
        bound_exprs = bind_constructor_args(
            field_kinds,
            positional,
            named,
            has_default=sig.field_has_default,
            call_span=span,
            context_desc=lambda: f"{noun} '{owner!r}'",
        )
        return self._finish_constructor_call(
            owner=owner,
            field_kinds=field_kinds,
            bound_exprs=bound_exprs,
            node=node,
            hole_indices={} if hole_indices is None else hole_indices,
        )
