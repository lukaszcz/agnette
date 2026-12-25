"""Hidden evidence: the constraints that declarations need without writing them.

A generic function, a contextual instance and a trait (for its default bodies and default
arguments) are *nodes*. Checking a body records, per occurrence, what its evidence entries
ask for (:class:`Recorded`) and the declaration it uses that may take hidden evidence, with the
type arguments (:class:`GenericUse`): a call or function value, a construction of a trait
value. The needs are those of ``Show``, ``Complete``, type terms and, where ``Decodable`` is
given, ``Parse``. A trait member's hidden entries are fixed
(:func:`~agnette.agl.semantics.evidence.member_implied`), so its needs are never recorded.

Once an import SCC's bodies are checked, :func:`complete_implied` takes the least fixpoint of
the needs over the recorded requests and uses, and :func:`build_evidence` then builds each
occurrence's evidence, once.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.semantics.evidence import (
    EvidenceBuilder,
    EvidenceTerm,
    ExplicitEv,
    HostEvidenceTerms,
    HostTerm,
    ImpliedEv,
    ReadingRequest,
    Request,
    TermRequest,
    TraitRequest,
    UnmetComponent,
    UnmetNeed,
    UnreadableType,
    context_key,
    goal_parts,
    implied_order,
    implied_request,
    leaf_needs,
    reading_sites,
    reads_by_parts,
    renders_custom,
    takes_evidence,
)
from agnette.agl.semantics.show_plans import UnboundedShow, analyze_show, show_sites
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    Givens,
    InstanceUse,
    Solved,
    type_var_leaves,
)
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import InternedTypeId, TraitType, Type, TypePool

__all__ = [
    "GenericUse",
    "HostRequest",
    "HostSite",
    "ImpliedModule",
    "NeedNode",
    "Recorded",
    "UnbuiltOccurrence",
    "build_evidence",
    "build_host_evidence",
    "complete_implied",
]


@dataclass(slots=True)
class NeedNode:
    """A declaration that may take hidden evidence for its type parameters."""

    decl: int
    type_params: tuple[str, ...]
    #: An insertion-ordered set.
    needs: dict[ImpliedEv, None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Recorded:
    """A *request* made under *givens* in the node *caller*, if in one.

    A *rendering*'s evidence is taken only where it runs user code. An *optional* one is left
    out where it cannot be built.
    """

    request: Request
    givens: Givens
    caller: NeedNode | None
    rendering: bool = False
    optional: bool = False


@dataclass(frozen=True, slots=True)
class GenericUse:
    """A use, at *node_id*, of the declaration *callee* at *type_args*.

    *caller* is the node it occurs in, if any, and *givens* are the constraints in scope
    there.
    """

    node_id: int
    callee: int
    type_args: Mapping[str, Type]
    caller: NeedNode | None
    givens: Givens


@dataclass(frozen=True, slots=True)
class HostRequest:
    """Evidence the host reads or completes a parameter by; *wraps* as for ``HostTerm``."""

    request: Request
    wraps: bool


@dataclass(frozen=True, slots=True)
class HostSite:
    """What the host needs for a parameter: ``parse`` is ``None`` where no instance reads it."""

    parse: HostRequest | None
    complete: HostRequest
    payload_parse: HostRequest | None = None


class ImpliedModule(Protocol):
    """What one checked module contributes to the fixpoint and its evidence."""

    @property
    def type_table(self) -> TypeTable:
        """The types the module's goals are solved against."""
        ...

    @property
    def need_nodes(self) -> Mapping[int, NeedNode]:
        """The module's nodes, by declaration id."""
        ...

    @property
    def goal_sites(self) -> Mapping[int, Mapping[int, Recorded | ExplicitEv]]:
        """The written evidence entries of each occurrence, by node id and slot."""
        ...

    @property
    def generic_uses(self) -> Mapping[int, GenericUse]:
        """The module's uses of declarations, by node id."""
        ...

    @property
    def host_sites(self) -> Mapping[int, HostSite]:
        """What the host reads the module's parameters with, by node id."""
        ...


@dataclass(frozen=True, slots=True)
class _Use:
    """A use, in the node *caller*, of a node at *type_args*."""

    module: ImpliedModule
    type_args: Mapping[str, Type]
    caller: NeedNode
    givens: Givens


