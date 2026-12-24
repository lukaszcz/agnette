"""Build the :class:`~agnette.agl.ir.show_plans.ShowPlan` of a static type.

The plan is read off the type and the program's ``Show`` instances: a node whose type an
instance matches is custom, any other is derived from its structure, member by member.
Which instance matches is :func:`~agnette.agl.semantics.traits.solve_goal`'s decision.
Each nominal type reached is one definition over its own parameters, so the types that
recur, polymorphically too, give a finite plan.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property, partial
from typing import assert_never

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.show_plans import (
    ShowArray,
    ShowCustom,
    ShowDict,
    ShowFields,
    ShowGiven,
    ShowNode,
    ShowParam,
    ShowPlan,
    ShowRef,
    ShowVariants,
)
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

__all__ = ["ShowAnalysis", "analyze_show"]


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


class _Builder:
    def __init__(self, table: TypeTable, type_vars: tuple[str, ...]) -> None:
        self._table = table
        self._type_vars = type_vars
        self._indices: dict[DeclId, int] = {}
        self.bodies: list[ShowNode | None] = []
        self.summaries: list[_Summary] = []
        self.instances: list[int] = []

    def node(self, typ: Type, slots: Mapping[str, int]) -> ShowNode | None:
        """The unpruned node of *typ*, whose own definition parameters are *slots*."""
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
                return ShowRef(
                    self._definition(typ), tuple(self.node(arg, slots) for arg in typ.type_args)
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
        return ShowCustom(
            self.instances.index(decl),
            tuple(
                self.node(required.type_args[0], slots)
                for required, _ in use.context
                if self._table.builtin_trait_kind(required) is BuiltinTrait.SHOW
            ),
            bool(use.instance.context),
        )

    def _definition(self, typ: RecordType | EnumType) -> int:
        if (index := self._indices.get(typ.decl_id)) is not None:
            return index
        index = self._indices[typ.decl_id] = len(self.bodies)
        self.bodies.append(None)
        params = self._table.typedef_of(typ.decl_id).type_params
        slots = {name: slot for slot, name in enumerate(params)}
        generic = replace(typ, type_args=tuple(TypeVarType(name) for name in params), aliases=())
        if isinstance(generic, RecordType):
            self.bodies[index] = self._fields(generic, slots)
        else:
            self.bodies[index] = ShowVariants(
                tuple(
                    (member.name, self._fields(member, slots))
                    for member in self._table.enum_members(generic)
                )
            )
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
                    changed = True

    def summary(self, node: ShowNode | None) -> _Summary:
        """What *node* reaches, under the current definition summaries."""
        match node:
            case ShowCustom(context=context):
                return self._union(context) | _Summary(custom=True)
            case ShowParam(slot=slot):
                return _Summary(open=True) if slot < 0 else _Summary(params=frozenset((slot,)))
            case ShowGiven():
                return _Summary(custom=True, open=True)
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
    """Drop what renders the derived way, keeping only the definitions still referenced."""

    def __init__(self, builder: _Builder) -> None:
        self._builder = builder
        self._indices: dict[int, int] = {}
        self.definitions: list[ShowNode | None] = []

    def prune(self, node: ShowNode | None) -> ShowNode | None:
        summary = self._builder.summary(node)
        if not summary.custom and not summary.params:
            return None
        match node:
            case ShowCustom(instance=instance, context=context, is_function=is_function):
                return ShowCustom(instance, self._prune_all(context), is_function)
            case ShowParam() | ShowGiven():
                return node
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

    def _prune_all(self, nodes: Sequence[ShowNode | None]) -> tuple[ShowNode | None, ...]:
        return tuple(self.prune(node) for node in nodes)

    def _prune_fields(self, node: ShowFields) -> ShowFields:
        return ShowFields(
            tuple(
                (name, pruned)
                for name, child in node.fields
                if (pruned := self.prune(child)) is not None
            )
        )

    def _definition(self, index: int) -> int:
        if (pruned := self._indices.get(index)) is None:
            pruned = self._indices[index] = len(self.definitions)
            self.definitions.append(None)
            self.definitions[pruned] = self.prune(self._builder.bodies[index])
        return pruned


@dataclass(frozen=True)
class ShowAnalysis:
    """What showing a type runs.

    ``custom`` records that it reaches a custom or given ``Show``, ``open`` that it reaches
    an exception or a type variable, whose ``Show`` is not known statically.
    """

    custom: bool
    open: bool
    _builder: _Builder
    _root: ShowNode | None

    @cached_property
    def plan(self) -> ShowPlan | None:
        """Where ``Show`` differs from the derived way, built on demand; ``None`` if nowhere."""
        if not self.custom:
            return None
        pruner = _Pruner(self._builder)
        root = pruner.prune(self._root)
        return ShowPlan(root, tuple(pruner.definitions), tuple(self._builder.instances))


def analyze_show(typ: Type, table: TypeTable) -> ShowAnalysis:
    """Analyze what showing a value of the static type *typ* runs."""
    return table.show_analysis(typ, partial(_analyze, typ, table))


def _analyze(typ: Type, table: TypeTable) -> ShowAnalysis:
    builder = _Builder(table, type_var_leaves(typ))
    root = builder.node(typ, {})
    builder.summarize()
    summary = builder.summary(root)
    return ShowAnalysis(summary.custom, summary.open, builder, root)
