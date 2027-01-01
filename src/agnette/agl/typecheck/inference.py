"""Checker-independent first-order inference for AgL semantic types.

This module owns solver-local flexible variables, fresh scheme instantiation,
exact equality constraints, contextual completion, final zonking, solve
requirements, and constraint provenance. It depends only on semantic types and
an optional nominal table for the directed member-to-enum check at the
outer unification boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import cast, overload

from agnette.agl.diagnostics import AglError
from agnette.agl.semantics.type_table import DeclId, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BottomType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    RecordType,
    TraitType,
    Type,
    TypeVarType,
    contains_inference_var,
    exact_arguments,
    expand_aliases,
    has_aliases,
    iter_distinct_types,
    map_type_parts,
    prepend_aliases,
    same_structure,
    substitute,
    type_children,
    with_aliases,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.alias_flow import AliasFlow, Constraint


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


# Roles whose written type the variables take, rather than collect.
_PINNING_ROLES = frozenset(
    (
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
    """The memoised walk of :meth:`InferenceEngine.zonk`, compressing the *solutions* it crosses.

    An object rather than a recursive closure, which would be left to the garbage collector.
    """

    __slots__ = ("_done", "_find", "_representatives", "_solutions")

    def __init__(
        self,
        find: Callable[[InferenceVarType], InferenceVarType],
        solutions: dict[InferenceVarType, Type],
        *,
        representatives: bool = True,
    ) -> None:
        self._representatives = representatives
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
                solved = self._solutions[root] = self(solution)
                result = prepend_aliases(solved, result.aliases)
            elif self._representatives and result != root:
                result = prepend_aliases(root, result.aliases)
        self._done[id(node)] = node, result
        return result


def _has_exact_arguments(typ: Type) -> bool:
    return any(map(exact_arguments, iter_distinct_types(typ)))


class _Settled:
    """The pairs of types whose relating changes nothing as long as the engine does not change.

    Types share parts, so a walk down two of them meets most pairs more than once.
    """

    __slots__ = ("_change", "_pairs", "recursive")

    def __init__(self) -> None:
        self._change = -1
        # Whether the walk met a context made of the very variable it would complete.
        self.recursive = False
        # Retains each pair, so that no id is reused.
        self._pairs: dict[tuple[int, int], tuple[Type, Type]] = {}

    def holds(self, left: Type, right: Type, change: int) -> bool:
        """Whether *left* and *right* were recorded since *change*, the latest one."""
        if change != self._change:
            self._change = change
            self._pairs.clear()
        return (id(left), id(right)) in self._pairs

    def add(self, left: Type, right: Type) -> None:
        """Record a pair related without a change."""
        self._pairs[id(left), id(right)] = left, right


class InferenceEngine:
    """A provenance-aware, first-order unifier for one inference region.

    Flexible variables form a deterministic union-find forest. A root may
    additionally have one structural solution. Rigid source variables are
    ordinary leaves: they can only equal themselves, while a flexible variable
    may solve to one. When given a type table, the engine optionally permits
    nominal widening at the outer constraint; callers apply all other
    assignability rules after :meth:`zonk`.

    Equality ignores aliases: solutions hold structure only, and once a constraint
    carries an alias, :class:`~agnette.agl.typecheck.alias_flow.AliasFlow` settles the
    chains by the direction of each constraint, from *left* into *right*.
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
        # Counts the changes of solutions, links and evidence, see _Settled.
        self._change = 0
        self._requirements: dict[InferenceVarType, ConstraintOrigin] = {}
        # Until a constraint carries an alias, they are only logged.
        self._aliases: AliasFlow | None = None
        self._log: list[tuple[Constraint, bool]] = []
        # Whether any constraint has carried an alias.
        self._met_alias = False
        self._variance: dict[tuple[DeclId, int], frozenset[bool]] = {}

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
        self, left: Type, right: Type, origin: ConstraintOrigin, *, allow_widening: bool = True
    ) -> None:
        """Unify exactly, optionally allowing direct nominal widening to the right."""
        self._unify(left, right, origin, {}, _Settled(), allow_widening=allow_widening)
        self._relate(left, right, origin)

    def complete_from_context(
        self, inferred: Type, context: Type, origin: ConstraintOrigin
    ) -> None:
        """Use matching context to fill only unresolved inferred representatives.

        Unlike :meth:`unify`, this never reports shape mismatches and never
        changes a flexible representative already solved by equality evidence.
        """
        settled = _Settled()
        self._complete(inferred, context, origin, settled)
        if not settled.recursive:
            self._relate(inferred, context, origin, fill=True)

    def expectation(self, slot: Type, *, keep_params: bool, partless: bool = False) -> Type:
        """The type to check a value against before unifying it with *slot*.

        A position still collecting values must not dictate aliases to the value checked,
        which would make the result depend on operand order: it becomes a fresh variable,
        or loses its aliases where another type widens to it. With *keep_params*, a
        function's parameters stay, for a lambda to read them. A *partless* value, an empty
        literal, has nothing to dictate to, and keeps the variables of a slot met without aliases.
        """
        seen = self._met_alias or has_aliases(slot)
        # A trait argument states its type, so a value read from it must not take a collected
        # one, even before the region has met an alias.
        if not seen and not _has_exact_arguments(self.structure(slot)):
            return slot if partless else self._apart(slot)
        return self._activate().expectation(
            slot, self.fresh, keep_params=keep_params, exact_only=not seen
        )

    def _apart(self, typ: Type) -> Type:
        """*typ* with each unsolved variable replaced by a fresh one."""
        if isinstance(typ, InferenceVarType):
            return self.fresh() if self.solution_of(typ) is None else typ
        return map_type_parts(typ, self._apart) if contains_inference_var(typ) else typ

    def _relate(
        self, value: Type, slot: Type, origin: ConstraintOrigin, *, fill: bool = False
    ) -> None:
        """Let the alias chains of *value* flow into *slot*."""
        constraint = Constraint(value, slot, origin, fill)
        pin = origin.role in _PINNING_ROLES
        self._met_alias = self._met_alias or has_aliases(value) or has_aliases(slot)
        if self._aliases is None and not self._met_alias:
            self._log.append((constraint, pin))
        else:
            self._flow(self._activate(), constraint, pin=pin)

    def _activate(self) -> AliasFlow:
        """The alias layer of this region, holding every constraint so far."""
        if self._aliases is None:
            self._aliases = AliasFlow(self)
            for constraint, pin in self._log:
                self._flow(self._aliases, constraint, pin=pin)
            self._log.clear()
        return self._aliases

    @staticmethod
    def _flow(aliases: AliasFlow, constraint: Constraint, *, pin: bool) -> None:
        aliases.flow(constraint.value, constraint.slot, constraint, pin=pin, fill=constraint.fill)
        if pin:
            # A stated type is on either side, and the variables are on the other.
            aliases.flow(constraint.slot, constraint.value, constraint, pin=pin)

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
        if self._aliases is not None:
            return self._aliases.read(typ)
        return self.structure(typ)

    def positions(self, typ: Type) -> Type:
        """:meth:`zonk`, leaving every unsolved variable itself, not its representative.

        For a type that flows on: the alias layer tells positions apart by their variables,
        also in what is recorded before the region meets an alias.
        """
        if not contains_inference_var(typ):
            return typ
        if self._aliases is not None:
            return self._aliases.read(typ)
        return _Zonk(self._find, self._solution, representatives=False)(typ)

    def structure(self, typ: Type) -> Type:
        """:meth:`zonk` as structural unification left it, without settled aliases."""
        if not contains_inference_var(typ):
            return typ
        return _Zonk(self._find, self._solution)(typ)

    def solution_of(self, variable: InferenceVarType) -> Type | None:
        """The solution of *variable*, if it has one."""
        return self._solution.get(self._find(variable))

    def solve(self, left: Type, right: Type, constraint: Constraint, *, fill: bool = False) -> None:
        """Unify two alias arguments, or just complete the first from the second with *fill*."""
        origin = cast(ConstraintOrigin, constraint.token)
        if fill:
            self._complete(left, right, origin, _Settled())
        else:
            self._unify(left, right, origin, {}, _Settled())

    def takes(self, node: Type, index: int) -> bool:
        """Whether child *index* of *node* is, somewhere, what a function takes."""
        return True in self._positions(node, index)

    def contravariant(self, node: Type, index: int) -> bool:
        """Whether values flow into child *index* of *node* only, never out of it."""
        return self._positions(node, index) == {True}

    def _positions(self, node: Type, index: int) -> frozenset[bool]:
        """Where child *index* of *node* occurs: ``True`` for under a function's parameter."""
        if isinstance(node, FunctionType):
            return frozenset({index < len(node.params)})
        if self._type_table is None or not isinstance(node, (RecordType, EnumType)):
            return frozenset()
        return self._occurrences(node.decl_id, index)

    def _occurrences(self, decl_id: DeclId, index: int) -> frozenset[bool]:
        """Compute variance as a least fixed point over reachable declaration parameters."""
        root = (decl_id, index)
        if root in self._variance:
            return self._variance[root]
        assert self._type_table is not None
        bodies: dict[tuple[DeclId, int], tuple[Type, tuple[Type, ...]]] = {}
        pending = [root]
        while pending:
            key = pending.pop()
            if key in bodies or key in self._variance:
                continue
            typedef = self._type_table.typedef_of(key[0])
            parts = (*[part for _, part in typedef.fields], *typedef.members)
            bodies[key] = (TypeVarType(typedef.type_params[key[1]]), parts)
            types = list(parts)
            visited: set[int] = set()
            while types:
                typ = types.pop()
                if id(typ) in visited:
                    continue
                visited.add(id(typ))
                if isinstance(typ, (RecordType, EnumType)):
                    pending.extend((typ.decl_id, i) for i in range(len(typ.type_args)))
                types.extend(type_children(typ))

        results = {key: frozenset[bool]() for key in bodies}
        while True:
            changed = False
            for key, (parameter, parts) in bodies.items():
                found: set[bool] = set()
                positions = [(part, False) for part in parts]
                visited_positions: set[tuple[int, bool]] = set()
                while positions:
                    typ, taken = positions.pop()
                    if (id(typ), taken) in visited_positions:
                        continue
                    visited_positions.add((id(typ), taken))
                    if typ == parameter:
                        found.add(taken)
                    elif isinstance(typ, FunctionType):
                        positions += [(part, not taken) for part in typ.params]
                        positions.append((typ.result, taken))
                    elif isinstance(typ, (RecordType, EnumType)):
                        for position, argument in enumerate(typ.type_args):
                            child = (typ.decl_id, position)
                            for under in self._variance.get(child, results.get(child, frozenset())):
                                positions.append((argument, taken != under))
                    else:
                        positions += [(part, taken) for part in type_children(typ)]
                result = frozenset(found)
                if result != results[key]:
                    results[key] = result
                    changed = True
            if not changed:
                break
        self._variance.update(results)
        return self._variance[root]

    def mismatch(self, constraint: Constraint) -> None:
        """Report that the aliases of *constraint*'s value do not fit its slot.

        A context completing a result reports nothing: the value is checked against it next,
        which words the mismatch.
        """
        if constraint.fill:
            return
        expected, got = self.zonk(constraint.slot), self.zonk(constraint.value)
        self._raise_error(
            f"Type mismatch: expected '{expected!r}', got '{got!r}'.",
            cast(ConstraintOrigin, constraint.token),
            self._evidence_in(constraint.value),
        )

    def is_solved(self, variable: InferenceVarType) -> bool:
        """Return whether ``variable`` has a fully resolved final solution."""
        # Solving is structural: no need to settle the aliases.
        return not contains_inference_var(self.structure(variable))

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
        if within is None and self._aliases is not None:
            self._aliases.settle()
        scope = None if within is None else self._unresolved_variables(within)
        for variable, origin in self._requirements.items():
            if not self.is_solved(variable) and (
                scope is None or scope & self._unresolved_variables(variable)
            ):
                # Rendered as the user wrote it: a ``_`` slot has a private rigid name.
                parameter = origin.type_param and repr(TypeVarType(origin.type_param))
                if origin.role is ConstraintRole.RECEIVER_WIDENING:
                    raise InferenceError(
                        f"Cannot infer type argument '{parameter}' of enum '{origin.subject}' from "
                        "this receiver; annotate the receiver's type or cast it with 'as'.",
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
                        "type annotation."
                        if origin.role is ConstraintRole.LITERAL_ELEMENT
                        else f"Cannot infer the type of a '?' in this call of '{origin.subject}'; "
                        "annotate the function it makes.",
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
        settled: _Settled,
        *,
        allow_widening: bool = False,
    ) -> None:
        if settled.holds(left, right, self._change):
            return
        change = self._change
        self._unify_heads(left, right, origin, inherited, settled, allow_widening=allow_widening)
        if change == self._change:
            settled.add(left, right)

    def _unify_heads(
        self,
        left: Type,
        right: Type,
        origin: ConstraintOrigin,
        inherited: _Evidence,
        settled: _Settled,
        *,
        allow_widening: bool,
    ) -> None:
        original_left, original_right = left, right
        left = self.structure(left)
        right = self.structure(right)
        if same_structure(left, right):
            self._add_evidence_from_type(left, origin)
            return
        if isinstance(left, BottomType) or isinstance(right, BottomType):
            return
        if isinstance(left, InferenceVarType):
            self._bind(left, right, origin)
            return
        if isinstance(right, InferenceVarType):
            self._bind(right, left, origin)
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
                    self._unify(value_arg, member_arg, origin, evidence, settled)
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
                        settled,
                    )
                return
        if isinstance(left, ArrayType) and isinstance(right, ArrayType):
            self._unify(left.elem, right.elem, origin, evidence, settled)
            return
        if isinstance(left, DictType) and isinstance(right, DictType):
            self._unify(left.key, right.key, origin, evidence, settled)
            self._unify(left.value, right.value, origin, evidence, settled)
            return
        if isinstance(left, FunctionType) and isinstance(right, FunctionType):
            if len(left.params) != len(right.params):
                self._raise_mismatch(left, right, origin, evidence)
            for left_param, right_param in zip(left.params, right.params, strict=True):
                self._unify(left_param, right_param, origin, evidence, settled)
            self._unify(left.result, right.result, origin, evidence, settled)
            return
        if (
            (isinstance(left, RecordType) and isinstance(right, RecordType))
            or (isinstance(left, TraitType) and isinstance(right, TraitType))
            or (isinstance(left, EnumType) and isinstance(right, EnumType))
        ):
            if not _same_nominal_declaration(left, right):
                self._raise_mismatch(left, right, origin, evidence)
            self._unify_nominal_args(
                left.type_args, right.type_args, left, right, origin, evidence, settled
            )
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
        settled: _Settled,
    ) -> None:
        if len(left_args) != len(right_args):
            self._raise_mismatch(left, right, origin, evidence)
        for left_arg, right_arg in zip(left_args, right_args, strict=True):
            self._unify(left_arg, right_arg, origin, evidence, settled)

    def _bind(self, variable: InferenceVarType, typ: Type, origin: ConstraintOrigin) -> None:
        variable = self._find(variable)
        typ = self.structure(typ)
        if isinstance(typ, InferenceVarType):
            self._merge(variable, self._find(typ), origin)
            return
        if self._occurs(variable, typ):
            evidence = self._merge_evidence(self._evidence[variable], self._evidence_in(typ))
            self._raise_infinite(variable, typ, origin, evidence)
        self._change += 1
        self._solution[variable] = expand_aliases(typ) if has_aliases(typ) else typ
        if self._aliases is not None:
            self._aliases.forget()
        self._add_evidence(variable, origin, binding=True)

    def _merge(
        self,
        first: InferenceVarType,
        second: InferenceVarType,
        origin: ConstraintOrigin,
    ) -> None:
        if self._order[first] > self._order[second]:
            first, second = second, first
        self._change += 1
        self._parent[second] = first
        if self._aliases is not None:
            self._aliases.forget()
        self._evidence[first] = self._merge_evidence(
            self._evidence[first], self._evidence[second], {origin: False}
        )
        self._evidence.pop(second)

    def _complete(
        self, inferred: Type, context: Type, origin: ConstraintOrigin, settled: _Settled
    ) -> None:
        if settled.holds(inferred, context, self._change):
            return
        change = self._change
        self._complete_heads(inferred, context, origin, settled)
        if change == self._change:
            settled.add(inferred, context)

    def _complete_heads(
        self, inferred: Type, context: Type, origin: ConstraintOrigin, settled: _Settled
    ) -> None:
        inferred = self.structure(inferred)
        context = self.structure(context)
        if isinstance(inferred, BottomType) or isinstance(context, BottomType):
            return
        if isinstance(inferred, InferenceVarType):
            if isinstance(context, InferenceVarType) and inferred == context:
                return
            if self._occurs(inferred, context):
                settled.recursive = True
            else:
                self._bind(inferred, context, origin)
            return
        if isinstance(inferred, ArrayType) and isinstance(context, ArrayType):
            self._complete(inferred.elem, context.elem, origin, settled)
            return
        if isinstance(inferred, DictType) and isinstance(context, DictType):
            self._complete(inferred.key, context.key, origin, settled)
            self._complete(inferred.value, context.value, origin, settled)
            return
        if isinstance(inferred, FunctionType) and isinstance(context, FunctionType):
            if len(inferred.params) != len(context.params):
                return
            for inferred_param, context_param in zip(inferred.params, context.params, strict=True):
                self._complete(inferred_param, context_param, origin, settled)
            self._complete(inferred.result, context.result, origin, settled)
            return
        if isinstance(inferred, RecordType) and isinstance(context, RecordType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin, settled)
            return
        if isinstance(inferred, TraitType) and isinstance(context, TraitType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin, settled)
            return
        if isinstance(inferred, EnumType) and isinstance(context, EnumType):
            if _same_nominal_declaration(inferred, context):
                self._complete_nominal_args(inferred.type_args, context.type_args, origin, settled)
            elif self._type_table is not None:
                inferred_members = self._type_table.enum_member_ids(inferred)
                context_members = self._type_table.enum_member_ids(context)
                if inferred_members.keys() <= context_members.keys():
                    for decl_id, inferred_member in inferred_members.items():
                        self._complete_nominal_args(
                            inferred_member.type_args,
                            context_members[decl_id].type_args,
                            origin,
                            settled,
                        )
            return
        if self._type_table is not None:
            for value, target in ((inferred, context), (context, inferred)):
                if not (isinstance(value, RecordType) and isinstance(target, EnumType)):
                    continue
                member = self._type_table.enum_member_by_decl(target, value.decl_id)
                if member is not None:
                    self._complete_nominal_args(value.type_args, member.type_args, origin, settled)
                return

    def _complete_nominal_args(
        self,
        inferred_args: tuple[Type, ...],
        context_args: tuple[Type, ...],
        origin: ConstraintOrigin,
        settled: _Settled,
    ) -> None:
        if len(inferred_args) != len(context_args):
            return
        for inferred_arg, context_arg in zip(inferred_args, context_args, strict=True):
            self._complete(inferred_arg, context_arg, origin, settled)

    def widened_args(self, value: Type, slot: Type) -> list[tuple[Type, Type]] | None:
        """The argument pairs of a member or enum subset widened into an enum, if it is one."""
        if self._type_table is None or not isinstance(slot, EnumType):
            return None
        if isinstance(value, RecordType):
            member = self._type_table.enum_member_by_decl(slot, value.decl_id)
            return None if member is None else list(zip(value.type_args, member.type_args))
        if isinstance(value, EnumType) and not _same_nominal_declaration(value, slot):
            members = self._type_table.enum_member_ids(slot)
            return [
                pair
                for decl_id, member in self._type_table.enum_member_ids(value).items()
                if decl_id in members
                for pair in zip(member.type_args, members[decl_id].type_args)
            ]
        return None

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
        return any(self._find(other) == variable for other in self._variables_in(typ))

    @staticmethod
    def _variables_in(typ: Type) -> Iterator[InferenceVarType]:
        """Every variable *typ* is made of, aliases aside, once for each of its objects."""
        if contains_inference_var(typ):
            for node in iter_distinct_types(typ):
                if isinstance(node, InferenceVarType):
                    yield node

    def _evidence_in(self, typ: Type) -> _Evidence:
        return self._merge_evidence(
            *(self._evidence[self._find(variable)] for variable in self._variables_in(typ))
        )

    def _add_evidence_from_type(self, typ: Type, origin: ConstraintOrigin) -> None:
        for variable in self._variables_in(typ):
            self._add_evidence(variable, origin)

    def _add_evidence(
        self, variable: InferenceVarType, origin: ConstraintOrigin, *, binding: bool = False
    ) -> None:
        evidence = self._evidence[self._find(variable)]
        if binding or origin not in evidence:
            evidence[origin] = binding or evidence.get(origin, False)
            self._change += 1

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
    ) -> None:
        self._raise_error(
            f"Type mismatch: '{left!r}' and '{right!r}' must be the same type here.",
            origin,
            evidence,
        )

    def _raise_infinite(
        self,
        variable: InferenceVarType,
        typ: Type,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> None:
        del variable, typ
        self._raise_error(
            "Cannot infer a type here: it would have to contain itself.", origin, evidence
        )

    def _raise_error(
        self,
        message: str,
        origin: ConstraintOrigin,
        evidence: _Evidence,
    ) -> None:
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
            constraint = (
                f"{first.role.value} '{first.subject}'"
                if first.named
                else f"the {first.subject[:1].lower()}{first.subject[1:]}"
            )
            cause = f"constrained by {constraint}"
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
            for node in iter_distinct_types(self.structure(typ), alias_args=True)
            if isinstance(node, InferenceVarType)
        )