class _Fixpoint:
    def __init__(
        self,
        nodes: Mapping[int, NeedNode],
        constraints: Mapping[int, tuple[ImpliedEv, ...]],
    ) -> None:
        self._nodes = nodes
        self._constraints = constraints
        #: The uses of each node, to revisit when it gets a need.
        self._uses: dict[int, list[_Use]] = {}
        self._pending: list[tuple[ImpliedModule, Recorded]] = []
        # Each goal is visited once per context, so nesting cannot unfold them.
        self._visited: set[tuple[int, tuple[object, ...], TraitType | InternedTypeId]] = set()
        self._types = TypePool()

    def visit(self, module: ImpliedModule, item: Recorded) -> None:
        self._pending.append((module, item))

    def use(
        self,
        module: ImpliedModule,
        callee: int,
        type_args: Mapping[str, Type],
        caller: NeedNode | None,
        givens: Givens,
    ) -> None:
        """Register a use; only one in a node can give its caller needs."""
        if caller is None:
            return
        added = _Use(module, type_args, caller, givens)
        node = self._nodes.get(callee)
        if node is None:
            known: Sequence[ImpliedEv] = self._constraints.get(callee, ())
        else:
            self._uses.setdefault(callee, []).append(added)
            known = tuple(node.needs)
        for need in known:
            self._require(added, need)

    def _require(self, use: _Use, need: ImpliedEv) -> None:
        """Visit what the callee's *need* at *use* asks for."""
        try:
            request = implied_request(need, use.type_args, use.module.type_table, use.givens)
        except UnreadableType:
            return  # Building the occurrence's evidence reports it.
        self.visit(use.module, Recorded(request, use.givens, use.caller))

    def run(self) -> None:
        """Visit every request; needs only grow and are finitely many."""
        while self._pending:
            module, item = self._pending.pop()
            caller = item.caller
            if caller is None:
                continue
            request, givens = item.request, item.givens
            # Only goals have parts, which could unfold without end.
            if isinstance(request, TraitRequest):
                key = (
                    id(caller),
                    context_key(givens, self._types),
                    self._types.exact_key(request.goal),
                )
                if key in self._visited:
                    continue
                self._visited.add(key)
            table = module.type_table
            sites, reads = _component_uses(request, table, givens)
            for need in (*leaf_needs(request, table, givens), *reads):
                if need.type_var in caller.type_params and need not in caller.needs:
                    caller.needs[need] = None
                    for use in self._uses.get(caller.decl, ()):
                        self._require(use, need)
            parts: tuple[tuple[TraitType, Solved], ...] = ()
            instance = None
            if isinstance(request, TraitRequest):
                parts, instance = goal_parts(request.solved, table)
            for site in sites:
                self.use(module, site.instance.decl_node_id, dict(site.type_args), caller, givens)
                parts += tuple(part for part in site.context if takes_evidence(part[0], table))
            if isinstance(request, TraitRequest | ReadingRequest):
                for part in parts:
                    self.visit(module, Recorded(TraitRequest(*part), givens, caller))
                if instance is not None:
                    decl = instance.instance.decl_node_id
                    self.use(module, decl, dict(instance.type_args), caller, givens)


def _component_uses(
    request: Request, table: TypeTable, givens: Givens
) -> tuple[Sequence[InstanceUse], Collection[ImpliedEv]]:
    """What the values within *request*'s type ask of its caller: the instance uses they
    reach, whose evidence it builds, and the hidden entries they read; those of a ``Parse``
    value's reading or a derived ``Show``'s plan.
    """
    if isinstance(request, TermRequest):
        return (), ()
    if isinstance(request, ReadingRequest):
        # Only type variables give the caller needs.
        return reading_sites(request, table, givens) if type_var_leaves(request.type) else ((), ())
    typ = request.goal.type_args[0]
    if request.solved.given is not None or not type_var_leaves(typ):
        return (), ()
    kind = table.builtin_trait_kind(request.goal)
    if kind is BuiltinTrait.PARSE:
        return reading_sites(request, table, givens)
    if kind is not BuiltinTrait.SHOW or request.solved.instance is not None:
        return (), ()
    return (show_sites(typ, table) if analyze_show(typ, table).custom else ()), ()


