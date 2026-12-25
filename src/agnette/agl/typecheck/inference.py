"""Checker-independent first-order inference for AgL semantic types.

This module owns solver-local flexible variables, fresh scheme instantiation,
exact equality constraints, contextual completion, final zonking, solve
requirements, and constraint provenance. It depends only on semantic types and
an optional nominal table for the directed member-to-enum check at the
outer unification boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from operator import is_
from typing import NoReturn, TypeGuard, overload

from agnette.agl.diagnostics import AglError
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import (
    AliasRef,
    ArrayType,
    BottomType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    JsonType,
    RecordType,
    TraitType,
    Type,
    TypeVarType,
    chains_convertible,
    chains_identical,
    child_pairs,
    contains_inference_var,
    convertible,
    drop_aliases_mentioning,
    exact_arguments,
    has_aliases,
    iter_distinct_types,
    join_alias_chains,
    map_type_parts,
    matching_alias_refs,
    prepend_aliases,
    replace_type_children,
    same_identity,
    strip_alias_wrappers,
    substitute,
    type_children,
    with_aliases,
)
from agnette.agl.syntax.spans import SourceSpan


def _same_nominal_declaration(
    left: RecordType | EnumType | TraitType, right: RecordType | EnumType | TraitType
) -> bool:
    """Return whether *left* and *right* name the same record/enum/trait declaration.

    A nominal handle's identity is the declaration it names, never its
    spelling: two declarations sharing one name path (a REPL redeclaration
    mints a fresh identity for the same name) are unrelated types, and one
    declaration reached through two names is a single type.
    """
    return left.decl_id == right.decl_id


class ConstraintRole(StrEnum):
    """The semantic source of an equality or contextual constraint."""

    FUNCTION_ARGUMENT = "function argument"
    CONSTRUCTOR_FIELD = "constructor field"
    EXPECTED_RESULT = "expected result"
    VALUE_BOUNDARY = "value boundary"
    LITERAL_ELEMENT = "literal element"
    EXPLICIT_INSTANTIATION = "explicit instantiation"
    RECEIVER_WIDENING = "receiver widening"
    METHOD_RECEIVER = "method receiver"
    BUILTIN_DEFAULT = "default of"
    INFERRED_RESULT = "inferred result"


@dataclass(frozen=True, slots=True)
class ConstraintOrigin:
    """Stable, user-facing provenance for one solver constraint."""

    span: SourceSpan
    sequence: int
    role: ConstraintRole
    subject: str
    type_param: str | None = None
    evidence_entries: bool = False
    """The subject's constraint block has an entry mentioning ``type_param`` whose evidence
    source may name, so the diagnostic offers explicit evidence."""
    named: bool = True
    """The subject is a name, quoted when cited, rather than a description cited verbatim."""


# Roles whose solutions keep their aliases: the type is stated, not collected from values.
_PINNING_ROLES = frozenset(
    (
        ConstraintRole.EXPECTED_RESULT,
        ConstraintRole.EXPLICIT_INSTANTIATION,
        ConstraintRole.RECEIVER_WIDENING,
        ConstraintRole.METHOD_RECEIVER,
    )
)


# Constraint origins that touched a variable, mapped to whether each one was
# the origin that solved the variable (see `InferenceEngine._bind`) rather than
# a merely structural variable-variable merge — so the same origin can be a
# binding for one variable's evidence and a plain touch for another's.
_Evidence = dict[ConstraintOrigin, bool]


@dataclass(frozen=True, slots=True)
class SchemeInstantiation:
    """Fresh monotype templates and their ordered quantified-variable map."""

    templates: tuple[Type, ...]
    variables: dict[str, InferenceVarType]


class InferenceError(AglError):
    """A source-aware failure of exact equality inference.

    ``origins`` identifies precisely the constraints participating in the
    failure.  Consumers can use it for semantic follow-up without recovering
    meaning from rendered diagnostic text.

    Most call sites rewrap this into an :class:`AglTypeError` carrying a
    checker-authored message.
    """

    def __init__(
        self,
        message: str,
        *,
        span: SourceSpan | None = None,
        related: Sequence[tuple[str, SourceSpan]] = (),
        origins: tuple[ConstraintOrigin, ...] = (),
    ) -> None:
        super().__init__(message, span=span, related=related)
        self.origins = origins


class _Zonk:
    """The memoised walk of :meth:`InferenceEngine.zonk`.

    *solutions* stay as stored: their variables are what a later constraint raises.

    An object rather than a recursive closure, which would be left to the garbage collector.
    """

    __slots__ = ("_done", "_find", "_solutions")

    def __init__(
        self,
        find: Callable[[InferenceVarType], InferenceVarType],
        solutions: dict[InferenceVarType, Type],
    ) -> None:
        self._find = find
        self._solutions = solutions
        # Retains each node, so that the id of a replaced solution is not reused.
        self._done: dict[int, tuple[Type, Type]] = {}

    def __call__(self, node: Type) -> Type:
        known = self._done.get(id(node))
        if known is not None:
            return known[1]
        result = map_type_parts(node, self)
        if isinstance(result, InferenceVarType):
            root = self._find(result)
            solution = self._solutions.get(root)
            if solution is not None:
                result = prepend_aliases(self(solution), result.aliases)
            elif result != root:
                result = prepend_aliases(root, result.aliases)
        self._done[id(node)] = node, result
        return result


def _with_children(node: Type, children: list[Type]) -> Type:
    """Return *node* with *children*, or *node* itself if they are its own."""
    if all(map(is_, children, type_children(node))):
        return node
    return replace_type_children(node, tuple(children))


def _with_chain(node: Type, compared: tuple[AliasRef, ...], chain: tuple[AliasRef, ...]) -> Type:
    """Return *node* with *chain* for the *compared* tail of its aliases."""
    if not compared and not chain:
        return node
    return with_aliases(node, node.aliases[: len(node.aliases) - len(compared)] + chain)


def _has_exact_arguments(typ: Type) -> bool:
    return exact_arguments(typ) or any(map(_has_exact_arguments, type_children(typ)))


class InferenceEngine:
    """A provenance-aware, first-order unifier for one inference region.

    Flexible variables form a deterministic union-find forest. A root may
    additionally have one structural solution. Rigid source variables are
    ordinary leaves: they can only equal themselves, while a flexible variable
    may solve to one. When given a type table, the engine optionally permits
    nominal widening at the outer constraint; callers apply all other
    assignability rules after :meth:`zonk`.

    Equality ignores aliases; they are settled after it, position by position.
    A solution collected from values is raised to the closest ancestor of all
    of them, unless a stated type pinned it. A position under
    :func:`exact_arguments` states its type: it replaces a collected solution
    whose values convert to it, and pins it.
    """

    def __init__(self, type_table: TypeTable | None = None, *, candidate: bool = False) -> None:
        self._type_table = type_table
        self.candidate = candidate
        self._parent: dict[InferenceVarType, InferenceVarType] = {}
        self._solution: dict[InferenceVarType, Type] = {}
        self._evidence: dict[InferenceVarType, _Evidence] = {}
        self._order: dict[InferenceVarType, int] = {}
        self._next_variable = 0
        self._next_origin = 0
        self._requirements: dict[InferenceVarType, ConstraintOrigin] = {}
        self._pinned: set[InferenceVarType] = set()
        # The aliased values each collected solution has taken.
        self._uses: dict[InferenceVarType, list[Type]] = {}
        # Until a solution carries an alias, only a constraint's own types can.
        self._aliased = False

    def origin(
        self,
        span: SourceSpan,
        *,
        role: ConstraintRole,
        subject: str,
        type_param: str | None = None,
        evidence_entries: bool = False,
        named: bool = True,
    ) -> ConstraintOrigin:
        """Create the next stable origin in this inference region.

        *named* says *subject* is a name; a literal element's subject never is.
        """
        origin = ConstraintOrigin(
            span,
            self._next_origin,
            role,
            subject,
            type_param,
            evidence_entries,
            named and role is not ConstraintRole.LITERAL_ELEMENT,
        )
        self._next_origin += 1
        return origin

    def has_variables(self) -> bool:
        """Return whether any flexible variable was ever allocated in this region."""
        return self._next_variable > 0

    def fresh(self) -> InferenceVarType:
        """Allocate one flexible variable owned by this engine."""
        variable = InferenceVarType()
        self._register_variable(variable)
        return variable

    def fresh_variables(self, type_params: Sequence[str]) -> dict[str, InferenceVarType]:
        """One fresh flexible variable per type parameter name."""
        return {name: self.fresh() for name in type_params}

    def instantiate(
        self, type_params: Sequence[str], templates: Sequence[Type]
    ) -> SchemeInstantiation:
        """Freshen ordered quantified templates without changing other rigids."""
        variables = self.fresh_variables(type_params)
        return SchemeInstantiation(
            templates=tuple(substitute(template, variables) for template in templates),
            variables=variables,
        )

    def unify(
        self,
        left: Type,
        right: Type,
        origin: ConstraintOrigin,
        *,
        allow_widening: bool = True,
        joining: bool = False,
    ) -> None:
        """Unify exactly, optionally allowing direct nominal widening to the right.

        *right* is the slot *left* goes into: its solutions are raised to take *left*, and
        any other position must convert. When *joining*, both are values whose common
        type the caller takes, so none need convert.
        """
        demands: list[InferenceVarType] = []
        # Only a written trait application opens an exact position: skip the walk without one.
        if _has_exact_arguments(left) or _has_exact_arguments(right):
            self._collect_exact_demands(left, right, False, demands)
        self._unify(left, right, origin, {}, allow_widening=allow_widening)
        if self._aliased or has_aliases(left) or has_aliases(right):
            self._relate(left, right, None, None, origin, joining)
        self._pinned.update(map(self._find, demands))

    def expectation(self, slot: Type, *, keep_params: bool) -> Type:
        """The type to check a value against before unifying it with *slot*.

        A solution still open to raising must not dictate the value's aliases, which would
        make the result depend on operand order: those positions become fresh variables, or
        lose their aliases where another type widens to them. With *keep_params*, a function's
        parameters stay, for a lambda to read them.
        """
        if not (self._aliased or has_aliases(slot)):
            return slot
        return self._open(slot, None, keep_params)

    def _open(self, node: Type, owner: InferenceVarType | None, keep_params: bool) -> Type:
        reached, holder, wrappers = self._deref(node, owner)
        if isinstance(reached, InferenceVarType):
            return reached
        if self._raisable(holder) and (wrappers or reached.aliases):
            if not isinstance(reached, (DecimalType, JsonType, EnumType, ExceptionType)):
                return self.fresh()
            reached = with_aliases(reached, ())
        if keep_params and isinstance(reached, FunctionType):
            return replace(reached, result=self._open(reached.result, holder, keep_params))
        return _with_children(
            reached, [self._open(child, holder, keep_params) for child in type_children(reached)]
        )

    def complete_from_context(
        self, inferred: Type, context: Type, origin: ConstraintOrigin
    ) -> None:
        """Use matching context to fill only unresolved inferred representatives.

        Unlike :meth:`unify`, this never reports shape mismatches and never
        changes a flexible representative already solved by equality evidence,
        except the aliases of a collected solution at an exact position.
        """
        self._complete(inferred, context, origin)
        if _has_exact_arguments(inferred):
            self._demand_context(inferred, context, False)

    def _demand_context(self, inferred: Type, context: Type, exact: bool) -> None:
        """Give collected solutions the aliases *context* states at exact positions.

        Only if every value they took converts to them. A collected solution states none.
        """
        if not contains_inference_var(inferred):
            return
        node, holder, wrappers = self._deref(inferred, None)
        context_node, context_holder, _ = self._deref(context, None)
        stated = self.zonk(context)
        stated = with_aliases(stated, strip_alias_wrappers(stated.aliases, wrappers))
        if exact and holder is not None and self._raisable(holder):
            solved = self.zonk(node)
            if (
                solved == stated
                and not (self._raisable(context_holder) or self._collected(context_node))
                and not contains_inference_var(stated)
                and not same_identity(solved, stated)
                and all(convertible(self.zonk(use), stated) for use in self._uses.get(holder, ()))
            ):
                self._solution[holder] = stated
                self._pinned.add(holder)
                self._aliased = True
                return
        exact = exact or exact_arguments(node)
        for child, stated_child in child_pairs(node, context_node) or ():
            self._demand_context(child, stated_child, exact)

    @overload
    def zonk(self, typ: FunctionType) -> FunctionType: ...

    @overload
    def zonk[N: RecordType | EnumType | ExceptionType | TraitType](self, typ: N) -> N: ...

    @overload
    def zonk(self, typ: Type) -> Type: ...

    def zonk(self, typ: Type) -> Type:
        """Recursively replace flexible links with their final known solutions.

        Only a flexible variable is replaced wholesale, so a function or nominal
        keeps its kind. The solution is reached through the variable's aliases.
        A subterm shared in *typ* stays shared in the result.
        """
        # A checked type without variables is already final; the answer is cached.
        if not contains_inference_var(typ):
            return typ
        return _Zonk(self._find, self._solution)(typ)

    def is_solved(self, variable: InferenceVarType) -> bool:
        """Return whether ``variable`` has a fully resolved final solution."""
        return not self._contains_unresolved_variable(variable)

    def when_solved[R](
        self,
        types: Sequence[Type],
        judge: Callable[..., R],
        otherwise: Callable[[], R],
    ) -> R:
        """Run ``judge`` on *types*, unless a candidate pass cannot yet.

        A candidate engine (recursive-result inference) resolves *types*, drops
        ``judge`` and returns ``otherwise()`` while a variable is left in any of them;
        otherwise it judges the resolved types. Any other engine runs ``judge`` on
        *types* as given: it settles or reports an unsolved variable itself.
        """
        if not self.candidate:
            return judge(*types)
        resolved = tuple(self.zonk(typ) for typ in types)
        if any(contains_inference_var(typ) for typ in resolved):
            return otherwise()
        return judge(*resolved)

    def require_solved(self, variable: InferenceVarType, origin: ConstraintOrigin) -> None:
        """Register a requirement that this quantified variable resolves.

        Requirements are ordered by first registration. The reported origin is the latest
        one offering evidence, else the first: its diagnostic then suggests explicit evidence.
        """
        self._find(variable)
        variable = with_aliases(variable, ())
        if origin.evidence_entries or variable not in self._requirements:
            self._requirements[variable] = origin

    def check_requirements(self, within: Type | None = None) -> None:
        """Reject the first registered quantified variable that remains unresolved.

        With *within*, only requirements sharing an unresolved variable with that type apply.
        """
        scope = None if within is None else self._unresolved_variables(within)
        for variable, origin in self._requirements.items():
            if not self.is_solved(variable) and (
                scope is None or scope & self._unresolved_variables(variable)
            ):
                # Rendered as the user wrote it: a ``_`` slot has a private rigid name.
                parameter = origin.type_param and repr(TypeVarType(origin.type_param))
                if origin.role is ConstraintRole.RECEIVER_WIDENING:
                    raise InferenceError(
                        f"Cannot infer type argument '{parameter}' of '{origin.subject}' "
                        "for this widened method receiver; annotate the receiver's type or "
                        "cast it with 'as'.",
                        span=origin.span,
                    )
                if origin.role is ConstraintRole.METHOD_RECEIVER:
                    raise InferenceError(
                        f"Cannot infer type argument '{parameter}' of the receiver of "
                        f"'{origin.subject}'; annotate the receiver's type or cast it with 'as'.",
                        span=origin.span,
                    )
                if origin.type_param is None:
                    raise InferenceError(
                        f"Cannot infer type of {origin.subject}; add an explicit container "
                        "type annotation.",
                        span=origin.span,
                    )
                evidence = (
                    f" or provide the evidence via '{origin.subject}::{{…}}'"
                    if origin.evidence_entries
                    else ""
                )
                raise InferenceError(
                    f"Cannot infer type arguments for '{origin.subject}': "
                    f"type argument '{parameter}' remains unresolved; "
                    f"supply it explicitly via '{origin.subject}::[…]'{evidence}.",
                    span=origin.span,
                )

    def assert_no_inference_vars(self, types: Iterable[Type]) -> None:
        """Assert that finalized types contain no flexible inference variables."""
        for typ in types:
            if self._contains_unresolved_variable(typ):
                raise AssertionError("inference variable leaked from a finalized inference region")

    def _unify(
        self,
        left: Type,
        right: Type,
        origin: ConstraintOrigin,
        inherited: _Evidence,
        *,
        allow_widening: bool = False,
    ) -> None:
        original_left, original_right = left, right
        zonked = self.zonk(left)
        if zonked == self.zonk(right):
            self._add_evidence_from_type(zonked, origin)
            return
        left, left_link = self._head(left)
        right, right_link = self._head(right)
        if isinstance(left, BottomType) or isinstance(right, BottomType):
            return
        if isinstance(left, InferenceVarType):
            self._bind_variable(left, right_link, origin)
            return
        if isinstance(right, InferenceVarType):
            self._bind_variable(right, left_link, origin)
            return
        # Full-subtree evidence is only consumed by the structural-recursion and
        # mismatch branches below, so it is computed here — after the fast paths
        # that return without it — rather than on every recursive step.
        evidence = self._merge_evidence(
            inherited, self._evidence_in(original_left), self._evidence_in(original_right)
        )
        if (
            allow_widening
            and self._type_table is not None
            and isinstance(left, RecordType)
            and isinstance(right, EnumType)
        ):
            member = self._type_table.enum_member_by_decl(right, left.decl_id)
            if member is not None:
                for value_arg, member_arg in zip(left.type_args, member.type_args, strict=True):
                    self._unify(value_arg, member_arg, origin, evidence)
                return
        if (
            allow_widening
            and self._type_table is not None
            and isinstance(left, EnumType)
            and isinstance(right, EnumType)
            and not _same_nominal_declaration(left, right)
        ):
            left_members = self._type_table.enum_member_ids(left)
            right_members = self._type_table.enum_member_ids(right)
            if left_members.keys() <= right_members.keys():
                for decl_id, left_member in left_members.items():
                    right_member = right_members[decl_id]
                    self._unify_nominal_args(
                        left_member.type_args,
                        right_member.type_args,
                        left_member,
                        right_member,
                        origin,
                        evidence,
                    )
                return
        if isinstance(left, ArrayType) and isinstance(right, ArrayType):
            self._unify(left.elem, right.elem, origin, evidence)
            return
        if isinstance(left, DictType) and isinstance(right, DictType):
            self._unify(left.key, right.key, origin, evidence)
            self._unify(left.value, right.value, origin, evidence)
            return
        if isinstance(left, FunctionType) and isinstance(right, FunctionType):
            if len(left.params) != len(right.params):
                self._raise_mismatch(left, right, origin, evidence)
            for left_param, right_param in zip(left.params, right.params, strict=True):
                self._unify(left_param, right_param, origin, evidence)
            self._unify(left.result, right.result, origin, evidence)
            return
        if (
            (isinstance(left, RecordType) and isinstance(right, RecordType))
            or (isinstance(left, TraitType) and isinstance(right, TraitType))
            or (isinstance(left, EnumType) and isinstance(right, EnumType))
        ):
            if not _same_nominal_declaration(left, right):
                self._raise_mismatch(left, right, origin, evidence)
            self._unify_nominal_args(left.type_args, right.type_args, left, right, origin, evidence)
            return
        self._raise_mismatch(left, right, origin, evidence)

    def _unify_nominal_args(
        self,
        left_args: tuple[Type, ...],
        right_args: tuple[Type, ...],
        left: Type,
        right: Type,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> None:
        if len(left_args) != len(right_args):
            self._raise_mismatch(left, right, origin, evidence)
        for left_arg, right_arg in zip(left_args, right_args, strict=True):
            self._unify(left_arg, right_arg, origin, evidence)

    def _bind_variable(
        self, variable: InferenceVarType, typ: Type, origin: ConstraintOrigin
    ) -> None:
        """Bind a variable occurrence: aliases wrapping both sides are not part of the solution.

        A link whose solution carries them is replaced by the stripped node. An unsolved
        variable that is an alias of another, unsolved one is linked to it, not merged.
        """
        if (
            variable.aliases
            and isinstance(typ, InferenceVarType)
            and not typ.aliases
            and self._find(typ) not in self._solution
        ):
            variable, typ = typ, variable
        if variable.aliases:
            node, _, wrappers = self._deref(typ, None)
            chain = wrappers + node.aliases
            stripped = strip_alias_wrappers(chain, variable.aliases)
            if stripped != chain:
                typ = with_aliases(node, stripped)
        self._bind(variable, typ, origin)

    def _deref(
        self, node: Type, owner: InferenceVarType | None
    ) -> tuple[Type, InferenceVarType | None, tuple[AliasRef, ...]]:
        """Follow solved variables from *node*.

        Returns the node reached, the variable whose solution holds it (else *owner*), and
        the aliases of the variable occurrences passed.
        """
        wrappers: tuple[AliasRef, ...] = ()
        while isinstance(node, InferenceVarType):
            root = self._find(node)
            solution = self._solution.get(root)
            if solution is None:
                break
            wrappers += node.aliases
            node, owner = solution, root
        return node, owner, wrappers

    def _head(self, typ: Type) -> tuple[Type, Type]:
        """Return the node *typ* stands for and the form of it a solution stores.

        A solved variable is stored as a link, so that raising its solution raises every user.
        """
        node, holder, wrappers = self._deref(typ, None)
        if holder is None:
            return node, node
        if isinstance(node, InferenceVarType):
            node = prepend_aliases(node, wrappers)
            return node, node
        return prepend_aliases(node, wrappers), with_aliases(holder, wrappers)

    def _collapse_aliased_link(self, typ: Type) -> None:
        """Make an open solution linking to an aliased occurrence hold the node it reaches.

        Aliases on a link were collected with the solution, so raising must reach them.
        """
        if not isinstance(typ, InferenceVarType):
            return
        root = self._find(typ)
        solution = self._solution.get(root)
        if not isinstance(solution, InferenceVarType) or root in self._pinned:
            return
        self._collapse_aliased_link(solution)
        node, _, wrappers = self._deref(solution, root)
        if wrappers and not isinstance(node, InferenceVarType):
            self._solution[root] = prepend_aliases(node, wrappers)

    def _relate(
        self,
        left: Type,
        right: Type,
        left_owner: InferenceVarType | None,
        right_owner: InferenceVarType | None,
        origin: ConstraintOrigin,
        joining: bool,
        exact: bool = False,
    ) -> tuple[Type, Type]:
        """Settle the aliases of two unified types, raising variable solutions in place.

        An owner is the variable whose solution holds the side. Returns both sides, rebuilt
        where raised outside a variable.
        """
        self._collapse_aliased_link(right)
        left_node, left_holder, left_wrappers = self._deref(left, left_owner)
        right_node, right_holder, right_wrappers = self._deref(right, right_owner)
        if left_node is right_node and not exact:
            return left, right
        if not exact and right_holder is not None and right_holder != right_owner:
            self._record_use(right_holder, left)
        widened = self._widened_args(left_node, right_node)
        if widened is not None and right_holder is not None and self._raisable(right_holder):
            right_node = self._open_arguments(right_holder, right_node)
            widened = self._widened_args(left_node, right_node)
        pairs = child_pairs(left_node, right_node) if widened is None else widened
        if pairs is None:
            return left, right
        # A widened member's arguments are copies: only their variables can be raised.
        children_owner = right_holder if widened is None else None
        inner = exact or exact_arguments(right_node)
        children = [
            self._relate(a, b, left_holder, children_owner, origin, joining, inner)
            for a, b in pairs
        ]
        left_result, right_result = left_node, right_node
        if widened is None:
            left_result = _with_children(left_node, [a for a, _ in children])
            right_result = _with_children(right_node, [b for _, b in children])
        raised: tuple[InferenceVarType, ...] = ()
        demanded: InferenceVarType | None = None
        linked: InferenceVarType | None = None
        if widened is None:
            left_chain = strip_alias_wrappers(left_node.aliases, right_wrappers)
            right_chain = strip_alias_wrappers(right_node.aliases, left_wrappers)
            if exact:
                left_full = left_wrappers + left_node.aliases
                right_full = right_wrappers + right_node.aliases
                self._relate_alias_arguments(
                    left_full, right_full, left_holder, right_holder, origin, joining, exact
                )
                raisable_left = self._raisable(left_holder)
                raisable_right = self._raisable(right_holder)
                identical = chains_identical(
                    self._zonk_chain(left_full), self._zonk_chain(right_full)
                )
                if raisable_left and raisable_right and left_holder != right_holder:
                    # Two collected solutions become one, at their common ancestor.
                    chain = join_alias_chains(
                        self._zonk_chain(left_full), self._zonk_chain(right_full)
                    )
                    left_result = with_aliases(left_result, chain[len(left_wrappers) :])
                    right_result = with_aliases(right_result, chain[len(right_wrappers) :])
                    raised = tuple(h for h in (left_holder, right_holder) if h is not None)
                    if right_holder != right_owner and left_holder != left_owner:
                        linked = right_holder
                elif not identical:
                    # A collected side takes the chain a stated one has.
                    if self._raisable(left_holder):
                        demanded = left_holder
                        left_result = with_aliases(left_result, right_full[len(left_wrappers) :])
                    elif self._raisable(right_holder):
                        demanded = right_holder
                        right_result = with_aliases(right_result, left_full[len(right_wrappers) :])
                    else:
                        self._raise_alias_mismatch(left, right, origin)
                    raised = (demanded,)
            # An entry mentioning the other side's variable was dropped from its solution.
            elif (left_chain or right_chain) and not (
                self._mentions(left_chain, right_holder) or self._mentions(right_chain, left_holder)
            ):
                self._relate_alias_arguments(
                    left_chain, right_chain, left_holder, right_holder, origin, joining, exact
                )
                raise_right = self._raisable(right_holder)
                known_left = self._zonk_chain(left_chain)
                known_right = self._zonk_chain(right_chain)
                if not (joining or raise_right or chains_convertible(known_left, known_right)):
                    self._raise_alias_mismatch(left, right, origin)
                if raise_right:
                    common = join_alias_chains(known_left, known_right)
                    right_result = _with_chain(right_result, right_chain, common)
        related = (
            self._store(left, left_node, left_result, left_holder, left_owner),
            self._store(right, right_node, right_result, right_holder, right_owner),
        )
        if demanded is not None:
            self._pinned.add(demanded)
        if linked is not None and left_holder is not None:
            self._solution[linked] = left_holder
            self._uses.setdefault(left_holder, []).extend(self._uses.pop(linked, ()))
            raised = (left_holder,)
        for variable in raised:
            solution = self.zonk(self._solution[variable])
            uses = self._uses.get(variable, ())
            if not all(convertible(self.zonk(use), solution) for use in uses):
                self._raise_alias_mismatch(left, right, origin)
        return related

    def _open_arguments(self, holder: InferenceVarType, node: Type) -> Type:
        """Make each type argument of *holder*'s solution *node* a raisable variable."""
        arguments: list[Type] = []
        for argument in type_children(node):
            if not isinstance(argument, InferenceVarType):
                variable = self.fresh()
                self._solution[variable] = argument
                self._evidence[variable] = dict(self._evidence[holder])
                argument = variable
            arguments.append(argument)
        opened = _with_children(node, arguments)
        self._solution[holder] = opened
        return opened

    def _relate_alias_arguments(
        self,
        left: tuple[AliasRef, ...],
        right: tuple[AliasRef, ...],
        left_owner: InferenceVarType | None,
        right_owner: InferenceVarType | None,
        origin: ConstraintOrigin,
        joining: bool,
        exact: bool,
    ) -> None:
        """Unify and settle the arguments of the entries two chains share."""
        for x, y in matching_alias_refs(left, right):
            for a, b in zip(x.type_args, y.type_args, strict=True):
                if contains_inference_var(a) or contains_inference_var(b):
                    self._unify(a, b, origin, {})
                self._relate(a, b, left_owner, right_owner, origin, joining, exact)

    def _raise_alias_mismatch(self, left: Type, right: Type, origin: ConstraintOrigin) -> NoReturn:
        self._raise_mismatch(self.zonk(left), self.zonk(right), origin, self._evidence_in(left))

    def _record_use(self, variable: InferenceVarType, value: Type) -> None:
        if variable not in self._pinned and has_aliases(value):
            self._uses.setdefault(variable, []).append(value)

    def _collect_exact_demands(
        self,
        left: Type,
        right: Type,
        exact: bool,
        demands: list[InferenceVarType],
        left_owner: InferenceVarType | None = None,
        right_owner: InferenceVarType | None = None,
    ) -> None:
        """Collect the variables that meet a type stated at an exact position.

        Another variable without a solution, or with a collected one, states none.
        """
        if not (contains_inference_var(left) or contains_inference_var(right)):
            return
        left_node, left_holder, _ = self._deref(left, left_owner)
        right_node, right_holder, _ = self._deref(right, right_owner)
        if exact:
            for node, holder, other, other_holder in (
                (left_node, left_holder, right_node, right_holder),
                (right_node, right_holder, left_node, left_holder),
            ):
                if not isinstance(other, InferenceVarType) and not (
                    self._raisable(other_holder)
                    or self._collected(other)
                    or contains_inference_var(self.zonk(other))
                ):
                    if isinstance(node, InferenceVarType):
                        demands.append(node)
                    elif holder is not None:
                        demands.append(holder)
        if isinstance(left_node, InferenceVarType):
            left_node = right_node
        elif isinstance(right_node, InferenceVarType):
            right_node = left_node
        exact = exact or exact_arguments(left_node)
        for a, b in child_pairs(left_node, right_node) or ():
            self._collect_exact_demands(a, b, exact, demands, left_holder, right_holder)

    def _store(
        self,
        original: Type,
        node: Type,
        result: Type,
        holder: InferenceVarType | None,
        owner: InferenceVarType | None,
    ) -> Type:
        """Keep a rebuilt *node*: in its variable's solution if *original* led there."""
        if holder is None or holder == owner:
            return result
        if result is not node:
            self._solution[holder] = result
            self._aliased = self._aliased or has_aliases(result)
        return original

    def _raisable(self, owner: InferenceVarType | None) -> TypeGuard[InferenceVarType]:
        return owner is not None and owner not in self._pinned

    def _collected(self, typ: Type) -> bool:
        """Whether *typ* holds a solution collected from values, which states no type."""
        if isinstance(typ, InferenceVarType):
            root = self._find(typ)
            solution = self._solution.get(root)
            return solution is not None and (root not in self._pinned or self._collected(solution))
        return any(map(self._collected, type_children(typ)))

    def _mentions(self, chain: tuple[AliasRef, ...], variable: InferenceVarType | None) -> bool:
        return variable is not None and any(
            self._occurs(variable, arg) for ref in chain for arg in ref.type_args
        )

    def _zonk_chain(self, chain: tuple[AliasRef, ...]) -> tuple[AliasRef, ...]:
        return tuple(replace(ref, type_args=tuple(map(self.zonk, ref.type_args))) for ref in chain)

    def _widened_args(self, left: Type, right: Type) -> list[tuple[Type, Type]] | None:
        """The argument pairs of a member or enum subset widened into an enum, if it is one."""
        if self._type_table is None or not isinstance(right, EnumType):
            return None
        if isinstance(left, RecordType):
            member = self._type_table.enum_member_by_decl(right, left.decl_id)
            return None if member is None else list(zip(left.type_args, member.type_args))
        if isinstance(left, EnumType) and not _same_nominal_declaration(left, right):
            members = self._type_table.enum_member_ids(right)
            return [
                pair
                for decl_id, member in self._type_table.enum_member_ids(left).items()
                if decl_id in members
                for pair in zip(member.type_args, members[decl_id].type_args)
            ]
        return None

    def _bind(self, variable: InferenceVarType, typ: Type, origin: ConstraintOrigin) -> None:
        """Solve *variable*, which has no solution yet, as *typ*, keeping its variables."""
        variable = self._find(variable)
        if isinstance(typ, InferenceVarType):
            other = self._find(typ)
            if other not in self._solution and (not typ.aliases or other == variable):
                self._merge(variable, other, origin)
                return
        if self._occurs(variable, typ):
            solved = self.zonk(typ)
            evidence = self._merge_evidence(self._evidence[variable], self._evidence_in(solved))
            self._raise_infinite(variable, solved, origin, evidence)
        self._solution[variable] = self._drop_cyclic_aliases(typ, variable)
        self._aliased = self._aliased or has_aliases(typ)
        if not isinstance(typ, InferenceVarType):
            self._record_use(variable, typ)
        if origin.role in _PINNING_ROLES and not isinstance(typ, InferenceVarType):
            self._pinned.add(variable)
        self._add_evidence(variable, origin, binding=True)

    def _merge(
        self,
        first: InferenceVarType,
        second: InferenceVarType,
        origin: ConstraintOrigin,
    ) -> None:
        if self._order[first] > self._order[second]:
            first, second = second, first
        self._parent[second] = first
        self._evidence[first] = self._merge_evidence(
            self._evidence[first], self._evidence[second], {origin: False}
        )
        self._evidence.pop(second)

    def _drop_cyclic_aliases(self, typ: Type, variable: InferenceVarType) -> Type:
        """Return *typ* without the aliases, at any depth, whose arguments mention *variable*.

        If a solution *typ* links to carries one, the result is a copy rather than a link.
        """
        if not contains_inference_var(typ):
            return typ
        if self._aliases_mention(typ, variable):
            typ = self.zonk(typ)
        return drop_aliases_mentioning(typ, lambda node: node == variable)

    def _aliases_mention(self, typ: Type, variable: InferenceVarType) -> bool:
        """Whether an alias in *typ*, or in a solution it links to, mentions *variable*."""
        for node in iter_distinct_types(typ, alias_args=True):
            if self._mentions(node.aliases, variable):
                return True
            if isinstance(node, InferenceVarType):
                solution = self._solution.get(self._find(node))
                if solution is not None and self._aliases_mention(solution, variable):
                    return True
        return False

    def _complete(self, inferred: Type, context: Type, origin: ConstraintOrigin) -> None:
        inferred, _ = self._head(inferred)
        context, context_link = self._head(context)
        if isinstance(inferred, BottomType) or isinstance(context, BottomType):
            return
        if isinstance(inferred, InferenceVarType):
            if isinstance(context, InferenceVarType) and inferred == context:
                return
            if not self._occurs(inferred, context):
                self._bind_variable(inferred, context_link, origin)
            return
        if isinstance(inferred, ArrayType) and isinstance(context, ArrayType):
            self._complete(inferred.elem, context.elem, origin)
            return
        if isinstance(inferred, DictType) and isinstance(context, DictType):
            self._complete(inferred.key, context.key, origin)
            self._complete(inferred.value, context.value, origin)
            return
        if isinstance(inferred, FunctionType) and isinstance(context, FunctionType):
            if len(inferred.params) != len(context.params):
                return
            for inferred_param, context_param in zip(inferred.params, context.params, strict=True):
                self._complete(inferred_param, context_param, origin)
            self._complete(inferred.result, context.result, origin)
            return
        if isinstance(inferred, RecordType) and isinstance(context, RecordType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin)
            return
        if isinstance(inferred, TraitType) and isinstance(context, TraitType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin)
                for inferred_arg, context_arg in zip(
                    inferred.type_args, context.type_args, strict=True
                ):
                    self._complete_alias_arguments(inferred_arg, context_arg, origin)
            return
        if isinstance(inferred, EnumType) and isinstance(context, EnumType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin)
            elif self._type_table is not None:
                inferred_members = self._type_table.enum_member_ids(inferred)
                context_members = self._type_table.enum_member_ids(context)
                if inferred_members.keys() <= context_members.keys():
                    for decl_id, inferred_member in inferred_members.items():
                        self._complete_nominal_args(
                            inferred_member.type_args,
                            context_members[decl_id].type_args,
                            origin,
                        )
            return
        if self._type_table is not None:
            for value, target in ((inferred, context), (context, inferred)):
                if not (isinstance(value, RecordType) and isinstance(target, EnumType)):
                    continue
                member = self._type_table.enum_member_by_decl(target, value.decl_id)
                if member is not None:
                    self._complete_nominal_args(value.type_args, member.type_args, origin)
                return

    def _complete_nominal_args(
        self,
        inferred_args: tuple[Type, ...],
        context_args: tuple[Type, ...],
        origin: ConstraintOrigin,
    ) -> None:
        if len(inferred_args) != len(context_args):
            return
        for inferred_arg, context_arg in zip(inferred_args, context_args, strict=True):
            self._complete(inferred_arg, context_arg, origin)

    def _complete_alias_arguments(
        self, inferred: Type, context: Type, origin: ConstraintOrigin
    ) -> None:
        """Fill the variables only alias arguments mention, at an exact position."""
        inferred_node, _, inferred_wrappers = self._deref(inferred, None)
        context_node, _, context_wrappers = self._deref(context, None)
        for x, y in matching_alias_refs(
            inferred_wrappers + inferred_node.aliases, context_wrappers + context_node.aliases
        ):
            for a, b in zip(x.type_args, y.type_args, strict=True):
                self._complete(a, b, origin)
                self._complete_alias_arguments(a, b, origin)
        for a, b in child_pairs(inferred_node, context_node) or ():
            self._complete_alias_arguments(a, b, origin)

    def _register_variable(self, variable: InferenceVarType) -> None:
        self._parent[variable] = variable
        self._evidence[variable] = {}
        self._order[variable] = self._next_variable
        self._next_variable += 1

    def _find(self, variable: InferenceVarType) -> InferenceVarType:
        parent = self._parent[variable]
        if parent != variable:
            parent = self._find(parent)
            self._parent[variable] = parent
        return parent

    def _occurs(self, variable: InferenceVarType, typ: Type) -> bool:
        variable = self._find(variable)
        if isinstance(typ, InferenceVarType):
            root = self._find(typ)
            if root == variable:
                return True
            solution = self._solution.get(root)
            return solution is not None and self._occurs(variable, solution)
        return any(self._occurs(variable, child) for child in type_children(typ))

    def _evidence_in(self, typ: Type) -> _Evidence:
        if isinstance(typ, InferenceVarType):
            return self._evidence[self._find(typ)]
        return self._merge_evidence(*(self._evidence_in(child) for child in type_children(typ)))

    def _add_evidence_from_type(self, typ: Type, origin: ConstraintOrigin) -> None:
        if isinstance(typ, InferenceVarType):
            self._add_evidence(typ, origin)
        for child in type_children(typ):
            self._add_evidence_from_type(child, origin)

    def _add_evidence(
        self, variable: InferenceVarType, origin: ConstraintOrigin, *, binding: bool = False
    ) -> None:
        root = self._find(variable)
        self._evidence[root] = self._merge_evidence(self._evidence[root], {origin: binding})

    def _merge_evidence(self, *groups: _Evidence) -> _Evidence:
        """Union evidence maps, keeping an origin a binding if any group marks it so.

        Unordered: callers sort by :meth:`_origin_key` only where order matters
        (building an error), not on every merge.
        """
        merged: _Evidence = {}
        for group in groups:
            for origin, binding in group.items():
                merged[origin] = merged.get(origin, False) or binding
        return merged

    def _origin_key(
        self, origin: ConstraintOrigin
    ) -> tuple[int, str, int, int, int, int, str, str, str]:
        span = origin.span
        return (
            origin.sequence,
            span.source.label,
            span.start_offset,
            span.end_offset,
            span.start_line,
            span.start_col,
            origin.role.value,
            origin.subject,
            origin.type_param or "",
        )

    def _raise_mismatch(
        self,
        left: Type,
        right: Type,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> NoReturn:
        self._raise_error(
            f"Cannot unify '{left!r}' with '{right!r}'.",
            origin,
            evidence,
        )

    def _raise_infinite(
        self,
        variable: InferenceVarType,
        typ: Type,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> NoReturn:
        del variable, typ
        self._raise_error("Cannot infer an infinite type.", origin, evidence)

    def _raise_error(
        self,
        message: str,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> NoReturn:
        """Cite the earliest evidence, preferring the origin that solved the variable (`_bind`).

        A merely structural variable-variable merge is a weaker witness than the
        constraint that solved a variable, so the related note favors the
        latter when both are present in *evidence*.
        """
        earlier = sorted(
            (origin_ for origin_ in evidence if origin_ != origin), key=self._origin_key
        )
        related: tuple[tuple[str, SourceSpan], ...] = ()
        if earlier:
            bindings = [origin_ for origin_ in earlier if evidence[origin_]]
            first = bindings[0] if bindings else earlier[0]
            subject = f"'{first.subject}'" if first.named else first.subject
            cause = f"constrained by {first.role.value} {subject}"
            related_message = (
                f"First {cause}."
                if first.type_param is None
                else f"{first.type_param} was first {cause}."
            )
            related = ((related_message, first.span),)
        raise InferenceError(
            message,
            span=origin.span,
            related=related,
            origins=tuple(
                sorted(self._merge_evidence(evidence, {origin: False}), key=self._origin_key)
            ),
        )

    def _contains_unresolved_variable(self, typ: Type) -> bool:
        return contains_inference_var(self.zonk(typ))

    def _unresolved_variables(self, typ: Type) -> frozenset[InferenceVarType]:
        return frozenset(
            node
            for node in iter_distinct_types(self.zonk(typ), alias_args=True)
            if isinstance(node, InferenceVarType)
        )
