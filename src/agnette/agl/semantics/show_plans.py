"""Build the :class:`~agnette.agl.ir.show_plans.ShowPlan` of a static type.

The plan is read off the type and the program's ``Show`` instances: a node whose type an
instance matches is custom, any other is derived from its structure, member by member.
Which instance matches is :func:`~agnette.agl.semantics.traits.solve_goal`'s decision.
Each nominal type reached is one definition over its own parameters, so the types that
recur, polymorphically too, give a finite plan. An instance's evidence other than ``Show``
is built statically, so a declaration reaching an instance that needs some for its type
parameters has a definition per type arguments, finitely many only where those do not grow.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol, assert_never

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.show_plans import (
    ShowArray,
    ShowCustom,
    ShowDict,
    ShowEvidence,
    ShowFields,
    ShowGiven,
    ShowMarker,
    ShowNode,
    ShowParam,
    ShowPlan,
    ShowRef,
    ShowVariants,
)
from agnette.agl.semantics.parse_plans import pruned_fields
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    InstanceUse,
    Solved,
    solve_goal,
    type_var_leaves,
)
from agnette.agl.semantics.type_table import DeclId, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    DictType,
    EnumType,
    ExceptionType,
    RecordType,
    Type,
    TypeVarType,
)

__all__ = [
    "ShowAnalysis",
    "ShowContext",
    "UnboundedShow",
    "analyze_show",
    "marker_plan",
    "show_plan",
    "show_sites",
]


@dataclass(frozen=True, slots=True)
class _Summary:
    """What a node reaches: a custom or given ``Show``, parameters of its definition,
    unknowns.
    """

    custom: bool = False
    params: frozenset[int] = frozenset()
    open: bool = False

    def __or__(self, other: _Summary) -> _Summary:
        return _Summary(
            self.custom or other.custom, self.params | other.params, self.open or other.open
        )


_NOTHING = _Summary()


_STRUCTURED = (ArrayType, DictType, RecordType, EnumType, ExceptionType)


_OPEN = ShowParam(-1)
"""The node of an exception, whose ``Show`` is not known."""


class ShowContext[E](Protocol):
    """Gives the evidence entries of an instance use, in the order it takes them: each the
    type whose ``Show`` it takes, or what other evidence it needs, with the type that is for.
    """

    def __call__(self, use: InstanceUse) -> Sequence[tuple[Type, E | None]]: ...


@dataclass(frozen=True, slots=True)
class _Needing[E]:
    """The instance *use* needs *required* for a type parameter of the declaration *owner*."""

    use: InstanceUse
    required: E
    owner: str


class UnboundedShow(Exception):
    """No finite plan renders *typ*: what *needing* describes is needed for unboundedly many
    types.

    Without *needing*, the evidence of showing *typ* would contain itself.
    """

    def __init__(self, typ: Type, needing: _Needing[object] | None = None) -> None:
        super().__init__(typ, needing)
        self.typ = typ
        self.needing = needing


class _Builder[E]:
    def __init__(
        self,
        table: TypeTable,
        type_vars: tuple[str, ...],
        context: ShowContext[E],
        keyed: frozenset[DeclId] = frozenset(),
        given: Callable[[Type], E | None] | None = None,
    ) -> None:
        self._given = given
        self._table = table
        self._context = context
        self._keyed = keyed
        #: The other evidence the plan reads, after the type variables' ``Show``.
        self.extras: list[E] = []
        #: The instance uses at types the plan renders, not at definition parameters.
        self.sites: list[InstanceUse] = []
        # The definitions that need evidence for their own parameters, each with the first use
        # doing so, and, by referenced definition, those passing it their parameters.
        self.dependent: dict[int, _Needing[E]] = {}
        self.passing: dict[int, set[int]] = {}
        # The definition being built over its parameters.
        self._generic: tuple[int, frozenset[str]] | None = None
        self.decls: list[DeclId] = []
        self._type_vars = type_vars
        self._indices: dict[object, int] = {}
        self.bodies: list[ShowNode | None] = []
        self.summaries: list[_Summary] = []
        self._summary_cache: dict[int, _Summary] = {}
        self.instances: list[int] = []
        self._nodes: dict[
            tuple[int, tuple[tuple[str, int], ...], int | None], tuple[Type, ShowNode | None]
        ] = {}

    def node(self, typ: Type, slots: Mapping[str, int]) -> ShowNode | None:
        """The unpruned node of *typ*, whose own definition parameters are *slots*."""
        key = (id(typ), tuple(slots.items()), self._generic[0] if self._generic else None)
        if key not in self._nodes:
            self._nodes[key] = (typ, self._node(typ, slots))
        return self._nodes[key][1]

    def _node(self, typ: Type, slots: Mapping[str, int]) -> ShowNode | None:
        if (
            typ.aliases
            and not self._parametric((typ,))
            and self._given is not None
            and (request := self._given(typ)) is not None
        ):
            index = len(self._type_vars) + len(self.extras)
            self.extras.append(request)
            return ShowGiven(index)
        # An instance may be of an alias of any type, else only of a nominal or container one.
        if (typ.aliases or isinstance(typ, _STRUCTURED)) and (
            use := self._instance(typ)
        ) is not None:
            return self._custom(use, slots)
        match typ:
            case TypeVarType(name=name):
                slot = slots.get(name)
                return ShowGiven(self._type_vars.index(name)) if slot is None else ShowParam(slot)
            case ArrayType():
                return ShowArray(self.node(typ.elem, slots))
            case DictType():
                return ShowDict(self.node(typ.key, slots), self.node(typ.value, slots))
            case ExceptionType():
                return _OPEN
            case RecordType() | EnumType():
                # Evidence depends on whole arguments, also on those never rendered.
                parametric = self._parametric(typ.type_args)
                # Passing a definition's parameters on uses the definition over parameters.
                keyed = typ.decl_id in self._keyed and not parametric
                index = self._definition(typ, keyed)
                if parametric:
                    assert self._generic is not None
                    self.passing.setdefault(index, set()).add(self._generic[0])
                if keyed:
                    return ShowRef(index)
                # Arguments the definition never renders are not expanded.
                relevant = self._table.show_closure().relevant_params[typ.decl_id]
                params = self._table.typedef_of(typ.decl_id).type_params
                return ShowRef(
                    index,
                    tuple(
                        self.node(arg, slots) if name in relevant else None
                        for name, arg in zip(params, typ.type_args, strict=True)
                    ),
                )
            case _:
                return None

    def _instance(self, typ: Type) -> InstanceUse | None:
        if not self._table.has_instances(BuiltinTrait.SHOW):
            return None
        solved = solve_goal(
            self._table.builtin_trait(BuiltinTrait.SHOW, (typ,)), self._table, NO_GIVENS
        )
        assert isinstance(solved, Solved)
        return solved.instance

    def _custom(self, use: InstanceUse, slots: Mapping[str, int]) -> ShowCustom:
        decl = use.instance.decl_node_id
        if decl not in self.instances:
            self.instances.append(decl)
        if not self._parametric(tuple(typ for _, typ in use.type_args)):
            self.sites.append(use)
        context: list[ShowNode | None] = []
        for component, required in self._context(use):
            if required is None:
                context.append(self.node(component, slots))
                continue
            if self._parametric((component,)):
                assert self._generic is not None
                owner = self._table.typedef_of(self.decls[self._generic[0]]).name
                self.dependent.setdefault(self._generic[0], _Needing(use, required, owner))
            context.append(ShowEvidence(len(self._type_vars) + len(self.extras)))
            self.extras.append(required)
        return ShowCustom(self.instances.index(decl), tuple(context), bool(context))

    def _parametric(self, types: Sequence[Type]) -> bool:
        """Whether *types* mention parameters of the definition being built."""
        return self._generic is not None and any(
            name in self._generic[1] for typ in types for name in type_var_leaves(typ)
        )

    def _definition(self, typ: RecordType | EnumType, keyed: bool) -> int:
        decl = typ.decl_id
        params = self._table.typedef_of(decl).type_params
        key: object = decl
        if keyed:
            key = self._table.exact_type_key(replace(typ, aliases=()))
        if (index := self._indices.get(key)) is not None:
            return index
        index = self._indices[key] = len(self.bodies)
        self.bodies.append(None)
        self.decls.append(decl)
        slots = {} if keyed else {name: slot for slot, name in enumerate(params)}
        generic = typ
        if not keyed:
            generic = replace(
                typ, type_args=tuple(TypeVarType(name) for name in params), aliases=()
            )
        outer = self._generic
        self._generic = None if keyed else (index, frozenset(params))
        if isinstance(generic, RecordType):
            self.bodies[index] = self._fields(generic, slots)
        else:
            self.bodies[index] = ShowVariants(
                tuple(
                    (member.name, self._fields(member, slots))
                    for member in self._table.enum_members(generic)
                )
            )
        self._generic = outer
        return index

    def _fields(self, record: RecordType, slots: Mapping[str, int]) -> ShowFields:
        return ShowFields(
            tuple(
                (name, self.node(field_type, slots))
                for name, field_type in self._table.record_fields(record).items()
            )
        )

    def summarize(self) -> None:
        """Take the least fixpoint of what every definition reaches."""
        self.summaries = [_NOTHING] * len(self.bodies)
        changed = True
        while changed:
            changed = False
            for index, body in enumerate(self.bodies):
                summary = self.summary(body)
                if summary != self.summaries[index]:
                    self.summaries[index] = summary
                    self._summary_cache.clear()
                    changed = True

    def summary(self, node: ShowNode | None) -> _Summary:
        """What *node* reaches, under the current definition summaries."""
        key = id(node)
        if key not in self._summary_cache:
            self._summary_cache[key] = self._summary(node)
        return self._summary_cache[key]

    def _summary(self, node: ShowNode | None) -> _Summary:
        match node:
            case ShowCustom(context=context):
                return self._union(context) | _Summary(custom=True)
            case ShowParam(slot=slot):
                return _Summary(open=True) if slot < 0 else _Summary(params=frozenset((slot,)))
            case ShowGiven():
                return _Summary(custom=True, open=True)
            case ShowEvidence():
                return _NOTHING
            case ShowMarker():  # pragma: no cover
                raise AssertionError("no builder makes a marker")
            case ShowArray(element=element):
                return self.summary(element)
            case ShowDict(key=key, value=value):
                return self._union((key, value))
            case ShowFields(fields=fields):
                return self._union(child for _, child in fields)
            case ShowVariants(variants=variants):
                return self._union(fields for _, fields in variants)
            case ShowRef(definition=definition, args=args):
                reached = self.summaries[definition]
                used = self._union(args[slot] for slot in reached.params)
                return used | _Summary(custom=reached.custom, open=reached.open)
            case None:
                return _NOTHING
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _union(self, nodes: Iterable[ShowNode | None]) -> _Summary:
        combined = _NOTHING
        for node in nodes:
            combined |= self.summary(node)
        return combined


class _Pruner:
    """Drop what renders the derived way, keeping only what is still referenced: definitions,
    instances and evidence.
    """

    def __init__[E](self, builder: _Builder[E], type_vars: int) -> None:
        self._builder = builder
        self._type_vars = type_vars
        self._indices: dict[int, int] = {}
        self.definitions: list[ShowNode | None] = []
        #: The builder's index of each instance and each other evidence kept, in plan order.
        self.instances: dict[int, int] = {}
        self.extras: dict[int, int] = {}
        self._nodes: dict[int, ShowNode | None] = {}

    def prune(self, node: ShowNode | None) -> ShowNode | None:
        key = id(node)
        if key not in self._nodes:
            self._nodes[key] = self._prune(node)
        return self._nodes[key]

    def _prune(self, node: ShowNode | None) -> ShowNode | None:
        summary = self._builder.summary(node)
        if not summary.custom and not summary.params:
            return None
        match node:
            case ShowCustom(instance=instance, context=context, is_function=is_function):
                kept = self.instances.setdefault(instance, len(self.instances))
                return ShowCustom(kept, self._prune_context(context), is_function)
            case ShowGiven(index=index) if index >= self._type_vars:
                return ShowGiven(self._evidence(ShowEvidence(index)).index)
            case ShowParam() | ShowGiven():
                return node
            case ShowEvidence() | ShowMarker():  # pragma: no cover
                raise AssertionError("evidence is not rendered")
            case ShowArray(element=element):
                return ShowArray(self.prune(element))
            case ShowDict(key=key, value=value):
                return ShowDict(self.prune(key), self.prune(value))
            case ShowFields():
                return self._prune_fields(node)
            case ShowVariants(variants=variants):
                return ShowVariants(
                    tuple(
                        (name, pruned)
                        for name, fields in variants
                        if (pruned := self._prune_fields(fields)).fields
                    )
                )
            case ShowRef(definition=definition, args=args):
                used = self._builder.summaries[definition].params
                return ShowRef(
                    self._definition(definition),
                    tuple(
                        self.prune(arg) if slot in used else None for slot, arg in enumerate(args)
                    ),
                )
            case None:  # pragma: no cover
                raise AssertionError("a node reaching something is a node")
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _prune_context(self, nodes: Sequence[ShowNode | None]) -> tuple[ShowNode | None, ...]:
        return tuple(
            self._evidence(node) if isinstance(node, ShowEvidence) else self.prune(node)
            for node in nodes
        )

    def _evidence(self, node: ShowEvidence) -> ShowEvidence:
        next_index = self._type_vars + len(self.extras)
        return ShowEvidence(self.extras.setdefault(node.index - self._type_vars, next_index))

    def _prune_fields(self, node: ShowFields) -> ShowFields:
        return ShowFields(pruned_fields(node.fields, self.prune))

    def _definition(self, index: int) -> int:
        if (pruned := self._indices.get(index)) is None:
            pruned = self._indices[index] = len(self.definitions)
            self.definitions.append(None)
            self.definitions[pruned] = self.prune(self._builder.bodies[index])
        return pruned


@dataclass(frozen=True, slots=True)
class ShowAnalysis:
    """What showing a type runs.

    ``custom`` records that it reaches a custom or given ``Show``, ``open`` that it reaches
    an exception or a type variable, whose ``Show`` is not known statically.
    """

    custom: bool
    open: bool


def analyze_show(typ: Type, table: TypeTable) -> ShowAnalysis:
    """Analyze what showing a value of the static type *typ* runs."""
    return table.show_analysis(typ, partial(_analyze, typ, table))


def _written_show(table: TypeTable, use: InstanceUse) -> tuple[tuple[Type, None], ...]:
    """The entries of *use* for its written ``Show`` constraints."""
    return tuple(
        (required.type_args[0], None)
        for required, _ in use.context
        if table.builtin_trait_kind(required) is BuiltinTrait.SHOW
    )


def _analyze(typ: Type, table: TypeTable) -> ShowAnalysis:
    builder = _Builder[None](table, type_var_leaves(typ), partial(_written_show, table))
    root = builder.node(typ, {})
    builder.summarize()
    summary = builder.summary(root)
    return ShowAnalysis(summary.custom, summary.open)


def _build[E](
    typ: Type,
    table: TypeTable,
    context: ShowContext[E],
    given: Callable[[Type], E | None] | None = None,
) -> tuple[_Builder[E], ShowNode | None, _Needing[E] | None]:
    """Build the unpruned plan of *typ*, whose instance uses take *context*.

    Definitions are over their parameters unless they need evidence for them, and then per
    type arguments, unless those grow without end: the last result then describes a use
    needing it there.
    """
    type_vars = type_var_leaves(typ)
    builder = _Builder(table, type_vars, context, given=given)
    root = builder.node(typ, {})
    dependent = dict(builder.dependent)
    pending = list(dependent)
    while pending:
        index = pending.pop()
        for outer in builder.passing.get(index, ()):
            if outer not in dependent:
                dependent[outer] = dependent[index]
                pending.append(outer)
    if not dependent:
        return builder, root, None
    infinite = table.show_closure().infinite
    needing = next(
        (need for index, need in sorted(dependent.items()) if builder.decls[index] in infinite),
        None,
    )
    keyed = frozenset(builder.decls[index] for index in dependent) - infinite
    builder = _Builder(table, type_vars, context, keyed, given)
    return builder, builder.node(typ, {}), needing


def marker_plan(typ: Type) -> ShowPlan:
    """The plan writing ``<typ>``, for a type that has no finite one."""
    return ShowPlan(ShowMarker(f"<{typ!r}>"), (), ())


def show_plan[E](
    typ: Type,
    table: TypeTable,
    context: ShowContext[E],
    given: Callable[[Type], E | None] | None = None,
) -> tuple[ShowPlan, tuple[E, ...]]:
    """Return the plan of *typ*, which :func:`analyze_show` finds custom, and the other
    evidence it reads.

    Raises :class:`UnboundedShow` if no finite plan exists.
    """
    builder, root, needing = _build(typ, table, context, given)
    if needing is not None:
        raise UnboundedShow(typ, needing)
    builder.summarize()
    pruner = _Pruner(builder, len(type_var_leaves(typ)))
    pruned = pruner.prune(root)
    instances = tuple(builder.instances[index] for index in pruner.instances)
    plan = ShowPlan(pruned, tuple(pruner.definitions), instances)
    return plan, tuple(builder.extras[index] for index in pruner.extras)


def show_sites(typ: Type, table: TypeTable) -> Sequence[InstanceUse]:
    """Return the instance uses, at the types they render, within showing *typ*.

    Where no finite plan reaches them all, those within the growing types may be missing;
    every other is returned.
    """

    def context(use: InstanceUse) -> Sequence[tuple[Type, InstanceUse | None]]:
        # A generic instance may get hidden entries for any of its type arguments.
        return (
            *_written_show(table, use),
            *((argument, use) for _, argument in use.type_args),
        )

    return _build(typ, table, context)[0].sites