def complete_implied(
    modules: Sequence[ImpliedModule], constraints: dict[int, tuple[ImpliedEv, ...]]
) -> None:
    """Infer the hidden entries of *modules*' nodes.

    *constraints* maps every declaration with final hidden entries to them; the entries of
    *modules*' nodes are added to it.
    """
    nodes = {decl: node for module in modules for decl, node in module.need_nodes.items()}
    for decl in nodes:
        constraints.pop(decl, None)
    fixpoint = _Fixpoint(nodes, constraints)
    for module in modules:
        for slots in module.goal_sites.values():
            for entry in slots.values():
                if isinstance(entry, Recorded):
                    fixpoint.visit(module, entry)
        for use in module.generic_uses.values():
            fixpoint.use(module, use.callee, use.type_args, use.caller, use.givens)
    fixpoint.run()
    for decl, node in nodes.items():
        if node.needs:
            constraints[decl] = implied_order(node.needs, node.type_params)


class UnbuiltOccurrence(Exception):
    """The occurrence *node_id* has no evidence, for *error*."""

    def __init__(self, node_id: int, error: UnboundedShow | UnreadableType) -> None:
        super().__init__(node_id, error)
        self.node_id = node_id
        self.error = error


@contextmanager
def _at(node_id: int) -> Iterator[None]:
    try:
        yield
    except (UnboundedShow, UnreadableType) as error:
        raise UnbuiltOccurrence(node_id, error) from error


def build_evidence(
    module: ImpliedModule, constraints: Mapping[int, tuple[ImpliedEv, ...]]
) -> dict[int, tuple[EvidenceTerm, ...]]:
    """Return the evidence of *module*'s occurrences: written entries, then hidden ones,
    then what a ``Parse`` value built there reads.

    *constraints* holds the hidden entries of the declarations used. Raises
    :class:`UnbuiltOccurrence` where showing a type has no finite plan, or reading one is
    impossible.
    """
    builder = EvidenceBuilder(module.type_table, constraints)

    evidence: dict[int, tuple[EvidenceTerm, ...]] = {}
    readings: dict[int, EvidenceTerm] = {}
    for node_id, slots in module.goal_sites.items():
        built: list[EvidenceTerm] = []
        for slot in sorted(slots):
            entry = slots[slot]
            if isinstance(entry, ExplicitEv):
                built.append(entry)
                continue
            with _at(node_id):
                try:
                    term = builder.build(entry.request, entry.givens)
                except (UnboundedShow, UnreadableType):
                    if entry.optional:
                        continue
                    raise
            if isinstance(entry.request, ReadingRequest):
                readings[node_id] = term
            elif not entry.rendering or renders_custom(term):
                built.append(term)
        if built:
            evidence[node_id] = tuple(built)
    for node_id, use in module.generic_uses.items():
        with _at(node_id):
            hidden = tuple(
                _hidden_entry(builder, need, use) for need in constraints.get(use.callee, ())
            )
        if hidden:
            evidence[node_id] = (*evidence.get(node_id, ()), *hidden)
    for node_id, reading in readings.items():
        evidence[node_id] = (*evidence.get(node_id, ()), reading)
    return evidence


def _hidden_entry(builder: EvidenceBuilder, need: ImpliedEv, use: GenericUse) -> EvidenceTerm:
    """Return the evidence of the hidden entry *need* at *use*.

    Raises :class:`UnreadableType`, naming the need where a ``Parse`` goal fails.
    """
    try:
        request = implied_request(need, use.type_args, builder.table, use.givens)
        return builder.build(request, use.givens)
    except UnreadableType as error:
        component = error.component
        unmet = (
            UnmetNeed(component.goal, component.failure, need.type_var)
            if isinstance(component, UnmetComponent)
            else component
        )
        raise UnreadableType(unmet) from error


def build_host_evidence(
    module: ImpliedModule, constraints: Mapping[int, tuple[ImpliedEv, ...]]
) -> dict[int, HostEvidenceTerms]:
    """Return what the host reads *module*'s parameters with.

    Raises :class:`UnbuiltOccurrence` as :func:`build_evidence` does.
    """
    builder = EvidenceBuilder(module.type_table, constraints)

    def term(wanted: HostRequest | None) -> HostTerm | None:
        if wanted is None:
            return None
        built = builder.build(wanted.request, NO_GIVENS)
        return HostTerm(built, wanted.wraps) if reads_by_parts(built) else None

    evidence: dict[int, HostEvidenceTerms] = {}
    for node_id, site in module.host_sites.items():
        with _at(node_id):
            terms = HostEvidenceTerms(
                parse=term(site.parse),
                complete=term(site.complete),
                payload_parse=term(site.payload_parse),
            )
        if terms.entries():
            evidence[node_id] = terms
    return evidence
