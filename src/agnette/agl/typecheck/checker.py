"""Type-checking pass for AgL.

``_Checker`` performs a bidirectional type pass over one module's
``ModuleResolution`` and produces a ``CheckedModule``; ``check_program`` drives one
``_Checker`` per module of a whole program (see ``typecheck/program.py``).

Rules implemented
-----------------
1.  Type declaration validation: duplicate names, unknown referenced types,
    uninhabitable recursive records/enums, alias cycles, and built-in-name shadowing.
2.  Function declarations: parameter/return types resolved; ordering enforced
    (required before defaulted); FunctionSignature registered.
3.  Binding type inference: ``let name: T = e`` and ``var name: T = e`` check
    ``e`` against ``T``; untyped initializers infer from the expression.
    - Other untyped initializers infer from the literal/expression.
4.  ``name := e`` — expected type is the binding's declared type.
5.  ``print(expr)`` — accepts any value and yields ``unit``.
6.  ``render(expr, pretty:, quote-strings:)`` — accepts any value and yields ``text``.
7.  ``ask(prompt, ...)`` — default-session call with codec; ``Agent::ask`` selects a receiver.
8.  ``exec(cmd, ...)`` — shell call with codec; ``shell(cmd, ...)`` yields ``ShellResult``.
9.  Declared-name calls — checked against the full ``FunctionSignature``.
10. Value calls — checked against the ``FunctionType``; named args disallowed.
11. Lambdas — inferred or annotated return type.
12. Block typing — the final item is the block's value; every non-final bare
    expression must be assignable to ``unit`` (binders and declarations are exempt).
13. ``if`` with no ``else`` yields ``unit``; with ``else`` branches must unify.
14. ``case`` — validates subject, pattern, and branch types.
15. ``loop`` — yields ``unit``; its body must be assignable to ``unit``;
    until/while conditions must be bool; bound must be int.
16. ``try/catch`` — body and handler types must unify.
17. ``raise``/``return`` — yield ``BottomType`` (bottom, assignable to any target).
18. Assignability: ``int`` widens to ``decimal``; ``json``
    accepts any JSON-shaped value.  Bottom type is assignable to any target.
19. Duplicate constructor argument names, duplicate dict keys, and constructor
    well-formedness checks.

The checker raises ``AglTypeError`` on the first error (first-error abort).
"""

from __future__ import annotations

from collections.abc import (
    Callable,
    Collection,
    Container,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from functools import partial
from typing import Final, Literal, Protocol, assert_never, cast
from weakref import proxy

from agnette.agl.attributes import CASES_ATTRIBUTE
from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.diagnostics import (
    AglError,
    Diagnostic,
    dollar_spacing_hint,
    name_hint,
    static_root_message,
    wrong_type_argument_count,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.static_keys import FunctionParamKey, HostParamKey
from agnette.agl.modules.ids import (
    ENTRY_ID,
    STD_ENV_ID,
    ModuleId,
    Reader,
    is_std_config_root,
    site_spellings,
    spell_declaration,
)
from agnette.agl.scope.symbols import (
    BUILTIN_CALL_DISPLAY_NAMES,
    BUILTIN_CALL_NAMES,
    Ambiguity,
    BinderKind,
    BindingRef,
    BuiltinKind,
    BuiltinStaticKind,
    ConstructorRef,
    DeclarationKey,
    ModuleResolution,
    PatternSlot,
    builtin_call_kind,
    builtin_type_static_kind,
    duplicate_binder_message,
    immutable_assignment_message,
)
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.evidence import (
    EvidenceBuilder,
    EvidenceTerm,
    ExplicitEv,
    HostEvidenceTerms,
    ImpliedEv,
    ReadingRequest,
    Request,
    TermRequest,
    TraitRequest,
    UnboundedComponent,
    UnmetComponent,
    UnmetNeed,
    Unreadable,
    UnreadableType,
    implied_order,
    member_implied,
    reads_by_parts,
    source_names_evidence,
    takes_evidence,
)
from agnette.agl.semantics.show_plans import UnboundedShow, analyze_show
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    Applicability,
    ConstraintSpec,
    Givens,
    GoalFailure,
    Solved,
    Unsolved,
    builtin_goal_obstacle,
    find_trait_member,
    fixing_type_vars,
    givens_of,
    goal_may_hold,
    owning_enum_widenings,
    solve_goal,
    trait_applicability,
)
from agnette.agl.semantics.type_table import (
    OPTION_TYPE_DEF,
    DeclId,
    InstanceDef,
    MethodDef,
    TypeDef,
    TypeTable,
    as_cast_classification,
    cast_classification,
    comparable_shape,
    decode_source_of,
    has_widening_sources,
    is_assignable_in,
    is_extern_keyable,
    json_cast_hint,
    no_builtin_given,
    qualified_decl_name,
    satisfies,
)
from agnette.agl.semantics.types import (
    BUILTIN_ALIAS_TYPES,
    BUILTIN_PRELUDE_TYPES,
    DURATION_TYPE_NAME,
    OPTION_TEXT_TYPE,
    ArrayType,
    BoolType,
    BottomType,
    CastKind,
    CastSpec,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeTemplate,
    TypeVarType,
    UnitType,
    child_pairs,
    contains_inference_var,
    contains_type_var,
    convertible,
    expand_aliases,
    free_type_vars,
    fresh_type_var,
    is_standard_option_enum,
    is_standard_optional_enum,
    iter_distinct_types,
    iter_type,
    join_aliases,
    match_nominal_owner_template,
    same_identity,
    spell_nominal,
    standard_option_type,
    substitute,
    transform_type,
    with_aliases,
)
from agnette.agl.syntax.module_constants import constant_key, var_not_constant
from agnette.agl.syntax.nodes import (
    ArrayLit,
    AsPattern,
    AssignStmt,
    BinaryOp,
    BinOp,
    Block,
    BoolLit,
    Break,
    BuiltinVarDecl,
    Call,
    CallArg,
    Case,
    CaseBranch,
    Cast,
    CatchClause,
    CompleteCall,
    Constraint,
    ConstructorPattern,
    Continue,
    DecimalLit,
    DictEntry,
    DictLit,
    ElseSentinel,
    EnumDef,
    EvidenceApply,
    ExceptionDef,
    ExportDecl,
    Expr,
    FieldAccess,
    FieldTarget,
    FuncDef,
    If,
    ImportDecl,
    IndexAccess,
    IndexTarget,
    InfixDecl,
    InstanceDeclaration,
    InstanceValueDef,
    InterpSegment,
    IntLit,
    IsTest,
    Item,
    Lambda,
    LetDecl,
    LiteralPattern,
    Loop,
    NameTarget,
    NullLit,
    OperatorRef,
    Param,
    Pattern,
    Placeholder,
    Program,
    QualifierChain,
    Raise,
    RecordDef,
    RecordUpdate,
    Return,
    ScopeRegion,
    StringLit,
    Template,
    TraitDef,
    Try,
    TypeApply,
    TypeNamespaceDeclaration,
    UnaryNeg,
    UnaryNot,
    UnitLit,
    UseDecl,
    VarDecl,
    VariantDef,
    VarPattern,
    VarRef,
    WildcardPattern,
    declares_source_entry,
    result_positions,
    scope_names,
    static_items,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import (
    TypeExpr,
    render_qualified_name,
    render_qualifier_path,
)
from agnette.agl.syntax.visitor import node_id_of, walk
from agnette.agl.typecheck.arguments import bind_call_args, bind_constructor_args, bind_pattern_args
from agnette.agl.typecheck.builder import _TypeBuilder, reject_builtin_type_name
from agnette.agl.typecheck.builtin_contracts import (
    expected_signature,
    rerooted_signature,
    signature_matches,
)
from agnette.agl.typecheck.builtins import (
    BuiltinCallChecker,
    PendingBuiltinObligation,
)
from agnette.agl.typecheck.constant_bindings import (
    ModuleConstantBindings,
    require_acyclic_initialization,
)
from agnette.agl.typecheck.constructors import (
    ConstructorChecker,
    applied_owner_member,
    applies_owner,
    constructed_template,
    constructor_signature_of,
    constructor_signature_of_nominal,
    selected_constructor_signature,
)
from agnette.agl.typecheck.env import (
    AglTypeError,
    ArgumentBindings,
    CheckedModule,
    ConstructorSignature,
    FunctionSignature,
    MemberScheme,
    ParamSpec,
    PartialCalleeKind,
    PartialCallSpec,
    TypeEnvironment,
    dereference_slot_binding,
    dereference_slot_constructor_ref,
    seal_checked_module,
)
from agnette.agl.typecheck.function_inference import (
    BuiltinResolvedReceiver,
    CandidateBody,
    CandidateSession,
    FunctionSignatureRecord,
    NominalResolvedReceiver,
    ResolvedReceiver,
    non_uniform_recursion_error,
    register_method_header,
    resolve_function_header,
    validate_required_after_defaulted,
)
from agnette.agl.typecheck.implied import (
    GenericUse,
    HostRequest,
    HostSite,
    NeedNode,
    Recorded,
    UnbuiltOccurrence,
    build_evidence,
    build_host_evidence,
    complete_implied,
)
from agnette.agl.typecheck.inference import (
    ConstraintRole,
    InferenceEngine,
    InferenceError,
)
from agnette.agl.typecheck.instance_members import instance_member_signatures
from agnette.agl.typecheck.instances import head_home, prepare_module_instances
from agnette.agl.typecheck.member_evidence import initialization_bindings
from agnette.agl.typecheck.references import compute_references
from agnette.agl.typecheck.shell_holes import check_command_holes
from agnette.agl.typecheck.trait_members import (
    method_call_signature,
    prepare_module_trait_members,
    trait_constructor_signature,
    trait_member_method,
    trait_receiver_method,
)
from agnette.agl.value_syntax.lexical import quote_text, scalar_text
from agnette.agl.zones import NAME_ADDRESSABLE_ZONES, ParamZone
from agnette.util.text import counted, one_of

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Built-in function names that user-defined defs may not shadow. Derived from
# the single source of truth in ``scope.symbols`` so the two never drift.
_BUILTIN_FUNC_NAMES: frozenset[str] = frozenset(BUILTIN_CALL_NAMES)

_BuiltinMethodReceiver = NominalId

_AGENT_PRELUDE_TYPE = cast(EnumType, BUILTIN_PRELUDE_TYPES["Agent"])
_SESSION_PRELUDE_TYPE = cast(RecordType, BUILTIN_PRELUDE_TYPES["Session"])


class _BuiltinMethodChecker(Protocol):
    """Shared call shape for a receiver-directed built-in method checker."""

    def __call__(
        self,
        node: Call,
        *,
        expected: Type | None,
        receiver_type: Type,
        signature: FunctionSignature,
    ) -> Type: ...


def _family_admissible(*allowed: type[Type]) -> Callable[[tuple[Type, ...]], bool]:
    """Admit operands that are in *allowed*, bottom, or still partly unresolved."""

    def admissible(operands: tuple[Type, ...]) -> bool:
        return all(
            contains_inference_var(typ) or isinstance(typ, (*allowed, BottomType))
            for typ in operands
        )

    return admissible


_BOOL_OPERANDS = _family_admissible(BoolType)
_ORDERED_OPERANDS = _family_admissible(IntType, DecimalType, TextType)
_NUMERIC_OPERANDS = _family_admissible(IntType, DecimalType)


def _bare_head(operands: tuple[Type, ...]) -> bool:
    """Whether the one judged type is a bare unresolved variable.

    A judgment that reads only a head (a value call, a pattern) may defer only while the
    head is such a variable: a known head decides it, whatever its parts.
    """
    return isinstance(operands[0], InferenceVarType)


def _builtin_method_receiver_key(receiver_type: RecordType | EnumType) -> _BuiltinMethodReceiver:
    """Return the nominal identity that directs a receiver's host-method dispatch."""
    return NominalId(receiver_type.decl_id)


def _declaration_name(declaration: MethodDef | InstanceDef, reader: Reader) -> str:
    """Spell a method or instance declaration as *reader* would write it.

    An unnamed instance is spelled as written (``display_name``).
    """
    if isinstance(declaration, InstanceDef) and not declaration.is_named:
        return declaration.display_name
    return spell_declaration(
        declaration.module_id, (*declaration.scope_path, declaration.name), reader=reader
    )


def _declaration_names(declarations: Iterable[MethodDef | InstanceDef], reader: Reader) -> str:
    """List *declarations*, each quoted and spelled as *reader* would write it."""
    return ", ".join(f"'{_declaration_name(declaration, reader)}'" for declaration in declarations)


def _instance_match_names(unsolved: Unsolved, reader: Reader) -> str:
    """List the matching instances, showing competing substitutions of the same head."""
    matches: dict[InstanceDef, list[dict[str, Type]]] = {}
    for instance, bindings in unsolved.instance_matches:
        matches.setdefault(instance, []).append(bindings)
    names = []
    for instance, choices in matches.items():
        name = f"'{_declaration_name(instance, reader)}'"
        if len(choices) > 1:
            substitutions = [
                ", ".join(f"{param} = {choice[param]!r}" for param in instance.type_params)
                for choice in choices
            ]
            name += " with " + " or ".join(f"[{choice}]" for choice in substitutions)
        names.append(name)
    return ", ".join(names)


def _owning_trait(method: MethodDef) -> DeclId:
    """The identity of the trait whose method *method* is."""
    assert method.trait_owner is not None
    return method.trait_owner


def _no_type_var_members(obj_type: TypeVarType, members: str, span: SourceSpan) -> AglTypeError:
    """Return the diagnostic for selecting *members* from a bare type variable.

    Nothing is selected from a type variable at the own level or the trait level: a trait
    constraint supplies evidence, not members. *members* names only what the attempted
    operation would have selected.
    """
    return AglTypeError(
        f"A value of type variable '{obj_type.name}' has no {members}.",
        span=span,
    )


def _not_permitted_on_type_var(what: str, typ: TypeVarType, span: SourceSpan) -> AglTypeError:
    """Return the diagnostic for the operation *what* applied to a bare type variable."""
    return AglTypeError(
        f"{what} is not permitted on a value of type variable '{typ.name}'.", span=span
    )


def _pattern_outside_owner(
    name: str, owner: RecordType, span: SourceSpan, *, reader: Reader
) -> AglTypeError:
    """Return the diagnostic for a constructor pattern *name* that constructs no *owner*."""
    return AglTypeError(
        f"Constructor pattern '{name}' cannot match a value of type '{owner!r}'; "
        f"only '{_spell_declared(owner, reader)}' matches it.",
        span=span,
    )


def _unmatchable_scrutinee(name: str, scrutinee: Type, span: SourceSpan) -> AglTypeError:
    """Return the diagnostic for a constructor pattern *name* on a value no constructor builds."""
    return AglTypeError(
        f"Cannot match constructor pattern '{name}' against '{scrutinee!r}', "
        "which is neither a record nor an enum type.",
        span=span,
    )


def _type_argument_mismatch(
    spelled: str,
    selected: RecordType | EnumType,
    actual: RecordType | EnumType,
    span: SourceSpan,
) -> AglTypeError:
    """Return the diagnostic for a spelling selecting the matched declaration at other arguments."""
    return AglTypeError(
        f"Type argument mismatch: '{spelled}' selects '{selected!r}', "
        f"but the value has type '{actual!r}'.",
        span=span,
    )


def _type_argument_count_error(
    name: str, expected: int, given: int, span: SourceSpan
) -> AglTypeError:
    """Return the diagnostic for *given* explicit type arguments where *name* takes *expected*."""
    if not expected:
        return AglTypeError(
            f"'{name}' is not generic and does not accept type arguments.", span=span
        )
    return AglTypeError(wrong_type_argument_count(f"'{name}'", expected, given) + ".", span=span)


def _empty_literal_mismatch(expected: Type | None, kind: str, span: SourceSpan) -> AglTypeError:
    """Return the diagnostic for an empty *kind* literal where *expected* is no such container."""
    return AglTypeError(
        f"Type mismatch: expected '{expected!r}', got an empty {kind} literal.", span=span
    )


def _is_empty_literal(expr: Expr) -> bool:
    """Whether *expr* is ``[]`` or ``{}``."""
    return (isinstance(expr, ArrayLit) and not expr.elements) or (
        isinstance(expr, DictLit) and not expr.entries
    )


class EnumOwnerMismatchError(AglTypeError):
    """A qualifier naming an enum other than the one the value has.

    ``resolved`` and ``actual`` spell the enum the qualifier selects and the
    value's enum as the module would write them.
    """

    def __init__(self, owner: str, resolved: str, actual: str, *, span: SourceSpan) -> None:
        super().__init__(
            f"Qualifier '{owner}' resolves to enum '{resolved}', "
            f"but the value has enum type '{actual}'.",
            span=span,
        )
        self.resolved = resolved
        self.actual = actual


def _enum_owner_mismatch(
    owner: str, resolved: EnumType, actual: EnumType, span: SourceSpan, *, reader: Reader
) -> AglTypeError:
    """Return the diagnostic for a qualifier naming an enum other than the matched one.

    Both enums are spelled as *reader* would write them.
    """
    if resolved.decl_id == actual.decl_id:
        return _type_argument_mismatch(owner, resolved, actual, span)
    return EnumOwnerMismatchError(
        owner, _spell_declared(resolved, reader), _spell_declared(actual, reader), span=span
    )


def _spell_declared(typ: RecordType | EnumType, reader: Reader) -> str:
    """Spell *typ*'s declaration, without type arguments, as *reader* would write it."""
    return spell_nominal(typ.module_id, typ.scope_path, typ.name, typ.decl_id, reader=reader)


def _value_type_arguments_error(value: Expr, given: int, span: SourceSpan) -> AglTypeError:
    """The rejection of *given* type arguments to *value*, which names no generic declaration."""
    name, _ids = _evidence_occurrence(value)
    if name:
        return _type_argument_count_error(name, 0, given, span)
    return AglTypeError(
        "Only a function, method or constructor name takes explicit type arguments.", span=span
    )


def _called_value(callee: Expr) -> str:
    """Name the function value a call calls, to begin a message."""
    name, _ids = _evidence_occurrence(callee)
    return f"Function value '{name}'" if name else "The called function value"


def _evidence_occurrence(callee: Expr) -> tuple[str, tuple[int, ...]]:
    """Return the name of *callee* and the nodes at which its goals may be registered.

    A callee's constraint block is registered at the callee itself, or at the expression
    a type application wraps. Only a name or a field selection has a constraint block:
    any other expression (a call result, say) offers no node and no name, so explicit
    evidence written after it is rejected.
    """
    ids = [callee.node_id]
    while isinstance(callee, TypeApply):
        callee = callee.expr
        ids.append(callee.node_id)
    match callee:
        case VarRef(name=name):
            return name, tuple(ids)
        case FieldAccess(field=name):
            return name, tuple(ids)
        case _:
            return "", ()


def _constraint_hint(entries: Iterable[str]) -> str:
    """The clause advising to add *entries* to the enclosing declaration's constraint block."""
    names = ", ".join(sorted(set(entries)))
    return f"Add '{{{names}}}' to the enclosing declaration's constraint block"


type _SiteTypeSpeller = Callable[[Iterable[Type]], dict[int, str] | None]
"""Spells the nominals and traits of types as the site of a diagnostic writes them, if it can."""


def _same_shape(types: Sequence[Type]) -> bool:
    """Whether *types* differ only in unsolved parts, so that no widening joins them."""
    pending = [types]
    while pending:
        solid = [typ for typ in pending.pop() if not isinstance(typ, InferenceVarType)]
        children: list[tuple[Type, ...]] = []
        for typ in solid:
            pairs = child_pairs(solid[0], typ)
            if pairs is None:
                return False
            children.append(tuple(child for _, child in pairs))
        arity = len(children[0]) if children else 0
        pending.extend([parts[index] for parts in children] for index in range(arity))
    return True


def _written_at_site(
    types: Sequence[Type], table: TypeTable, spell_types: _SiteTypeSpeller
) -> list[str] | None:
    """Spell each of *types* as the site writes it, for a suggestion to paste there.

    ``None`` when the site cannot write one: a part is unknown, superseded or unnameable there.
    """
    spelled = spell_types(types)
    if spelled is None or not all(table.is_nameable(typ) for typ in types):
        return None
    with site_spellings(spelled.get):
        return [repr(typ) for typ in types]


def _literal_spelling(expr: Expr) -> str:
    """*expr* as source writes it, space-led, when it is a scalar literal; else nothing."""
    match expr:
        case StringLit(value=value):
            return f" {quote_text(value)}"
        case DecimalLit(value=value):
            return f" {format(value, 'f')}"
        case IntLit(value=value) | BoolLit(value=value):
            return f" {scalar_text(value)}"
        case _:
            return ""


_NOT_KNOWN_YET = "is not known yet; annotate, or use '::[…]'."
_RECEIVER_NOT_KNOWN_YET = "is not known yet; annotate the receiver."


def _builtin_goal_detail(
    failed: TraitType, failure: GoalFailure, table: TypeTable, givens: Givens
) -> str:
    """Why the builtin-trait goal *failed* has no solution, and how the givens could provide it."""
    unknown = failure is GoalFailure.UNKNOWN
    detail = f"but a type in it {_NOT_KNOWN_YET}" if unknown else "which does not hold."
    hints = [f"{failed.name}[{name}]" for name in fixing_type_vars(failed, table, givens)]
    if not unknown and (obstacle := builtin_goal_obstacle(failed, table, givens)) is not None:
        detail = f"{detail[:-1]}: {obstacle.clause}."
        hints.extend(f"{trait.value}[{name}]" for trait, name in obstacle.missing)
    return f"{detail} {_constraint_hint(hints)}." if hints else detail


def _parse_constraint_hint(failed: TraitType, missing: Sequence[tuple[BuiltinTrait, str]]) -> str:
    """The clause advising the constraints under which the ``Parse`` goal *failed* holds.

    *missing* are those deriving it takes; a bare type variable may have ``Parse`` itself.
    """
    block = _constraint_hint(f"{trait.value}[{name}]" for trait, name in missing)
    if isinstance(failed.type_args[0], TypeVarType):
        return f"{block} (or '{{{failed.name}[{failed.type_args[0].name}]}}')"
    return block


class _GoalSite(Enum):
    """Where a user trait's goal arises.

    ``CAST`` is a cast and ``RENDER`` a rendering. ``READING`` marks no goal to solve: the
    type a ``Parse`` value made there reads.
    """

    CALL = auto()
    HOLE = auto()
    INSTANCE = auto()
    CAST = auto()
    RENDER = auto()
    READING = auto()

    @property
    def repair(self) -> str | None:
        """How the goal's evidence is given by hand here, ``None`` where it cannot be."""
        return _HAND_EVIDENCE.get(self)


_HAND_EVIDENCE: Final = {
    _GoalSite.CALL: "pass it with '::{…}'",
    _GoalSite.HOLE: "replace '_' with an explicit entry",
    _GoalSite.INSTANCE: "write the instance as an 'instance def' and pass it with '::{…}'",
}


def _goal_failure_message(
    goal: TraitType,
    unsolved: Unsolved,
    subject: str,
    table: TypeTable,
    givens: Givens,
    *,
    site: _GoalSite,
    reader: Reader,
    callee: _GoalCallee | None,
    spell_types: _SiteTypeSpeller,
    within: Container[ModuleId] | None,
) -> str:
    """Describe why *goal* has no solution at the operation named *subject*.

    *unsolved* is about the goal that failed: *goal* itself, or a context goal of the
    instances in ``unsolved.via``, which the message then names. A builtin trait's goal
    is repaired by constraining the checked declaration's own type parameters. A user
    trait's goal can also be repaired by explicit evidence, given as *site* allows. It is
    solved by a constraint or an instance; an instance block's supertrait has no
    enclosing constraint to add, so a missing one is repaired by declaring its instance.
    """
    failure = unsolved.failure
    failed = unsolved.goal
    needs = f"{subject} needs '{goal!r}'"
    if unsolved.via:
        needs += f", through '{_declaration_name(unsolved.via[-1], reader)}'"
        needs += f" which needs '{failed!r}'"
    kind = table.builtin_trait_kind(failed)
    if kind is not None and not kind.accepts_instances:
        return f"{needs}, {_builtin_goal_detail(failed, failure, table, givens)}"
    repair = site.repair
    also = f"; {repair}" if repair else ""
    if failure is GoalFailure.AMBIGUOUS:
        constraints = ", ".join(f"'{trait!r}'" for trait in unsolved.constraints)
        if unsolved.instance_matches:
            names = _instance_match_names(unsolved, reader)
            if constraints:
                matching = f"instances and constraints match: {names}, {constraints}"
            elif len(unsolved.candidates) == 1:
                matching = f"one instance matches with competing substitutions: {names}"
            else:
                matching = f"several instances match: {names}"
            return f"{needs}, which is ambiguous: {matching}{also}."
        if len(set(unsolved.constraints)) > 1:
            return f"{needs}, which is ambiguous: several constraints match: {constraints}."
        return f"{needs}, which the givens provide along several supertrait paths{also}."
    detail = f"but no instance matches '{failed!r}'"
    missing: tuple[tuple[BuiltinTrait, str], ...] = ()
    # ``Parse`` is derived from ``Decodable``, so what keeps the type from that says more.
    if kind is BuiltinTrait.PARSE and (obstacle := builtin_goal_obstacle(failed, table, givens)):
        missing = obstacle.missing
        if not missing and not free_type_vars(failed):
            detail = f"{detail}, and {obstacle.clause}"
    if site is _GoalSite.INSTANCE:
        return f"{needs}, {detail}; declare an instance of it."
    widening = _enum_widening_hint(goal, callee, table, givens, spell_types, within)
    if free_type_vars(failed):
        written = _written_at_site((failed,), table, spell_types)
        hint = (
            _constraint_hint(written)
            if written
            else "Add it to the enclosing declaration's constraint block"
        )
        if missing:
            hint = _parse_constraint_hint(failed, missing)
        alternative = f", or {repair}" if repair else ""
        return f"{needs}, {detail}. {hint}{alternative}.{widening}"
    own = any(
        (home := head_home(part, table)) is not None and not home.is_standard_library
        for part in (failed, *failed.type_args)
    )
    ways = " or ".join(way for way in (own and "declare an instance of it", repair) if way)
    return f"{needs}, {detail}{f'; {ways}' if ways else ''}.{widening}"


def _enum_widening_hint(
    goal: TraitType,
    callee: _GoalCallee | None,
    table: TypeTable,
    givens: Givens,
    spell_types: _SiteTypeSpeller,
    within: Container[ModuleId] | None,
) -> str:
    """Advise instantiating the callee at the enum of a member record the failed *goal* holds for.

    Empty unless an owning enum of one of the goal's member records solves the goal
    (:func:`~agnette.agl.semantics.traits.owning_enum_widenings`) at an argument that is
    directly one of the callee's type parameters. The advice is the complete explicit list
    ``callee::[…]`` when every other type argument is known and nameable, else a description.
    """
    widenings = owning_enum_widenings(goal, table, givens, within) if callee else ()
    if callee is None or not widenings:
        return ""
    index, member, enum = widenings[0]
    parameter = callee.declared.type_args[index]
    if not (isinstance(parameter, TypeVarType) and parameter.name in dict(callee.bindings)):
        return ""
    advice = f"instantiate '{parameter.name}' at '{enum!r}'"
    types = tuple(enum if name == parameter.name else arg for name, arg in callee.bindings)
    written = _written_at_site(types, table, spell_types)
    if written is not None:
        arguments = ", ".join(written)
        advice = f"pass the enum explicitly, e.g. '{callee.spelling}::[{arguments}]'"
    return f" '{member!r}' is a member of '{enum!r}', for which the goal holds: {advice}."


@dataclass(frozen=True, slots=True)
class _GoalCallee:
    """The function whose type arguments, written ``spelling::[…]``, a trait goal constrains.

    ``bindings`` are its type parameters in order with their arguments so far; ``declared`` is
    the goal as its constraint block states it, over those parameters.
    """

    spelling: str
    bindings: tuple[tuple[str, Type], ...]
    declared: TraitType

    def zonked(self, engine: InferenceEngine) -> _GoalCallee:
        """Return this callee with the arguments the engine has solved by now."""
        return replace(
            self, bindings=tuple((name, engine.zonk(argument)) for name, argument in self.bindings)
        )


@dataclass(frozen=True, slots=True)
class _SelectedBuiltinMethod:
    """A host method selected by member access.

    ``Session`` methods dispatch by the receiver's nominal id; ``Agent``'s
    ``ask``/``ask-request`` dispatch by name alone, reaching every member
    alike. Other source-declared host methods bind their registered
    signature before lowering reuses the underlying builtin with the
    receiver as its value argument. ``receiver_type`` is the selected
    method's own owner, widened to the owning enum when the method is the
    enum's.
    """

    name: str
    receiver_type: Type
    method: MethodDef


@dataclass(frozen=True, slots=True)
class _SelectedMethod:
    """A source-declared method selected by member access.

    ``widening`` is the owning enum, with its captured parameters' bindings, that a member
    record receiver widens to when the method is the enum's own or one of a trait
    that applies to the enum; ``None`` leaves the receiver as it is. ``definite`` is false
    when a trait method's trait applies only once an unknown in the receiver is fixed.
    """

    method: MethodDef
    widening: tuple[TypeDef, Mapping[str, Type]] | None = None
    definite: bool = True


def _receiver_enum_id(method: MethodDef) -> DeclId | None:
    """Return the enum *method* is declared on, if its receiver is an enum."""
    receiver = method.signature.params[0]
    return receiver.decl_id if isinstance(receiver, EnumType) else None


def _widening_enum_id(selected: _SelectedMethod) -> DeclId | None:
    """Return the owning enum *selected* widens a member receiver to, if any."""
    return None if selected.widening is None else selected.widening[0].decl_node_id


@dataclass(frozen=True, slots=True)
class _SlottedGoal:
    """A trait goal with the slot its evidence takes among its occurrence's evidence slots.

    ``callee`` is the function whose type arguments the goal constrains, when they can be
    given explicitly (``callee::[…]``).
    """

    goal: TraitType
    slot: int
    site: _GoalSite = _GoalSite.CALL
    callee: _GoalCallee | None = None
    #: Whether the goal's evidence is recorded; else it is solved for diagnostics only.
    record: bool = True
    #: Whether the evidence is left out where it cannot be built.
    optional: bool = False

    def zonked(self, engine: InferenceEngine) -> _SlottedGoal:
        """Return this goal with the arguments the engine has solved by now."""
        callee = None if self.callee is None else self.callee.zonked(engine)
        return replace(self, goal=engine.zonk(self.goal), callee=callee)


@dataclass(slots=True)
class _ExplicitEvidence:
    """The ``::{…}`` entries of one callee occurrence.

    ``handled`` is set when the constraint block registers or member selection defers
    to the definitive pass. Otherwise the callee has no constraints.
    """

    entries: tuple[Expr | None, ...]
    span: SourceSpan
    handled: bool = False


@dataclass(frozen=True, slots=True)
class PendingTraitObligation:
    """Trait goals awaiting region finalization.

    Every instantiation site (inferred call, explicit ``::[T]``, method
    receiver, first-class value, partial application, bound method value) and
    every builtin operation needing ``Eq``/``Hashable`` (``==``, ``in``,
    literal patterns, dict keys) registers its goals through
    :meth:`_Checker._register_trait_goals`, which solves each goal at once when it
    and its givens are resolved and queues the others; those are solved against
    their final zonked arguments and givens once the region resolves everything.
    ``givens`` is the caller's constraint environment at the site: a caller's
    own type variable satisfies a goal only if the caller declares it too.
    ``node_id`` is the occurrence node that registered the goals and
    ``provenance`` the inferred-return declarations behind the operands, which
    frame a failure as at any other operand-consuming site.
    """

    goals: tuple[_SlottedGoal, ...]
    givens: Givens
    node_id: int
    span: SourceSpan
    subject: str
    provenance: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class _PendingCaseSubject:
    subject_type: InferenceVarType
    span: SourceSpan


@dataclass(frozen=True, slots=True)
class _PendingCommand:
    """A shell command whose holes are checked once their types are final."""

    command: Expr


_PendingFinalization = (
    PendingBuiltinObligation | PendingTraitObligation | _PendingCaseSubject | _PendingCommand
)


@dataclass(slots=True)
class _InferenceRegion:
    """Provisional checker state owned by one independently checked expression."""

    engine: InferenceEngine
    node_types: dict[int, Type]
    function_call_param_types: dict[int, tuple[Type, ...]]
    finalization_obligations: list[_PendingFinalization]
    added_side_table_keys: dict[str, set[int]] = field(default_factory=dict)
    warnings_start: int = 0
    builtin_defaults: list[tuple[InferenceVarType, SourceSpan, str]] = field(default_factory=list)
    operator_values: list[tuple[OperatorRef, FunctionType]] = field(default_factory=list)
    generic_uses: list[GenericUse] = field(default_factory=list)
    binding_types: dict[int, Type] = field(default_factory=dict)
    """Pattern binders typed with solver-owned parts, published zonked at region close."""


class _CandidateEvidenceError(AglTypeError):
    """An incompatible common type discovered from candidate evidence.

    ``node_id`` names the literal or branching expression whose values conflict;
    ``None`` is the function's own return unification.
    """

    def __init__(
        self,
        message: str,
        *,
        span: SourceSpan | None = None,
        related: Sequence[tuple[str, SourceSpan]] = (),
        node_id: int | None = None,
    ) -> None:
        super().__init__(message, span=span, related=related)
        self.node_id = node_id


class _FramedCandidateEvidenceError(AglTypeError):
    """A candidate-return frame: an error already carrying inference guidance."""


class _InferenceConstraintError(AglTypeError):
    """A checked constraint failure with its participating solver origins.

    *expected* and *got* are the constrained types as solved when the constraint failed.
    """

    def __init__(
        self, subject: str, expected: Type, got: Type, *, original: InferenceError
    ) -> None:
        super().__init__(
            f"Type mismatch in {subject}: expected '{expected!r}', got '{got!r}'.",
            span=original.span,
            related=original.related,
        )
        self.origins = original.origins


_IndexLike = IndexAccess | IndexTarget


def _std_param(name: str, typ: Type, has_default: bool = False) -> ParamSpec:
    """Create a standard ``ParamSpec`` for an ordinary built-in parameter."""
    return ParamSpec(name=name, type=typ, kind=ParamZone.STANDARD, has_default=has_default)


def _subject_param(name: str, typ: Type) -> ParamSpec:
    """Create the required positional-only subject of a special built-in."""
    return ParamSpec(name=name, type=typ, kind=ParamZone.POSITIONAL_ONLY, has_default=False)


def _command_param(name: str) -> ParamSpec:
    """Create the positional-only shell command of a special built-in."""
    return replace(_subject_param(name, TextType()), shell_command=True)


def _option_param(name: str, typ: Type) -> ParamSpec:
    """Create a defaulted named-only option of a special built-in."""
    return ParamSpec(name=name, type=typ, kind=ParamZone.NAMED_ONLY, has_default=True)


def _self_param(receiver_type: RecordType | EnumType) -> ParamSpec:
    """Create the positional-only receiver for a builtin method."""
    return ParamSpec(
        name="self",
        type=receiver_type,
        kind=ParamZone.POSITIONAL_ONLY,
        has_default=False,
    )


def _as_builtin_method(
    signature: FunctionSignature,
    receiver_type: RecordType | EnumType,
    *,
    exclude: frozenset[str] = frozenset({"agent"}),
) -> FunctionSignature:
    """Rebind a root agent-taking signature as a receiver method.

    *exclude* drops the named root params the receiver already fixes:
    every receiver drops ``agent`` (the receiver owns it); ``Session::ask``
    also drops ``sandbox`` and ``env``, since a session's mode and
    environment are fixed at open, not chosen per ask.
    """
    return replace(
        signature,
        params=(
            _self_param(receiver_type),
            *(param for param in signature.params if param.name not in exclude),
        ),
    )


def _builtin_static_kind(
    resolved: ModuleResolution, type_table: TypeTable, module_id: ModuleId, node: FuncDef
) -> BuiltinStaticKind | None:
    """Return a static kind only when its source owner has the registered nominal identity."""
    owner_path = scope_names(node.scope_path)
    kind = builtin_type_static_kind(module_id, owner_path, node.name)
    if kind is None:
        return None
    if owner_path not in resolved.declared_type_paths:
        return None
    owner = type_table.named(module_id, owner_path[-1], owner_path[:-1])
    standard = type_table.standard_builtin_declaration("Session")
    return kind if standard is not None and owner.decl_node_id == standard.decl_node_id else None


def _session_static_signature(kind: BuiltinStaticKind) -> FunctionSignature:
    """Return the canonical signature for one registered ``Session`` static."""
    match kind:
        case BuiltinStaticKind.SESSION_OPEN:
            return FunctionSignature(
                params=(
                    _std_param("agent", BUILTIN_PRELUDE_TYPES["Agent"]),
                    _std_param(
                        "transport",
                        OPTION_TYPE_DEF.handle((BUILTIN_PRELUDE_TYPES["SessionTransport"],)),
                        has_default=True,
                    ),
                    _std_param("name", TextType(), has_default=True),
                    _std_param("sandbox", BUILTIN_PRELUDE_TYPES["AgentSandbox"], has_default=True),
                    _std_param("env", RecordType(name="Environ"), has_default=True),
                ),
                result=BUILTIN_PRELUDE_TYPES["Session"],
            )
        case BuiltinStaticKind.SESSION_DEFAULT:
            return FunctionSignature(params=(), result=BUILTIN_PRELUDE_TYPES["Session"])
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


_DECODABLE_T: tuple[ConstraintSpec, ...] = (
    ConstraintSpec(TraitType(BuiltinTrait.DECODABLE.value, (TypeVarType("T"),))),
)


def _ask_signature(name: str) -> FunctionSignature:
    """Return the root signature of ``ask`` or, for any other *name*, ``ask-request``."""
    return FunctionSignature(
        params=(
            _subject_param("prompt", TextType()),
            _option_param("agent", BUILTIN_PRELUDE_TYPES["Agent"]),
            _option_param("format", TextType()),
            _option_param("strict-json", BoolType()),
            _option_param("parse-error-retries", IntType()),
            _option_param("sandbox", BUILTIN_PRELUDE_TYPES["AgentSandbox"]),
            *((_option_param("env", RecordType(name="Environ")),) if name == "ask" else ()),
        ),
        result=TypeVarType("T") if name == "ask" else BUILTIN_PRELUDE_TYPES["AgentRequest"],
        type_params=("T",),
        constraints=_DECODABLE_T,
    )


def _shell_command_params() -> tuple[ParamSpec, ...]:
    """The parameters ``shell`` declares and ``exec`` leads with: the command and how to run it."""
    return (
        _command_param("command"),
        _option_param("env", RecordType(name="Environ")),
        _option_param("cwd", OPTION_TEXT_TYPE),
        _option_param("timeout", standard_option_type(BUILTIN_ALIAS_TYPES[DURATION_TYPE_NAME])),
        _option_param("sandbox", standard_option_type(BUILTIN_PRELUDE_TYPES["Sandbox"])),
    )


def _builtin_function_signature(
    name: str,
    *,
    is_method: bool = False,
    method_receiver: _BuiltinMethodReceiver | None = None,
    method_receiver_name: str | None = None,
    allow_stdlib_session_declaration: bool = False,
    static_kind: BuiltinStaticKind | None = None,
) -> FunctionSignature | None:
    t = TypeVarType("T")
    if static_kind is not None:
        return _session_static_signature(static_kind)
    if is_method:
        if method_receiver_name == "Agent" and name in {"ask", "ask-request"}:
            return _as_builtin_method(_ask_signature(name), _AGENT_PRELUDE_TYPE)
        if method_receiver == NominalId(_SESSION_PRELUDE_TYPE.decl_id) or (
            allow_stdlib_session_declaration and method_receiver_name == "Session"
        ):
            if name == "ask":
                return _as_builtin_method(
                    _ask_signature(name),
                    _SESSION_PRELUDE_TYPE,
                    exclude=frozenset({"agent", "sandbox", "env"}),
                )
            session_self = _self_param(_SESSION_PRELUDE_TYPE)
            return {
                "chat": FunctionSignature(
                    params=(session_self, _std_param("prompt", TextType(), has_default=True)),
                    result=UnitType(),
                ),
                "compact": FunctionSignature(
                    params=(
                        session_self,
                        _std_param("instructions", TextType(), has_default=True),
                    ),
                    result=UnitType(),
                ),
                "reset": FunctionSignature(params=(session_self,), result=UnitType()),
                "close": FunctionSignature(params=(session_self,), result=UnitType()),
                "fork": FunctionSignature(params=(session_self,), result=_SESSION_PRELUDE_TYPE),
                "stats": FunctionSignature(
                    params=(session_self,), result=BUILTIN_PRELUDE_TYPES["SessionStats"]
                ),
                "set-name": FunctionSignature(
                    params=(session_self, _std_param("name", TextType())), result=UnitType()
                ),
            }.get(name)
        return None
    match name:
        case "print":
            return FunctionSignature(
                params=(_subject_param("value", t),), result=UnitType(), type_params=("T",)
            )
        case "render":
            return FunctionSignature(
                params=(
                    _subject_param("value", t),
                    _option_param("pretty", BoolType()),
                    _option_param("quote-strings", BoolType()),
                ),
                result=TextType(),
                type_params=("T",),
            )
        case "copy":
            return FunctionSignature(
                params=(_subject_param("value", t),), result=t, type_params=("T",)
            )
        case "shallow-copy":
            return FunctionSignature(
                params=(_subject_param("value", t),), result=t, type_params=("T",)
            )
        case "resource":
            return FunctionSignature(
                params=(_subject_param("path", TextType()),), result=TextType()
            )
        case "resource-dir":
            return FunctionSignature(params=(), result=TextType())
        case "ask" | "ask-request":
            return _ask_signature(name)
        case "shell":
            return FunctionSignature(
                params=_shell_command_params(),
                result=BUILTIN_PRELUDE_TYPES["ShellResult"],
            )
        case _:
            # ``exec``: declaration checking admits only builtin call names.
            return FunctionSignature(
                params=(
                    *_shell_command_params(),
                    _option_param("format", TextType()),
                    _option_param("strict-json", BoolType()),
                    _option_param("parse-error-retries", IntType()),
                ),
                result=t,
                type_params=("T",),
                constraints=_DECODABLE_T,
            )


def _builtin_function_signature_alternates(
    name: str,
    *,
    is_method: bool = False,
    method_receiver: _BuiltinMethodReceiver | None = None,
    method_receiver_name: str | None = None,
    allow_stdlib_session_declaration: bool = False,
    static_kind: BuiltinStaticKind | None = None,
    type_table: TypeTable,
) -> tuple[FunctionSignature, ...]:
    expected = _builtin_function_signature(
        name,
        is_method=is_method,
        method_receiver=method_receiver,
        method_receiver_name=method_receiver_name,
        allow_stdlib_session_declaration=allow_stdlib_session_declaration,
        static_kind=static_kind,
    )
    if expected is None:
        return ()
    # A redeclaration may omit the trailing ``env`` parameter only when there
    # is no ``Environ`` type to name it with (``std/env`` is not loaded).
    env_omittable = type_table.get(STD_ENV_ID, "Environ") is None
    if env_omittable and (
        (name == "ask" and is_method and method_receiver_name == "Agent")
        or static_kind is BuiltinStaticKind.SESSION_OPEN
    ):
        # A scoped ``Agent::ask``/``Session::open`` redeclaration with no
        # ``Environ`` type to name legitimately omits the trailing ``env``
        # parameter -- accept that shape too.
        return (
            expected,
            replace(expected, params=tuple(p for p in expected.params if p.name != "env")),
        )
    if env_omittable and name == "ask" and not is_method:
        # A scoped free ``ask`` redeclaration with no ``Environ`` type to name
        # legitimately omits the trailing ``env`` parameter -- accept that
        # shape too, alongside the fully reduced single-parameter shape some
        # scoped fixtures use.
        return (
            expected,
            replace(expected, params=tuple(p for p in expected.params if p.name != "env")),
            FunctionSignature(
                params=(_subject_param("prompt", TextType()),),
                result=TypeVarType("T"),
                type_params=("T",),
                constraints=_DECODABLE_T,
            ),
        )
    if name in ("exec", "shell"):
        # Some scoped fixtures declare the command alone.
        return (expected, replace(expected, params=expected.params[:1]))
    if name == "render":
        return (
            expected,
            FunctionSignature(
                params=(_subject_param("value", TypeVarType("T")),),
                result=TextType(),
                type_params=("T",),
            ),
        )
    return (expected,)


def _source_position(diagnostic: Diagnostic) -> tuple[int, int]:
    """Return the sort key of *diagnostic*; one without a location sorts first."""
    return diagnostic.line or 0, diagnostic.column or 0


#: Shared wording for a constant-expression diagnostic: a module-level or ``builtin var``
#: initializer, a field default and a ``@config`` value all require this shape.
_CONSTANT_EXPRESSION_SHAPE = (
    "constructors, 'resource(...)', literals, and this module's own constants only"
)


def is_constant_builtin_call(resolved: ModuleResolution, node_id: int) -> bool:
    """Whether *node_id* is a call to a designated constant-safe builtin.

    Shared by every constant-expression predicate in this module and by the
    program-level static-binding pre-pass: only ``resource``/``resource-dir``
    calls qualify.
    """
    return resolved.builtin_calls.get(node_id) in {BuiltinKind.RESOURCE, BuiltinKind.RESOURCE_DIR}


#: A constant builtin's own declared field names, in call order — from
#: ``resource(path: path)``/``resource-dir()`` (``packages/stdlib/src/package.agl``)
#: — for ``constant_key``'s call-binding key.
def require_static_root_constant(
    expr: Expr, resolved: ModuleResolution, *, constants: ModuleConstantBindings
) -> None:
    """Raise ``AglTypeError`` unless a static-root module's module-level initializer is constant.

    Module-level covers the root and every scope region.
    Shared by the checker's own static-root check and the program-level
    static-binding pre-pass (``typecheck/program.py``), which screens an
    unannotated exported binding's initializer before scratch-typing it, so
    both raise the identical diagnostic.
    """
    if constants.is_constant(expr):
        return
    raise AglTypeError(
        static_root_message(
            "Module-level let and var initializers must be constant expressions "
            f"({_CONSTANT_EXPRESSION_SHAPE}); compute other values inside a function.",
            subject="bindings",
            file_backed=resolved.origin_path is not None,
            declares_program_entry=declares_source_entry(resolved.program.body.items),
        ),
        span=expr.span,
    )


def require_constant_instance_value(expr: Expr, *, constants: ModuleConstantBindings) -> None:
    """Raise ``AglTypeError`` unless the value of an ``instance def`` is a constant expression.

    An instance is static wherever it is declared, so its value is built when its module
    initializes: it may construct values and hold lambdas, functions, instances and givens.
    """
    if not constants.is_constant_instance_value(expr):
        raise AglTypeError(
            "Instance values must be constant expressions (constructors, literals, lambdas, "
            "functions, instances, and this module's own constants only).",
            span=expr.span,
        )


def _mentions_narrow_enum_member_type(t: Type, type_table: TypeTable) -> bool:
    """Whether *t* mentions a single enum-member type.

    Used by ``_binding_declared_type`` (through ``infer_static_initializer_type``)
    to reject a static-root module-level ``var`` inferring such a type: e.g.
    ``None`` infers the ``Option::None`` member record, not the ``Option``
    enum, too narrow to later assign a different case to.
    """
    return any(
        isinstance(node, RecordType) and type_table.is_enum_member(node) for node in iter_type(t)
    )


# ---------------------------------------------------------------------------
# Main checker
# ---------------------------------------------------------------------------


def _reads_generically(source: Type, target: Type) -> bool:
    """Whether a generic cast may decode into *target*, which then has to be ``Decodable``."""
    return bool(free_type_vars(target)) and (
        isinstance(source, (TypeVarType, TextType, JsonType)) or isinstance(target, TypeVarType)
    )


def _unbounded_message(action: str, typ: Type, instance: InstanceDef, needed: str) -> str:
    """The message that no finite plan can *action* *typ*, as *instance* needs *needed*."""
    return (
        f"Cannot {action} '{typ!r}': it involves a type that contains itself at ever larger type "
        f"arguments, so 'instance {instance.head!r}' would need {needed} for unboundedly many "
        "types."
    )


def _unbounded_show_message(unbounded: UnboundedShow) -> str:
    needing = unbounded.needing
    if needing is None:
        return (
            f"Cannot render '{unbounded.typ!r}': the constraints of the instances showing it need "
            "the same 'Show' again."
        )
    required = needing.required
    if isinstance(required, TermRequest):
        needed, typ = "the run-time type", required.type
    else:
        assert isinstance(required, TraitRequest)
        needed, typ = f"'{required.goal.name}'", required.goal.type_args[0]
    return _unbounded_message(
        "render", unbounded.typ, needing.use.instance, f"{needed} of '{typ!r}' of '{needing.owner}'"
    )


class _Checker:
    """Stateful type-checking visitor for AgL.

    Walks the program's items in order, maintaining a binding-type lookup
    table (``node_id → Type``) populated for declarations and inline inference.

    Uses expected-type propagation: ``_check_expr(node, expected)`` propagates
    an outer type context into the expression.  When ``expected`` is ``None``
    the expression is inferred bottom-up.
    """

    def __init__(
        self,
        env: TypeEnvironment,
        resolved: ModuleResolution,
        module_id: ModuleId = ENTRY_ID,
        candidate_records: Mapping[int, FunctionSignatureRecord] | None = None,
        declaration_spans: Mapping[DeclarationKey, SourceSpan] | None = None,
    ) -> None:
        self._env = env
        self._resolved = resolved
        self._module_id = module_id
        self._declaration_scope_paths = {
            ref.decl_node_id: ref.scope_path for ref in resolved.declarations.values()
        }
        self._declaration_spans = declaration_spans or {
            key: ref.decl_span for key, ref in resolved.declarations.items()
        }
        self._candidate: CandidateBody | None = None
        # The inferred-return function whose body the authoritative pass is checking.
        self._checked_candidate: FunctionSignatureRecord | None = None
        # Callers pass only candidate-inferred records here (see
        # ``candidate_records_for`` at each construction site); the checker keys
        # inferred-return provenance by declaration id off this table.
        self._candidate_records = dict(candidate_records or {})
        # Checker-only provenance for final validation. It never leaves this
        # checker or participates in semantic type identity.
        self._inferred_return_expr_provenance: dict[int, set[int]] = {}
        self._inferred_return_binding_provenance: dict[int, set[int]] = {}
        # Explicit generic applications become ordinary function values. Keep
        # their result-to-parameter dependency separately from candidate
        # provenance, so an eventual value call can recover evidence supplied
        # after the value was stored. This remains checker-local scratch state.
        self._generic_function_expr_result_dependencies: dict[int, tuple[bool, ...]] = {}
        self._generic_function_binding_result_dependencies: dict[int, tuple[bool, ...]] = {}
        self._node_types: dict[int, Type] = {}
        self._module_constants: ModuleConstantBindings | None = None
        self._inference_region: _InferenceRegion | None = None
        # The node whose code is being checked, those checked so far, the uses of
        # declarations and the solved goals: the input of ``complete_implied``.
        self._need_node: NeedNode | None = None
        self.need_nodes: dict[int, NeedNode] = {}
        self.generic_uses: dict[int, GenericUse] = {}
        self._goal_sites: dict[int, dict[int, Recorded | ExplicitEv]] = {}
        # The fixed hidden entries of this module's trait members.
        self.member_needs: dict[int, tuple[ImpliedEv, ...]] = {}
        # The checked field defaults, by the id of their need node (the field's).
        self.field_default_nodes: dict[int, Param] = {}
        # The hidden entries of every declaration final when this module's evidence is built.
        self.final_constraints: Mapping[int, tuple[ImpliedEv, ...]] = {}
        # The hidden entries of this module's declarations, set once they are inferred.
        self.implied_constraints: dict[int, tuple[ImpliedEv, ...]] = {}
        self._host_sites: dict[int, HostSite] = {}
        #: Per occurrence, the error of a type it reads that cannot be read.
        self._unreadable: dict[int, Callable[[Unreadable], AglTypeError]] = {}
        # The first entry of a polymorphic member argument's own evidence, by argument node.
        self._member_evidence_bases: dict[int, int] = {}
        # The ``::{…}`` entries being applied, by the occurrence nodes registering their goals.
        self._explicit_evidence: dict[int, _ExplicitEvidence] = {}
        self._warnings: list[Diagnostic] = []
        # Type variables currently in scope (non-empty inside a generic def body).
        self._current_type_vars: frozenset[str] = frozenset()
        # The enclosing def's constraint block, empty outside a bounded body.
        self._current_constraints: tuple[ConstraintSpec, ...] = ()
        self._current_givens: Givens = NO_GIVENS
        self._cast_specs: dict[int, CastSpec] = {}
        # A built-in call's explicit ``::[T]`` type argument, keyed by Call.node_id.
        # Absent when the call has none. Populated by BuiltinCallChecker via
        # ``_record_explicit_builtin_target``.
        self._explicit_builtin_targets: dict[int, Type] = {}
        # The signature each constructor occurrence was checked against, keyed by the
        # occurrence's node id. Populated by ``_record_constructor_signature``.
        self._constructor_signatures: dict[int, ConstructorSignature] = {}
        # Resolved '@config' targets, keyed by each entry's key expression
        # node id. Populated by ``_check_program_config``.
        self._program_config_targets: dict[int, HostParamKey] = {}
        # Argument bindings computed during the check, reused by the lowerer so it
        # never re-binds.  Keyed by Call/Pattern node_id (see ``ArgumentBindings``).
        self._function_call_bindings: dict[int, tuple[Expr | None, ...]] = {}
        self._function_call_param_types: dict[int, tuple[Type, ...]] = {}
        self._constructor_call_bindings: dict[int, dict[str, Expr]] = {}
        self._constructor_pattern_bindings: dict[int, tuple[tuple[str, Pattern], ...]] = {}
        # ``None`` means a final binder; a ConstructorRef means a final bare
        # constructor pattern. Scope supplies shared nested slot references.
        self._pattern_classifications: dict[int, ConstructorRef | None] = {}
        # Pattern-slot selections are the checked artifact's authority. Their
        # values are fully dereferenced ordinary binders or constructors.
        self._slot_resolution: dict[int, BindingRef] = {}
        self._slot_constructor_refs: dict[int, ConstructorRef] = {}
        # Scrutinee-directed selections for ambiguous bare ``is`` spellings.
        # Scope's candidate table remains immutable; lowering reads this map
        # through CheckedModule.constructor_ref_for.
        self._selected_constructor_refs: dict[int, ConstructorRef] = {}
        # Selected meanings for patterns are checked artifacts;
        # inference-region rollback prevents candidate-session state from
        # publishing through them.
        self._pattern_binding_refs: dict[int, BindingRef] = {}
        self._pattern_constructor_refs: dict[int, ConstructorRef] = {}
        # The concrete nominal selected by the checker for each applied
        # constructor pattern.  ``ConstructorRef`` retains source spelling,
        # which may be an alias; downstream passes compare this
        # identity instead of re-running candidate selection.
        self._pattern_constructor_owners: dict[int, NominalId] = {}
        # Slot ids some branch-body reference resolves to.  Scope output is
        # immutable during checking, so this is derived once up front instead of
        # rescanning the whole resolution table per slot selection.
        self._referenced_slot_ids: frozenset[int] = frozenset(
            ref.slot_id for ref in resolved.resolution.values() if ref.slot_id is not None
        )
        self._partial_calls: dict[int, PartialCallSpec] = {}
        # Member lookup is checker-owned: lowering must use these selections
        # rather than independently deciding whether a dot access was a field
        # or a bound method.  A dot access absent here selected a field.
        self._method_selections: dict[int, MethodDef] = {}
        self._builtins = BuiltinCallChecker(self)
        # Agent method declarations may be scoped and retain their established
        # host-contract checks. Session methods, by contrast, are available
        # only on the canonical prelude nominal below.
        self._agent_builtin_method_checkers: dict[str, _BuiltinMethodChecker] = {
            "ask": self._builtins.check_ask,
            "ask-request": self._builtins.check_agent_ask_request,
        }
        session_method_checkers: dict[str, _BuiltinMethodChecker] = {
            "ask": self._builtins.check_session_ask,
            "chat": self._builtins.check_session_chat,
            "compact": self._builtins.check_session_compact,
            "reset": self._builtins.check_session_reset,
            "fork": self._builtins.check_session_fork,
            "stats": self._builtins.check_session_stats,
            "set-name": self._builtins.check_session_set_name,
            "close": self._builtins.check_session_close,
        }
        session_owner = self._env.type_table.standard_builtin_declaration("Session")
        session_owner_id = (
            NominalId(session_owner.decl_node_id)
            if session_owner is not None
            else NominalId(_SESSION_PRELUDE_TYPE.decl_id)
        )
        self._builtin_method_checkers: dict[
            _BuiltinMethodReceiver, dict[str, _BuiltinMethodChecker]
        ] = {session_owner_id: session_method_checkers}
        self._constructors = ConstructorChecker(self)
        # Each template hole's expression, and the checks that read what holes render by.
        self._holes: dict[int, int] = {}
        self._deferred_checks: list[Callable[[_Checker], None]] = []
        self._holes_known = False
        # Function return contexts. The top entry is either an annotated expected
        # result type or None for inference; the return collector records operand
        # types in inference mode.
        self._return_expected_stack: list[Type | None] = []
        self._return_collected_stack: list[list[Type]] = []
        self._return_collected_provenance_stack: list[list[tuple[Type, set[int]]]] = []

    # ------------------------------------------------------------------
    # Pre-registration of function signatures
    # ------------------------------------------------------------------

    def _preregister_funcdef(self, node: FuncDef) -> FunctionSignature | None:
        """Resolve and register the signature of a top-level ``def``.

        Returns it, ``None`` for a ``def`` whose result type is still to be inferred.
        """
        receiver_owner = self._resolved.receiver_owner_for(self._module_id, node)
        is_method = receiver_owner is not None
        self._validate_funcdef_header(node, is_method=is_method)
        if node.return_type is None:
            inferred_sig = self._env.get_function_signature_by_node_id(node.node_id)
            if inferred_sig is not None:
                self._validate_entry_signature(node, inferred_sig)
            return inferred_sig

        sig, func_type, receiver = resolve_function_header(
            self._env,
            node,
            result_type=node.return_type,
            attributes=self._resolved.attributes,
            receiver_owner=receiver_owner,
        )
        if node.is_extern:
            self._validate_extern_signature(node, sig)
        self._validate_entry_signature(node, sig)
        self._register_funcdef_signature(
            node, sig, func_type, is_method=is_method, receiver=receiver
        )
        register_method_header(self._env, node, sig, receiver, self._module_id)
        return sig

    def _validate_funcdef_header(self, node: FuncDef, *, is_method: bool) -> None:
        """Validate declaration-level properties that do not need a return type.

        Scope-classified methods have their own member namespace. Global
        builtin-name and signature rules therefore apply only to ordinary
        declarations; host-backed methods are rejected because they have no host
        dispatch contract. The receiver check precedes
        ``_validate_host_parameters``, so ``program def Owner::main(self)``
        is reported as a method rather than as an undecodable program
        parameter.
        """
        if node.is_program:
            if is_method:
                raise AglTypeError(
                    f"Program function '{node.name}' cannot be a method.", span=node.span
                )
            if node.type_param_slots:
                raise AglTypeError(
                    f"Program function '{node.name}' cannot declare type parameters.",
                    span=node.span,
                )
        static_kind = _builtin_static_kind(
            self._resolved, self._env.type_table, self._module_id, node
        )
        reject_builtin_type_name(node)
        if not is_method and node.is_builtin and node.name not in _BUILTIN_FUNC_NAMES:
            if static_kind is None and builtin_call_kind(node.name) is None:
                hint = name_hint(node.name, sorted(_BUILTIN_FUNC_NAMES), "known builtin functions")
                raise AglTypeError(f"Unknown builtin function '{node.name}'.{hint}", span=node.span)

    def _validate_entry_signature(self, node: FuncDef, sig: FunctionSignature) -> None:
        """Ensure a function a host runs, a ``program def`` or test, has the signature it needs.

        Both return ``unit``. A test takes no type parameters and exactly the
        parameter its ``@cases`` fill: none without them, and one without a
        default with them.
        """
        tests = self._resolved.attributes.tests
        if node.is_program:
            self._require_unit_result(node, sig, "Program function")
        if node.node_id not in tests:
            return
        if sig.type_params:
            raise AglTypeError(
                f"Test function '{node.name}' takes no type parameters.", span=node.span
            )
        self._require_unit_result(node, sig, "Test function")
        if tests[node.node_id] is None:
            if node.params:
                raise AglTypeError(
                    f"Test function '{node.name}' takes parameters only with '@{CASES_ATTRIBUTE}'.",
                    span=node.span,
                )
        elif len(node.params) != 1:
            raise AglTypeError(
                f"Test function '{node.name}' with '@{CASES_ATTRIBUTE}' takes exactly one "
                "parameter.",
                span=node.span,
            )
        elif node.params[0].default is not None:
            raise AglTypeError(
                f"The parameter of test function '{node.name}' cannot have a default.",
                span=node.params[0].span,
            )

    def _require_unit_result(self, node: FuncDef, sig: FunctionSignature, subject: str) -> None:
        """Raise unless *node*, described as a *subject*, returns ``unit``."""
        if not isinstance(sig.result, UnitType):
            raise AglTypeError(
                f"{subject} '{node.name}' must return 'unit'; got '{sig.result!r}'.",
                span=node.span,
            )

    def _validate_host_parameters(self, node: FuncDef, sig: FunctionSignature) -> None:
        """Ensure the host-settable parameters of *node* have closed, decodable types.

        Every ``program def`` parameter and every ``@param`` ``def`` parameter
        receives a host value.
        """
        for param, spec in zip(node.params, sig.params, strict=True):
            if node.is_program or param.node_id in self._resolved.attributes.params:
                self._validate_host_parameter_type(spec.type, param.span, param.node_id)

    def _validate_extern_signature(self, node: FuncDef, sig: FunctionSignature) -> None:
        """Require finite, extern-keyable data shapes while allowing callback parameters.

        Function values can cross from AgL into a companion as interpreter
        callbacks. The reverse conversion remains value-directed at runtime,
        where a bare Python callable has no AgL representation.
        """
        for param, spec in zip(node.params, sig.params):
            use = "an extern parameter type"
            self._reject_unbounded_extern_type(spec.type, span=param.span, use=use)
            self._reject_non_keyable_extern_type(spec.type, span=param.span, use=use)
        use = "an extern return type"
        self._reject_unbounded_extern_type(sig.result, span=node.span, use=use)
        self._reject_non_keyable_extern_type(sig.result, span=node.span, use=use)

    def _reject_unbounded_extern_type(self, typ: Type, *, span: SourceSpan, use: str) -> None:
        """Reject an extern type whose recursive declaration shape cannot close."""
        reason = self._env.type_table.no_finite_schema_reason(typ)
        if reason is not None:
            raise AglTypeError(f"'{typ!r}' cannot be used as {use}: {reason}.", span=span)

    def _reject_non_keyable_extern_type(self, typ: Type, *, span: SourceSpan, use: str) -> None:
        """Reject an extern type containing a dict keyed by a non-``Hashable`` type.

        A companion inserts keys into such a dict
        (:func:`~agnette.agl.semantics.type_table.is_extern_keyable`), including
        one nested in a record field or a callback parameter's type.
        """
        if not is_extern_keyable(typ, self._env.type_table):
            raise AglTypeError(
                f"'{typ!r}' cannot be used as {use}: it contains a dict keyed by "
                "a type that is not 'Hashable'.",
                span=span,
            )

    def _register_funcdef_signature(
        self,
        node: FuncDef,
        sig: FunctionSignature,
        func_type: FunctionType,
        *,
        is_method: bool,
        receiver: ResolvedReceiver | None,
    ) -> None:
        """Register a resolved ``def`` signature in every function side table."""
        static_kind = _builtin_static_kind(
            self._resolved, self._env.type_table, self._module_id, node
        )
        if node.is_builtin and isinstance(receiver, BuiltinResolvedReceiver):
            self._validate_builtin_receiver_signature(node, sig, receiver)
        elif node.is_builtin:
            own_path = scope_names(node.scope_path)
            # A method's final scope segment names its receiver. Its receiver
            # and sibling types live in the enclosing scope, so remove that
            # shared prefix before comparing with the root canonical contract.
            reroot_prefix = own_path[:-1] if is_method or static_kind is not None else own_path
            rerooted_sig = rerooted_signature(sig, reroot_prefix)
            nominal_receiver = (
                receiver.owner if isinstance(receiver, NominalResolvedReceiver) else None
            )
            method_receiver = (
                None if nominal_receiver is None else NominalId(nominal_receiver.decl_id)
            )
            method_receiver_name = None if nominal_receiver is None else nominal_receiver.name
            expected_sigs = _builtin_function_signature_alternates(
                node.name,
                is_method=is_method,
                method_receiver=method_receiver,
                method_receiver_name=method_receiver_name,
                allow_stdlib_session_declaration=self._module_id.is_standard_library,
                static_kind=static_kind,
                type_table=self._env.type_table,
            )
            if not any(
                signature_matches(rerooted_sig, expected_sig, self._env.type_table)
                for expected_sig in expected_sigs
            ):
                owner = own_path[-1:] if is_method or static_kind is not None else ()
                spelled = "::".join((*owner, node.name))
                expected = (
                    f"; expected {expected_signature(spelled, expected_sigs[0])}"
                    if expected_sigs
                    else ""
                )
                raise AglTypeError(
                    f"Builtin function '{node.name}' has an invalid signature{expected}.",
                    span=node.span,
                )
        if not node.is_synthetic:
            self._env.register_function_signature(
                node.name, sig, scope_path=self._declaration_scope_path(node)
            )
        self._env.register_function_signature_by_node_id(node.node_id, sig)
        self._env.set_binding_type(node.node_id, func_type)

    def _validate_builtin_receiver_signature(
        self, node: FuncDef, sig: FunctionSignature, receiver: BuiltinResolvedReceiver
    ) -> None:
        """Validate a builtin-receiver declaration against a host call route."""
        kind = BUILTIN_CALL_NAMES.get(node.name)
        if kind not in {
            BuiltinKind.PRINT,
            BuiltinKind.RENDER,
            BuiltinKind.COPY,
            BuiltinKind.SHALLOW_COPY,
        }:
            raise AglTypeError(
                f"Unknown builtin receiver method '{node.name}'; expected 'print', 'render', "
                "'copy', or 'shallow-copy'.",
                span=node.span,
            )
        result: Type = receiver.owner
        if kind is BuiltinKind.PRINT:
            result = UnitType()
        elif kind is BuiltinKind.RENDER:
            result = TextType()
        expected = FunctionSignature(
            params=(
                ParamSpec(
                    name="self",
                    type=receiver.owner,
                    kind=ParamZone.POSITIONAL_ONLY,
                    has_default=False,
                ),
            ),
            result=result,
            type_params=sig.type_params[: receiver.type_param_arity],
        )
        if not signature_matches(sig, expected, self._env.type_table):
            raise AglTypeError(
                f"Builtin receiver method '{node.name}' has an invalid signature; expected "
                f"{expected_signature(node.name, expected)}.",
                span=node.span,
            )

    # ------------------------------------------------------------------
    # Program-level check
    # ------------------------------------------------------------------

    def _declaration_scope_path(self, item: FuncDef) -> tuple[str, ...]:
        """Return the collected namespace path for a static declaration."""
        return self._declaration_scope_paths.get(item.node_id, scope_names(item.scope_path))

    def check_body(self, program: Program) -> None:
        """Type-check one module's declarations and top-level items.

        The static-root binding rule keeps importing a module from executing
        arbitrary code. It does not apply to a module whose root carries a
        host-synthesized entry: that source is an inline command, never an
        imported module, and its root bindings are there only because the
        entry transform put them there.
        """
        # Pre-pass: register static function signatures before any body is
        # checked, including members collected from named scope regions. Host
        # parameters are judged here, not by the header pass, which has not yet
        # prepared every instance of the program.
        for item in static_items(program.body.items):
            if isinstance(item, FuncDef):
                sig = self._preregister_funcdef(item)
                assert sig is not None, "compiler bug: a body is checked before inference"
                self._validate_host_parameters(item, sig)

        self._check_block(
            program.body,
            expected=None,
            static_root=self._resolved.static_root,
        )
        # Holes are now checked and solved: constants are classified afresh.
        self._holes_known = True
        self._module_constants = None
        for check in self._deferred_checks:
            check(self)
        self._deferred_checks.clear()

    # ------------------------------------------------------------------
    # Block and item dispatch
    # ------------------------------------------------------------------

    def _check_block(
        self, block: Block, *, expected: Type | None, static_root: bool = False
    ) -> Type:
        """Type-check a block, discarding non-final bare expression values."""
        if not block.items:
            return UnitType()

        last = block.items[-1]
        result_type: Type = UnitType()
        for item in block.items:
            is_final = item is last
            if not is_final and isinstance(item, Expr):
                self._check_discarded(item)
                continue
            item_type = self._check_item(
                item, expected=expected if is_final else None, static_root=static_root
            )
            if is_final:
                result_type = item_type
        if isinstance(last, Expr):
            self._set_inferred_return_expr_provenance(
                block.node_id,
                set(self._inferred_return_expr_provenance.get(last.node_id, ())),
            )
        return result_type

    def _check_item(self, item: Item, *, expected: Type | None, static_root: bool = False) -> Type:
        """Dispatch a single block item, returning its type contribution."""
        if isinstance(item, ScopeRegion):
            for child in item.items:
                self._check_item(cast(Item, child), expected=None, static_root=static_root)
            return UnitType()
        # --- Declarations ---
        if isinstance(item, FuncDef):
            # Signature already registered in pre-pass; check body now. It is looked up by
            # node id: an imported declaration may share this one's spelling.
            signature = self._env.function_signature_of(item.node_id)
            with self._need_scope(item.node_id, signature.type_params):
                self._check_funcdef_body(item, signature)
            if item.is_program:
                self._check_program_config(item)
            self._check_test_cases(item)
            return UnitType()
        if isinstance(item, TypeNamespaceDeclaration):
            if isinstance(item, (RecordDef, ExceptionDef)):
                self._check_field_defaults(item.fields, item.type_params)
            elif isinstance(item, EnumDef):
                for member in item.members:
                    if isinstance(member, VariantDef):
                        self._check_field_defaults(member.fields, item.type_params)
            elif isinstance(item, TraitDef):
                declared = self._env.type_table.trait_named(
                    (self._module_id, scope_names(item.scope_path), item.name)
                )
                assert declared is not None
                with self._need_scope(declared.decl_node_id, declared.type_params):
                    for node, registered in zip(item.members, declared.members, strict=True):
                        signature = self._env.member_signature(registered)
                        own = signature.type_params[len(declared.type_params) :]
                        if own:
                            self.member_needs[registered.decl_node_id] = member_implied(
                                own, signature.constraints, self._env.type_table
                            )
                        self._check_funcdef_body(node, signature)
            return UnitType()
        if isinstance(item, BuiltinVarDecl):
            self._check_builtin_var(item)
            return UnitType()
        if isinstance(item, InstanceDeclaration):
            self._check_instance(item)
            if isinstance(item, InstanceValueDef):
                value = item.value
                self._check_constancy(
                    value,
                    lambda ctx: require_constant_instance_value(
                        value, constants=ctx._constant_bindings
                    ),
                )
            return UnitType()
        if isinstance(item, (ImportDecl, ExportDecl, UseDecl, InfixDecl)):
            return UnitType()  # Imports/exports are processed by the module-system pass.
        # --- Binders ---
        if isinstance(item, (LetDecl, VarDecl)):
            binding_type = self._check_binding(item)
            self._validate_parameter_binding(item)
            if static_root:
                initializer = item.value
                self._check_constancy(
                    initializer,
                    lambda ctx: require_static_root_constant(
                        initializer, ctx._resolved, constants=ctx._constant_bindings
                    ),
                )
            return binding_type
        if isinstance(item, AssignStmt):
            return self._check_assign_stmt(item)
        # --- Expr ---
        return self._check_expr(item, expected=expected)

    # ------------------------------------------------------------------
    # Declaration checkers
    # ------------------------------------------------------------------

    @contextmanager
    def _return_context(self, expected: Type | None) -> Iterator[list[Type]]:
        """Push a return-target frame for the enclosing function body.

        ``expected`` is the annotated result type, or ``None`` in inference mode.
        The yielded list collects the operand types of ``return`` statements when
        inferring the result type.
        """
        collected: list[Type] = []
        self._return_expected_stack.append(expected)
        self._return_collected_stack.append(collected)
        self._return_collected_provenance_stack.append([])
        try:
            yield collected
        finally:
            self._return_collected_provenance_stack.pop()
            self._return_collected_stack.pop()
            self._return_expected_stack.pop()

    def _check_funcdef_body(self, node: FuncDef, sig: FunctionSignature) -> None:
        """Check the body of a ``def`` against its registered signature *sig*.

        An ``extern def`` has no body but DOES declare real AgL default
        expressions (evaluated on the AgL side before crossing the Python
        boundary), so it still binds its params and checks its defaults —
        only the body check itself is skipped.  A ``builtin def`` skips both:
        its defaults are pinned by the hardcoded builtin signature table, not
        evaluated as ordinary AgL expressions.
        """
        if node.is_builtin:
            return
        with self._declaration_scope(sig.type_params, sig.constraints):
            self._bind_named_constraints(node.constraints, sig.constraints)
            # Bind params in the env.
            for p, spec in zip(node.params, sig.params):
                self._env.set_binding_type(p.node_id, spec.type)
            # Check defaults against declared parameter types.
            for p, spec in zip(node.params, sig.params):
                if p.default is not None:
                    def_type = self._check_boundary_expr(p.default, expected=spec.type)
                    self._assert_assignable_from(def_type, spec.type, p.span, p.default)
            body = node.body
            if body is None:  # an ``extern def``
                return
            # Only the body participates in return inference, not parameter defaults.
            self._checked_candidate = self._candidate_records.get(node.node_id)
            try:
                with self._return_context(sig.result):
                    body_type = self._check_boundary_expr(
                        body, expected=None if node.is_synthetic else sig.result
                    )
            finally:
                self._checked_candidate = None
            if not node.is_synthetic and not isinstance(body_type, BottomType):
                self._assert_assignable_from(body_type, sig.result, node.span, body)

    @contextmanager
    def _need_scope(self, decl: int, type_params: tuple[str, ...]) -> Iterator[None]:
        """Check the node *decl*, which may take hidden evidence if it is generic."""
        if not type_params:
            yield
            return
        node = self.need_nodes[decl] = NeedNode(decl, type_params)
        self._need_node = node
        try:
            yield
        finally:
            self._need_node = None

    def require_constant_field_defaults(self) -> None:
        """Raise ``AglTypeError`` for a field default that the fixpoint found to need something."""
        for node_id, fd in self.field_default_nodes.items():
            node = self.need_nodes.get(node_id)
            if node is None or not node.needs:
                continue
            need = implied_order(node.needs, node.type_params)[0]
            assert fd.default is not None
            what = need.kind.value if isinstance(need.kind, BuiltinTrait) else "type"
            raise AglTypeError(
                f"Field default must be a constant expression: the default of '{fd.name}' "
                f"depends on the '{what}' of the type parameter '{need.type_var}'.",
                span=fd.default.span,
            )

    @property
    def type_table(self) -> TypeTable:
        """The types the module's goals are solved against."""
        return self._env.type_table

    @property
    def host_sites(self) -> Mapping[int, HostSite]:
        """What the host reads the module's parameters with, by node id."""
        return self._host_sites

    @property
    def goal_sites(self) -> Mapping[int, Mapping[int, Recorded | ExplicitEv]]:
        """The written evidence entries of each occurrence, by node id and slot."""
        return self._goal_sites

    def _trait_value_use(self, node_id: int, owner: TraitType) -> GenericUse:
        """The construction at *node_id* of a trait value of *owner*, which holds its needs."""
        trait = self._env.type_table.traits_by_id()[owner.decl_id]
        return GenericUse(
            node_id,
            owner.decl_id,
            dict(zip(trait.type_params, owner.type_args, strict=True)),
            self._need_node,
            self._current_givens,
        )

    @contextmanager
    def _declaration_scope(
        self, type_vars: Iterable[str], constraints: tuple[ConstraintSpec, ...]
    ) -> Iterator[None]:
        """Check code under the rigid type variables *type_vars* and constraint block *constraints*.

        The block's entries, with their supertraits, are the givens; an entry's index is the
        one its evidence is recorded under.
        """
        saved = (self._current_type_vars, self._current_constraints, self._current_givens)
        self._current_type_vars = frozenset(type_vars)
        self._current_constraints = constraints
        self._current_givens = givens_of(constraints, self._env.type_table)
        try:
            with self._env.module_spelling(self._current_type_vars):
                yield
        finally:
            self._current_type_vars, self._current_constraints, self._current_givens = saved

    def _bind_named_constraints(
        self, written: tuple[Constraint, ...], specs: tuple[ConstraintSpec, ...]
    ) -> None:
        """Type each named entry of the *written* constraint block as a value of its trait.

        *specs* are the resolved entries of the declaration's whole constraint block.
        """
        named = {spec.name: spec.trait for spec in specs if spec.name is not None}
        for constraint in written:
            if constraint.name is not None:
                self._env.set_binding_type(constraint.node_id, named[constraint.name])

    def _record_member_evidence_base(self, node_id: int, base: int) -> None:
        """Record that the own evidence of the member given at *node_id* starts at entry *base*."""
        self._record_side_table_addition(
            "member_evidence_bases", self._member_evidence_bases, node_id
        )
        self._member_evidence_bases[node_id] = base

    def _check_instance(self, item: InstanceDeclaration) -> None:
        """Check an instance as the construction of its head's trait value under its context.

        The context is the givens, its named entries values of their traits. An ``instance
        def`` checks its value against the head. A block instance checks each member def at
        the trait member's signature (:func:`instance_member_signatures`) and resolves the
        trait's supertraits at the declaration, recording their evidence at the declaration.
        """
        instance = self._env.type_table.instance_declared_at(item.node_id)
        assert instance is not None
        with self._need_scope(item.node_id, instance.type_params):
            with self._declaration_scope(instance.type_params, instance.context):
                self._bind_named_constraints(item.constraints, instance.context)
                if isinstance(item, InstanceValueDef):
                    value_type = self._check_boundary_expr(item.value, expected=instance.head)
                    self._assert_assignable_from(value_type, instance.head, item.span, item.value)
                    return
                signatures = instance_member_signatures(self._env, instance, item)
                supertraits = trait_constructor_signature(
                    self._env, instance.head, instance.type_params
                ).constraints
                self._register_trait_goals(
                    tuple(spec.trait for spec in supertraits),
                    node_id=item.node_id,
                    span=item.span,
                    subject=f"The instance '{instance.display_name}'",
                    site=_GoalSite.INSTANCE,
                )
                self.generic_uses[item.node_id] = self._trait_value_use(item.node_id, instance.head)
            for member, signature in zip(item.members, signatures, strict=True):
                self._env.register_function_signature_by_node_id(member.node_id, signature)
                self._record_node_type(member.node_id, signature.value_type)
                self._record_member_evidence_base(member.node_id, len(instance.context))
                self._check_funcdef_body(member, signature)

    def _check_field_defaults(
        self, fields: tuple[Param, ...], type_params: tuple[str, ...]
    ) -> None:
        """Check a record/enum-member/exception field list's default expressions.

        Reuses the function-parameter default rules for omission, named
        supply, and positional supply (``validate_required_after_defaulted``),
        but — unlike a function parameter default — a field default must be a
        constant expression: it is part of the type's shape (wire schema,
        value syntax, host decoding), which has no evaluation context.
        *type_params* are the declaration's own (empty for a non-generic
        declaration or an exception), rigid while checking, so a default like
        ``None`` for ``Option[T]`` checks against the field's own generic type.
        A default is a need node, which must stay without needs: what depends on
        the ``Show`` of a type parameter is not constant.
        """
        validate_required_after_defaulted(
            fields, self._resolved.attributes.param_zones, entry_desc="Field"
        )
        if not any(fd.default is not None for fd in fields):
            return
        type_vars = frozenset(type_params)
        old_type_vars = self._current_type_vars
        self._current_type_vars = type_vars
        try:
            with self._env.module_spelling(type_vars):
                for fd in fields:
                    if fd.default is None:
                        continue
                    assert fd.type_expr is not None
                    field_type = self._env.resolve_type_expr(
                        fd.type_expr, span=fd.span, type_vars=type_vars
                    )
                    self.field_default_nodes[fd.node_id] = fd
                    with self._need_scope(fd.node_id, type_params):
                        default_type = self._check_boundary_expr(fd.default, expected=field_type)
                    self._assert_assignable_from(
                        default_type, field_type, fd.default.span, fd.default
                    )
                    self._require_folded_constant(fd.default, "Field default")
        finally:
            self._current_type_vars = old_type_vars

    def _check_program_config(self, node: FuncDef) -> None:
        """Check a ``program def``'s ``@config`` entries, if it carries one.

        Each entry's key must resolve to a legal target — a root ``std/config``
        engine setting, a whole-program ``@param`` binding, or a host parameter
        of a ``def`` (scope checks the name) — with no two entries naming the
        same target under different spellings. A target's type is read the
        ordinary way a reference to it is checked, a parameter's from its
        function's signature; its value is checked against that type and must
        be a constant expression.
        """
        entries = self._resolved.attributes.program_configs.get(node.node_id, ())
        seen_targets: set[HostParamKey] = set()
        for entry in entries:
            target_key, label, key_type = self._config_target(entry.key)
            if target_key in seen_targets:
                raise AglTypeError(
                    f"'@config' already has an entry for '{label}'.",
                    span=entry.key.span,
                )
            seen_targets.add(target_key)
            self._program_config_targets[entry.key.node_id] = target_key
            value_type = self._check_boundary_expr(entry.value, expected=key_type)
            self._assert_assignable_from(value_type, key_type, entry.value.span, entry.value)
            self._require_folded_constant(entry.value, "'@config' value")

    def _check_test_cases(self, node: FuncDef) -> None:
        """Check the ``@cases`` expression of a test, if *node* carries one.

        It is a constant ``array[T]`` with ``T`` assignable to the parameter's type,
        checked against an array of that type so that literals take it.
        """
        cases = self._resolved.attributes.tests.get(node.node_id)
        if cases is None:
            return
        param_type = self._env.function_signature_of(node.node_id).params[0].type
        expected = ArrayType(elem=param_type)
        value_type = self._check_boundary_expr(cases, expected=expected)
        if isinstance(value_type, ArrayType):
            self._assert_assignable_from(value_type.elem, param_type, cases.span, cases)
        else:
            self._assert_assignable_from(value_type, expected, cases.span, cases)
        self._require_folded_constant(cases, f"'@{CASES_ATTRIBUTE}' value")

    def _config_target(self, key: VarRef) -> tuple[HostParamKey, str, Type]:
        """Return the target a ``@config`` *key* names, its name, and its type.

        The type of a binding is read the way a reference to it is checked; that of a
        function's parameter is recorded under the key, which has no value type of its own.
        """
        function = self._resolved.config_param_functions.get(key.node_id)
        if function is not None:
            signature = self._env.function_signature_of(function.decl_node_id)
            spec = next(spec for spec in signature.params if spec.name == key.name)
            if spec.kind not in NAME_ADDRESSABLE_ZONES:
                raise AglTypeError(
                    f"Parameter '{key.name}' is positional-only, so it cannot be a '@config' "
                    "target.",
                    span=key.span,
                )
            param_type = spec.type
            self._record_node_type(key.node_id, param_type)
            param_key = FunctionParamKey(
                function.module_id, function.scope_path, function.name, key.name
            )
            return param_key, key.name, param_type
        ref = self._binding_for(key.node_id)
        if not self._is_config_target(ref):
            raise AglTypeError(
                f"'{ref.name}' is not a '@param' binding or an engine setting, so it cannot "
                "be a '@config' target.",
                span=key.span,
            )
        return (
            (ref.module_id, ref.scope_path, ref.name),
            ref.name,
            self._check_boundary_expr(key, expected=None),
        )

    def _is_config_target(self, ref: BindingRef) -> bool:
        """Whether *ref* names a legal ``@config`` target.

        Either a root ``std/config`` engine setting, or a ``let``/``var``
        binding recognized as ``@param``.
        """
        if ref.kind is BinderKind.builtin_var_binding:
            return is_std_config_root(ref.module_id, ref.scope_path)
        return ref.kind in (BinderKind.let_binding, BinderKind.var_binding) and ref.is_param

    def check_candidate_funcdef_body(
        self,
        node: FuncDef,
        body: Expr,
        signature: FunctionSignature,
        session: CandidateSession,
    ) -> Type:
        """Infer disposable evidence for one provisional component result."""
        candidate = CandidateBody(
            session, node.node_id, return_depth=len(self._return_collected_stack) + 1
        )
        candidate.result_nodes.update(item.node_id for item in result_positions(body))
        self._candidate = candidate
        try:
            with self._declaration_scope(signature.type_params, signature.constraints):
                self._bind_named_constraints(node.constraints, signature.constraints)
                for param, spec in zip(node.params, signature.params, strict=True):
                    self._env.set_binding_type(param.node_id, spec.type)
                with self._return_context(None) as collected:
                    body_type = self._check_expr(body, expected=None)
                result = self._unify_branch_types(
                    [*collected, body_type],
                    node.span,
                    f"Return values of function '{node.name}'",
                    engine=session.engine,
                )
                session.evidence.append(body.span)
                return result
        except _CandidateEvidenceError as exc:
            if exc.node_id is not None and exc.node_id not in candidate.result_nodes:
                raise
            raise AglTypeError(
                f"{exc} Cannot infer return type of function '{node.name}'; "
                "add a return type annotation.",
                span=exc.span,
                related=exc.related,
            ) from exc
        finally:
            self._candidate = None

    def _check_builtin_var(self, node: BuiltinVarDecl) -> None:
        """Check a host-backed binding and preserve ``std/config`` engine rules."""
        from agnette.agl.semantics.engine_keys import ENGINE_KEY_NAMES, get_engine_key_type

        declared = self._env.resolve_type_expr(node.type_ann, span=node.span, type_vars=frozenset())
        node_scope_path = scope_names(node.scope_path)
        if is_std_config_root(self._module_id, node_scope_path):
            key_type = get_engine_key_type(node.name)
            if key_type is None:
                hint = name_hint(node.name, ENGINE_KEY_NAMES, "known builtin vars")
                raise AglTypeError(f"Unknown builtin var '{node.name}'.{hint}", span=node.span)
            if isinstance(key_type, (RecordType, EnumType, ExceptionType)):
                standard = self._env.type_table.standard_builtin_declaration(key_type.name)
                if standard is not None:
                    type_args = (
                        key_type.type_args if isinstance(key_type, (RecordType, EnumType)) else ()
                    )
                    key_type = standard.handle(type_args=type_args)
            if declared != key_type:
                raise AglTypeError(
                    f"Builtin var '{node.name}' must have type '{key_type!r}', got '{declared!r}'.",
                    span=node.span,
                )
        # An engine setting's declared type keeps the aliases it is written with.
        key_type = declared
        self._env.set_binding_type(node.node_id, key_type)
        if node.default is not None:
            default_type = self._check_boundary_expr(node.default, expected=key_type)
            self._assert_assignable_from(default_type, key_type, node.default.span, node.default)
            self._require_folded_constant(node.default, "Builtin var initializer")

    @property
    def _constant_bindings(self) -> ModuleConstantBindings:
        """This module's constant bindings, built on first use.

        A reference is constant when it names one of them, so every constant
        position in the module shares one classification — and one cycle
        diagnostic.
        """
        if self._module_constants is None:
            # Checker-owned scratch borrows its context, like ConstructorChecker.
            ctx = cast(_Checker, proxy(self))
            self._module_constants = ModuleConstantBindings(
                self._resolved,
                self._module_id,
                is_constructor=lambda node_id: ctx._constructor_ref_for(node_id) is not None,
                is_constant_builtin=lambda node_id: is_constant_builtin_call(
                    ctx._resolved, node_id
                ),
                is_constant_hole=lambda node_id: ctx._is_derived_hole(node_id),
            )
        return self._module_constants

    def _is_derived_hole(self, segment_id: int) -> bool:
        """Whether the hole *segment_id* is rendered by no user code.

        A custom instance may render it, and an exception or a type variable it reaches is
        shown by a ``Show`` not known statically. Until :meth:`check_body` has checked the
        module, every hole is assumed derived.
        """
        if not self._holes_known:
            return True
        typ = self._node_type(self._holes[segment_id])
        analysis = analyze_show(typ, self._env.type_table)
        return not (analysis.custom or analysis.open)

    def _once_holes_are_known(self, check: Callable[[_Checker], None]) -> None:
        """Run *check* once the module is checked, passing this checker.

        The argument keeps a waiting check from holding its checker alive.
        """
        self._deferred_checks.append(check)

    def _check_command_holes_later(self, command: Expr) -> None:
        """Warn about the holes of the shell *command* once it is known what renders them."""
        self._once_holes_are_known(lambda ctx: check_command_holes(command, ctx))

    def _check_constancy(self, expr: Expr, check: Callable[[_Checker], None]) -> None:
        """Run a check that *expr* is constant, and again if holes decide that."""
        check(self)
        if self._constant_bindings.reaches_hole(expr):
            self._once_holes_are_known(check)

    def _is_constant_expr(self, expr: Expr) -> bool:
        """Whether *expr* is a constant expression (see ``_CONSTANT_EXPRESSION_SHAPE``)."""
        return self._constant_bindings.is_constant(expr)

    def _require_folded_constant(self, expr: Expr, subject: str) -> None:
        """Require, once the module is checked, a constant *expr* that reads no ``var``.

        A field default, ``@config`` or ``@cases`` value and ``builtin var`` default fold before any
        binding initializes, so a ``var`` read there, directly or through another
        binding, would fold to a value the program may since have reassigned.
        """
        self._check_constancy(expr, lambda ctx: ctx._check_folded_constant(expr, subject))

    def _check_folded_constant(self, expr: Expr, subject: str) -> None:
        if not self._is_constant_expr(expr):
            raise AglTypeError(
                f"{subject} must be a constant expression ({_CONSTANT_EXPRESSION_SHAPE}).",
                span=expr.span,
            )
        var_ref = self._constant_bindings.var_read(expr)
        if var_ref is not None:
            failure = var_not_constant(var_ref)
            raise AglTypeError(
                f"{subject} must be a constant expression: {failure.message}.", span=failure.span
            )

    def _is_fixed_constant_expr(self, expr: Expr) -> bool:
        """Whether *expr* is constant through fixed bindings only: never a ``var`` or ``@param``."""
        return self._constant_bindings.is_fixed(expr)

    @staticmethod
    def _binder_result(value_type: Type) -> Type:
        """A binder/assignment item propagates bottom when its value always exits."""
        return BottomType() if isinstance(value_type, BottomType) else UnitType()

    def infer_static_initializer_type(self, item: LetDecl | VarDecl) -> Type:
        """Type an unannotated static binding's initializer, nothing else.

        Used by the program-level static-binding pre-pass
        (``typecheck/program.py``) to learn an unannotated exported binding's
        type before any module body is checked. Shares
        :meth:`_binding_declared_type` with :meth:`_check_binding`, so the
        type it returns is identical to what the authoritative check later
        installs -- but it installs no binding, runs no parameter validation,
        and writes nothing into the env beyond the initializer expression's
        own ordinary node types.

        This is the only site that runs the narrow-var check: a static-root
        ``var``'s type is always established here, before the authoritative
        per-module walk, so a re-check there could never observe a different
        (narrow) type.
        """
        value_type = self._check_boundary_expr(item.value, expected=None)
        declared_type = self._binding_declared_type(item, value_type, ann_type=None)
        if isinstance(item, VarDecl):
            self._reject_narrow_static_var(item, value_type)
        return declared_type

    def _check_binding(self, stmt: LetDecl | VarDecl) -> Type:
        """Check a ``let``/``var``, installing its binding type.

        An unannotated ``_`` has none, so its initializer may be of any type, bottom included.
        """
        ann_type = self._resolve_annotation(stmt.type_ann)
        value_type = self._check_boundary_expr(stmt.value, expected=ann_type)
        if stmt.name != "_" or ann_type is not None:
            declared_type = self._binding_declared_type(stmt, value_type, ann_type)
            self._install_binding_metadata(stmt.node_id, stmt.value, declared_type, ann_type)
        return self._binder_result(value_type)

    def _validate_parameter_binding(self, stmt: LetDecl | VarDecl) -> None:
        """Require a static host parameter to have a closed, decodable type."""
        if stmt.node_id not in self._resolved.attributes.params:
            return
        self._validate_host_parameter_type(
            self._env.binding_type_of(stmt.node_id), stmt.span, stmt.node_id
        )

    def _validate_host_parameter_type(self, typ: Type, span: SourceSpan, node_id: int) -> None:
        """Require a host parameter's type to be closed and readable from the host.

        It is ``Decodable``, or an instance's ``parse`` reads it or, for an ``Option`` or
        ``Optional``, its value type. Records the evidence the host reads the parameter at
        *node_id* with, where that reaches a custom ``Parse``.
        """
        variables = free_type_vars(typ)
        if variables:
            names = ", ".join(sorted(variables))
            raise AglTypeError(
                f"A parameter set by the host needs a concrete type, but '{typ!r}' mentions the "
                f"type parameters: {names}.",
                span=span,
            )
        self._record_host_evidence(typ, span, node_id)

    def _record_host_evidence(self, typ: Type, span: SourceSpan, node_id: int) -> None:
        """Record how the host reads text as *typ* and completes it; the evidence is built
        once the module's hidden entries are known.
        """
        parse = self._host_parse_request(typ, span, node_id)
        payload_parse = None
        if (
            parse is not None
            and not parse.wraps
            and (is_standard_option_enum(typ) or is_standard_optional_enum(typ))
        ):
            # A whole optional parser can refuse text even when its payload has no data form.
            [payload] = typ.type_args
            goal = self._env.type_table.builtin_trait(BuiltinTrait.PARSE, (payload,))
            result = solve_goal(goal, self._env.type_table, NO_GIVENS)
            if isinstance(result, Solved) and result.instance is not None:
                payload_parse = HostRequest(TraitRequest(goal, result), wraps=True)
        self._host_sites[node_id] = HostSite(
            parse=parse,
            complete=self._host_complete_request(typ),
            payload_parse=payload_parse,
        )

    def _host_parse_request(self, typ: Type, span: SourceSpan, node_id: int) -> HostRequest | None:
        """Return the custom ``Parse`` the host reads a *typ* with, if it reaches one.

        An ``Option`` or ``Optional`` reads its value type, unless an instance reads it whole.
        Raises for a *typ* the host cannot read.
        """
        table = self._env.type_table
        decodable = isinstance(typ, TextType) or satisfies(
            typ, BuiltinTrait.DECODABLE, table, no_builtin_given
        )
        goal = table.builtin_trait(BuiltinTrait.PARSE, (typ,))
        result = solve_goal(goal, table, NO_GIVENS)
        # An instance reads an ``Option`` whole; otherwise its value type is what is read.
        wraps = (is_standard_option_enum(typ) or is_standard_optional_enum(typ)) and (
            result.instance is None
            if isinstance(result, Solved)
            else not (result.candidates or result.via)
        )
        if wraps:
            [value_type] = cast(EnumType, typ).type_args
            goal = table.builtin_trait(BuiltinTrait.PARSE, (value_type,))
            result = solve_goal(goal, table, NO_GIVENS)
        if isinstance(result, Solved):
            self._unreadable[node_id] = partial(
                self._unmet_error,
                subject="The parameter",
                givens=NO_GIVENS,
                site=_GoalSite.INSTANCE,
                callee=None,
                node_id=node_id,
                span=span,
            )
            request = TraitRequest(goal, result)
            if result.instance is not None or self._reads_by_parts(
                request, NO_GIVENS, self._unreadable[node_id]
            ):
                return HostRequest(request, wraps)
        if not isinstance(typ, TextType):
            # Only a type's own ``parse`` reads it without a finite schema.
            self._reject_unbounded_extern_type(typ, span=span, use="a parameter type")
        if isinstance(result, Unsolved) and (result.candidates or result.via):
            raise AglTypeError(
                _goal_failure_message(
                    goal,
                    result,
                    "The parameter",
                    table,
                    NO_GIVENS,
                    site=_GoalSite.INSTANCE,
                    reader=self._reader(),
                    callee=None,
                    spell_types=partial(self._env.spell_types_at, node_id=node_id),
                    within=self._env.instance_modules,
                ),
                span=span,
                related=self._declaration_related(result.candidates),
            )
        if not decodable:
            raise AglTypeError(
                f"Parameter type '{typ!r}' cannot be decoded from JSON (it is not Decodable) "
                "and has no Parse instance; use text, a Decodable type, or declare an instance.",
                span=span,
            )
        return None

    def _reads_by_parts(
        self,
        request: TraitRequest,
        givens: Givens,
        unreadable: Callable[[Unreadable], AglTypeError],
    ) -> bool:
        """Whether the reading that *request* asks for under *givens* is one that must be
        passed to whoever reads (:func:`reads_by_parts`).

        Raises *unreadable*'s error where it is impossible.
        """
        term = self._trial_evidence(request, givens)
        if isinstance(term, UnboundedShow):
            return True  # An instance's: building the evidence reports it.
        if isinstance(term, Unreadable):
            raise unreadable(term)
        return reads_by_parts(term)

    def _trial_evidence(
        self, request: Request, givens: Givens
    ) -> EvidenceTerm | Unreadable | UnboundedShow:
        """Return the evidence that *request* asks for under *givens*, hidden entries left out,
        or why there is none: a component that cannot be read, or a ``Show`` with no finite plan.
        """
        try:
            return EvidenceBuilder(self._env.type_table, {}).build(request, givens)
        except UnreadableType as error:
            return error.component
        except UnboundedShow as error:
            return error

    def _host_complete_request(self, typ: Type) -> HostRequest:
        """Return what the host completes a *typ* with."""
        table = self._env.type_table
        goal = table.builtin_trait(BuiltinTrait.COMPLETE, (typ,))
        # Every type has ``Complete``, and only one of a goal's aliases can head its match.
        result = cast(Solved, solve_goal(goal, table, NO_GIVENS))
        return HostRequest(TraitRequest(goal, result), wraps=False)

    def _binding_declared_type(
        self, stmt: LetDecl | VarDecl, value_type: Type, ann_type: Type | None
    ) -> Type:
        """Return the concrete declaration/matched type, rejecting untyped bottom.

        Shared by the authoritative binding check and the program-level
        ``infer_static_initializer_type`` pre-pass, so both raise the identical
        diagnostic for the identical initializer.
        """
        if ann_type is not None:
            self._assert_assignable_from(value_type, ann_type, stmt.span, stmt.value)
            return ann_type
        if isinstance(value_type, BottomType):
            raise AglTypeError(
                "Cannot infer type of binding: its initializer never yields a value. "
                "Add a type annotation.",
                span=stmt.span,
            )
        return value_type

    def _reject_narrow_static_var(self, stmt: VarDecl, value_type: Type) -> None:
        """Reject a static-root module-level ``var`` inferring a single enum case.

        A later assignment could then never hold any other case.
        """
        if _mentions_narrow_enum_member_type(value_type, self._env.type_table):
            raise AglTypeError(
                f"The inferred type '{value_type!r}' lets this 'var' hold only one enum member. "
                "Annotate it with the enum type.",
                span=stmt.span,
            )

    def _install_binding_metadata(
        self, node_id: int, value: Expr, typ: Type, ann_type: Type | None
    ) -> None:
        """Install ordinary metadata keyed by a binder's identity node."""
        self._env.set_binding_type(node_id, typ)
        self._set_generic_function_binding_result_dependencies(
            node_id,
            (
                self._generic_function_expr_result_dependencies.get(value.node_id, ())
                if isinstance(typ, FunctionType)
                else ()
            ),
        )
        self._set_inferred_return_binding_provenance(
            node_id,
            (
                set(self._inferred_return_expr_provenance.get(value.node_id, ()))
                if ann_type is None
                else set()
            ),
        )

    def _check_assign_stmt(self, stmt: AssignStmt) -> Type:
        if isinstance(stmt.target, NameTarget):
            ref = self._binding_for(stmt.node_id)
            if not ref.mutable:
                raise AglTypeError(
                    immutable_assignment_message(
                        ref.name, ref.kind, cross_module=ref.module_id != self._module_id
                    ),
                    span=stmt.target.span,
                )
            target_type = self._require_binding_type(ref, stmt.target.span)
            val_type = self._check_boundary_expr(stmt.value, expected=target_type)
            self._assert_assignable_from(
                val_type,
                target_type,
                stmt.span,
                stmt.value,
                binding_node_ids=(ref.decl_node_id,),
            )
            return self._binder_result(val_type)

        if isinstance(stmt.target, IndexTarget):
            return self._check_indexed_assign_stmt(stmt, stmt.target)
        return self._check_field_assign_stmt(stmt, stmt.target)

    def _check_indexed_assign_stmt(self, stmt: AssignStmt, target: IndexTarget) -> Type:
        # An indexed target has no binding of its own: `target.obj` is an
        # ordinary expression that must produce an array or dict, and
        # indexed assignment mutates whatever container it evaluates to --
        # legal on any array/dict-typed root, including a `let` binding, a
        # param, a field, or a call result. `_check_index_operand` is the
        # same helper a read uses, so a non-container root is framed with the
        # same inferred-return-provenance guidance as `expr[index]`.
        container_type = self._check_boundary_expr(target.obj, expected=None)
        if isinstance(container_type, TextType):
            raise AglTypeError(
                "Indexed assignment requires an array or dict; text is immutable.",
                span=target.span,
            )
        elem_type = self._check_index_operand(
            container_type,
            target.index,
            node_id=target.node_id,
            span=target.span,
            obj_expr=target.obj,
        )
        return self._check_assigned_value(stmt, target.node_id, elem_type, target.obj)

    def _check_field_assign_stmt(self, stmt: AssignStmt, target: FieldTarget) -> Type:
        # A field target has no binding of its own: `target.obj` is an ordinary
        # expression that must produce a record, and the assignment mutates
        # whatever record value it evaluates to.
        receiver_type = self._check_boundary_expr(target.obj, expected=None)
        try:
            field_type = self._mutable_field_type(receiver_type, target)
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(exc, exprs=(target.obj,)) from exc
        return self._check_assigned_value(stmt, target.node_id, field_type, target.obj)

    def _mutable_field_type(self, receiver_type: Type, target: FieldTarget) -> Type:
        """Return the type of the ``var`` field *target* names on *receiver_type*."""
        if isinstance(receiver_type, EnumType):
            raise AglTypeError(
                f"Enum values expose no fields; narrow '{receiver_type!r}' directly "
                "through 'case' or 'as' before assigning.",
                span=target.span,
            )
        if isinstance(receiver_type, ExceptionType):
            raise AglTypeError(
                f"Field assignment is not permitted on exception type '{receiver_type!r}'; "
                f"build an updated copy, as in '… with {target.field} = …'.",
                span=target.span,
            )
        if isinstance(receiver_type, TypeVarType):
            raise _no_type_var_members(receiver_type, "fields", target.span)
        if not isinstance(receiver_type, RecordType):
            raise AglTypeError(
                f"Field assignment requires a record value; got '{receiver_type!r}'.",
                span=target.span,
            )

        selected = self._select_member(receiver_type, target.field, target.span)
        if isinstance(selected, _SelectedMethod):
            raise AglTypeError(
                f"Method '{target.field}' of record '{receiver_type!r}' is not assignable.",
                span=target.span,
            )
        if target.field not in self._env.type_table.record_mutable_fields(receiver_type):
            raise AglTypeError(
                f"Field '{target.field}' of record '{receiver_type!r}' is immutable; "
                "declare it with 'var' to assign to it.",
                span=target.span,
            )
        return selected

    def _check_assigned_value(
        self, stmt: AssignStmt, target_node_id: int, slot_type: Type, obj_expr: Expr
    ) -> Type:
        """Check an assignment's right-hand side against the target slot's type.

        Shared by the indexed and field forms. Neither target is an ``Expr``,
        so neither has a node-type slot of its own; recording *slot_type*
        against the target's node lets the lowerer size the assigned value's
        coercion generically, with no per-target-shape helper.
        """
        self._record_node_type(target_node_id, slot_type)
        value_type = self._check_boundary_expr(stmt.value, expected=slot_type)
        with self._frame_direct_candidate_use(exprs=(stmt.value, obj_expr)):
            self._assert_assignable(value_type, slot_type, stmt.span, stmt.value)
        return self._binder_result(value_type)

    # ------------------------------------------------------------------
    # Expression type inference
    # ------------------------------------------------------------------

    def _check_boundary_expr(self, expr: Expr, *, expected: Type | None) -> Type:
        """Check an initializer in its own inference region before installation."""
        outer_region = self._inference_region
        self._inference_region = None
        try:
            return self._check_expr(expr, expected=expected)
        finally:
            self._inference_region = outer_region

    def _settle_region(self, region: _InferenceRegion, *, final: bool) -> None:
        """Resolve operator values around builtin defaults; defaults see operator evidence."""
        self._resolve_operator_values(region)
        self._apply_builtin_defaults(region)
        self._resolve_operator_values(region, require=final)

    def _apply_builtin_defaults(
        self, region: _InferenceRegion, only: frozenset[InferenceVarType] | None = None
    ) -> None:
        """Apply the ``text`` default of ``ask``/``exec`` to variables no constraint has pinned.

        With *only*, restricted to those variables. A variable already bound to a partially
        resolved type keeps it; the region-close requirements report what remains unresolved.
        """
        pending = tuple(
            item
            for item in region.builtin_defaults
            if isinstance(variable := region.engine.zonk(item[0]), InferenceVarType)
            and (only is None or variable in only)
        )
        for variable, span, subject in pending:
            region.engine.unify(
                variable,
                TextType(),
                region.engine.origin(span, role=ConstraintRole.BUILTIN_DEFAULT, subject=subject),
            )

    def _settle_defaults_within(self, typ: Type) -> Type:
        """Apply the builtin default of *typ* now when its own shape is unknown.

        For a use needing the shape (a receiver, an index target, a scrutinee, an operand):
        a bare unsolved variable cannot wait for the region close. A known head, such as
        ``Box[?a]``, needs nothing: its parts stay open for later constraints. Candidate
        passes keep the variable flexible.
        """
        typ = self._active_inference_engine().zonk(typ)
        return self._active_inference_engine().when_solved((typ,), self._settle_head, lambda: typ)

    def _settle_head(self, head: Type) -> Type:
        """Apply the builtin default of *head* when it is a bare unsolved variable."""
        if isinstance(head, InferenceVarType):
            self._apply_builtin_defaults(self._active_region(), frozenset({head}))
            return self._active_inference_engine().zonk(head)
        return head

    def _check_operand(self, expr: Expr) -> Type:
        """Check an operand whose shape the operation needs (see :meth:`_known_operand_type`)."""
        return self._known_operand_type(self._check_expr(expr, expected=None))

    def _known_operand_type(self, typ: Type) -> Type:
        """Settle an operand's shape now, so a diagnostic about it never spells an unsolved part.

        An unknown shape takes its builtin default; one still unknown reports its pending
        requirement.
        """
        typ = self._active_inference_engine().zonk(typ)
        return self._active_inference_engine().when_solved(
            (typ,), self._settle_and_report, lambda: typ
        )

    def _settle_and_report(self, head: Type) -> Type:
        """Settle a bare unsolved *head*; one still unknown reports its pending requirement."""
        head = self._settle_head(head)
        if isinstance(head, InferenceVarType):
            self._active_inference_engine().check_requirements(head)
        return head

    def _describe_failed_operand(self, typ: Type) -> str:
        """Spell an operand a check rejected; one with an unsolved part reports its requirement."""

        def report(*_: Type) -> None:
            if contains_inference_var(typ):
                self._active_inference_engine().check_requirements(typ)

        self._when_solved((typ,), report, lambda: None)
        return repr(typ)

    def _defer_builtin_default(
        self, variable: InferenceVarType, span: SourceSpan, subject: str
    ) -> None:
        """Default *variable* to ``text`` if still unsolved at region close."""
        region = self._active_region()
        region.builtin_defaults.append((variable, span, subject))

    def _check_flowing(self, expr: Expr, expected: Type | None) -> Type:
        """Check *expr* within the open region: its type, linked to what its parts gave."""
        typ = self._infer_expr(expr, expected=expected)
        self._record_node_type(expr.node_id, typ)
        return typ

    def _check_expr(self, expr: Expr, *, expected: Type | None) -> Type:
        """Infer/check an expression, finalizing its owning inference region."""
        if self._inference_region is not None:
            return self._inference_region.engine.positions(self._check_flowing(expr, expected))

        region = _InferenceRegion(
            self._candidate.session.engine
            if self._candidate is not None
            else InferenceEngine(self._env.type_table),
            {},
            {},
            [],
            {},
            len(self._warnings),
        )
        # Candidate sessions share their solver across the function body, but
        # never finalize or publish an expression region. Their checker and
        # every side table it accumulated are discarded after candidate closure.
        if self._candidate is not None:
            self._inference_region = region
            try:
                typ = self._infer_expr(expr, expected=expected)
                self._record_node_type(expr.node_id, typ)
                self._settle_region(region, final=False)
                return region.engine.zonk(typ)
            finally:
                self._inference_region = None

        # Some side tables are written while an expression is being checked,
        # while call-site metadata remains typed obligations until region close.
        # The region records only its additions, so rollback never copies state
        # accumulated by earlier independently checked expressions.
        completed = False
        self._inference_region = region
        try:
            typ = self._infer_expr(expr, expected=expected)
            self._record_node_type(expr.node_id, typ)
            if expected is not None:
                region.engine.complete_from_context(
                    typ,
                    expected,
                    region.engine.origin(
                        expr.span,
                        role=ConstraintRole.EXPECTED_RESULT,
                        subject="expression",
                        named=False,
                    ),
                )
            self._settle_region(region, final=True)
            try:
                region.engine.check_requirements()
            except InferenceError:
                if expected is not None:
                    self._reject_unfit_result(typ, expected, expr.span)
                raise
            for obligation in region.finalization_obligations:
                if isinstance(obligation, PendingBuiltinObligation):
                    self._builtins.finalize(
                        replace(
                            obligation,
                            target_type=region.engine.zonk(obligation.target_type),
                            result_type=region.engine.zonk(obligation.result_type),
                        )
                    )
                elif isinstance(obligation, _PendingCommand):
                    self._check_command_holes_later(obligation.command)
                elif isinstance(obligation, _PendingCaseSubject):
                    self._check_case_subject(
                        region.engine.zonk(obligation.subject_type), obligation.span
                    )
                else:
                    self._finalize_trait_obligation(region, obligation)
            for use in region.generic_uses:
                self.generic_uses[use.node_id] = replace(
                    use,
                    type_args={
                        name: region.engine.zonk(arg) for name, arg in use.type_args.items()
                    },
                    givens=self._zonk_givens(use.givens),
                )
            if region.engine.has_variables():
                final_type = region.engine.zonk(typ)
                final_node_types = {
                    node_id: region.engine.zonk(node_type)
                    for node_id, node_type in region.node_types.items()
                }
                final_param_types = {
                    node_id: tuple(region.engine.zonk(param_type) for param_type in param_types)
                    for node_id, param_types in region.function_call_param_types.items()
                }
                final_binding_types = {
                    node_id: region.engine.zonk(binding_type)
                    for node_id, binding_type in region.binding_types.items()
                }
                for node_id, binding_type in final_binding_types.items():
                    self._env.set_binding_type(node_id, binding_type)
                for node_id in region.added_side_table_keys.get("constructor_signatures", ()):
                    self._constructor_signatures[node_id] = self._constructor_signatures[
                        node_id
                    ].mapped(region.engine.zonk)
                if self_validation_enabled():
                    region.engine.assert_no_inference_vars(
                        (
                            *final_binding_types.values(),
                            *final_node_types.values(),
                            *(t for ts in final_param_types.values() for t in ts),
                        )
                    )
            else:
                # No inference variable was ever allocated, so the recorded types
                # are already final — skip zonking and the leak-check entirely.
                final_type = typ
                final_node_types = region.node_types
                final_param_types = region.function_call_param_types
            self._node_types.update(final_node_types)
            self._function_call_param_types.update(final_param_types)
            completed = True
            return final_type
        except InferenceError as exc:
            raise AglTypeError(str(exc), span=exc.span, related=exc.related) from exc
        finally:
            if not completed:
                self._rollback_region_side_tables(region)
            self._inference_region = None

    def _register_builtin_obligation(self, obligation: PendingBuiltinObligation) -> None:
        """Queue one built-in contract operation in source registration order."""
        self._active_region().finalization_obligations.append(obligation)

    def _register_trait_obligation(
        self,
        constraints: tuple[ConstraintSpec, ...],
        type_args: Mapping[str, Type],
        *,
        node_id: int,
        span: SourceSpan,
        subject: str,
        receiver_params: Collection[str] = (),
        callee: str | None = None,
        decl: int | None = None,
        reading: Type | None = None,
    ) -> None:
        """Queue *constraints* at *type_args* to be solved once the region resolves them.

        *receiver_params* are the dot-selected method's receiver type parameters, which only
        the receiver fixes; *callee* is how the source spells the function whose type
        parameters are *type_args*, when they can be given as ``callee::[…]``. *decl* is
        the declaration used, if it may be a function with hidden entries. *reading* is the
        type a ``Parse`` value made at this site reads (:meth:`_parse_reading`).

        Every instantiation site calls this once its type arguments are
        chosen, whether already concrete or still solver-owned
        representatives. A still-unresolved representative is also registered
        as a solve requirement here: ``_bound_method_type`` returns early for
        a required-only, receiver-only method value (no method-owned type
        parameter left to require-solve on its own), so this is the only
        place a receiver's own unresolved type argument (e.g. an empty
        array literal's element type) is ever required-solved. Without it,
        such an instantiation would report a spurious bound failure instead
        of "cannot infer".
        """
        if decl is not None and type_args and self._candidate is None:
            self._active_region().generic_uses.append(
                GenericUse(node_id, decl, type_args, self._need_node, self._current_givens)
            )
        if not constraints and reading is None:
            return
        engine = self._active_inference_engine()
        goals = tuple(substitute(spec.trait, type_args) for spec in constraints)
        explicit = self._take_explicit_evidence(node_id, len(goals), subject) if constraints else ()
        # A variable outside *type_args* is the caller's own rigid one (a constraint
        # substituted through an applied owner): its goal is solved against the givens.
        mentioned = set().union(*(free_type_vars(spec.trait) for spec in constraints))
        evidenced = set().union(
            *(
                free_type_vars(spec.trait)
                for spec in constraints
                if source_names_evidence(self._env.type_table.builtin_trait_kind(spec.trait))
            )
        )
        for name in sorted(mentioned & type_args.keys()):
            typ = type_args[name]
            if isinstance(typ, InferenceVarType):
                engine.require_solved(
                    typ,
                    engine.origin(
                        span,
                        role=ConstraintRole.METHOD_RECEIVER
                        if name in receiver_params
                        else ConstraintRole.EXPECTED_RESULT,
                        subject=subject,
                        type_param=name,
                        evidence_entries=name in evidenced,
                    ),
                )
        self._register_trait_goals(
            goals,
            node_id=node_id,
            span=span,
            subject=f"'{subject}'",
            explicit=explicit,
            callee_name=subject,
            callees=()
            if callee is None
            else tuple(
                _GoalCallee(callee, tuple(type_args.items()), spec.trait) for spec in constraints
            ),
            reading=reading,
        )

    def _parse_reading(self, value_type: Type) -> Type | None:
        """Return the type that a ``Parse`` value of type *value_type* reads, else ``None``."""
        if not isinstance(value_type, TraitType):
            return None
        if self._env.type_table.builtin_trait_kind(value_type) is not BuiltinTrait.PARSE:
            return None
        return value_type.type_args[0]

    def _take_explicit_evidence(
        self, node_id: int, count: int, subject: str
    ) -> tuple[Expr | None, ...]:
        """Return the ``::{…}`` entries applied at *node_id* (none if absent), one per goal."""
        holder = self._explicit_evidence.get(node_id)
        if holder is None:
            return ()
        holder.handled = True
        if len(holder.entries) != count:
            raise AglTypeError(
                f"'{subject}' takes {count} evidence "
                f"{'entry' if count == 1 else 'entries'}, but {len(holder.entries)} "
                f"{'was' if len(holder.entries) == 1 else 'were'} given.",
                span=holder.span,
            )
        return holder.entries

    @contextmanager
    def _explicit_evidence_scope(
        self,
        entries: tuple[Expr | None, ...],
        span: SourceSpan,
        node_ids: tuple[int, ...],
        subject: str,
    ) -> Iterator[None]:
        """Offer the ``::{…}`` *entries* to the registration at any of *node_ids*.

        Rejects a missing callee name or a callee found to have no constraints.
        """
        if not entries:
            yield
            return
        if not node_ids:
            raise AglTypeError(
                "Explicit evidence must follow a function or method name.", span=span
            )
        holder = _ExplicitEvidence(entries, span)
        self._explicit_evidence.update(dict.fromkeys(node_ids, holder))
        try:
            yield
            if not holder.handled:
                raise AglTypeError(
                    f"'{subject}' has no constraints, so it takes no explicit evidence.",
                    span=span,
                )
        finally:
            for node_id in node_ids:
                del self._explicit_evidence[node_id]

    def _zonk_givens(self, givens: Givens) -> Givens:
        """Resolve inferred arguments in the givens without changing their evidence slots."""
        region = self._inference_region
        if not givens.entries or region is None or not region.engine.has_variables():
            return givens
        return Givens(
            tuple(replace(given, trait=region.engine.zonk(given.trait)) for given in givens.entries)
        )

    def _register_trait_goals(
        self,
        goals: tuple[TraitType, ...],
        *,
        node_id: int,
        span: SourceSpan,
        subject: str,
        provenance: frozenset[int] = frozenset(),
        explicit: tuple[Expr | None, ...] = (),
        callee_name: str = "",
        callees: tuple[_GoalCallee, ...] = (),
        site: _GoalSite = _GoalSite.CALL,
        record: bool = True,
        first_slot: int = 0,
        reading: Type | None = None,
    ) -> None:
        """Register *goals* needed at one *site*: the single path every trait goal takes.

        A goal is solved at once if it and its givens contain no inference variables.
        Otherwise it is queued for the region's close, except in a candidate region:
        the definitive pass decides it. Goal *i* records its evidence
        (:meth:`_record_goal_site`) at the slot after the evidence-taking goals before it,
        counting from *first_slot*.
        An *explicit* entry for a goal, given to the function *callee_name*, is checked
        against the goal's trait, which it may fix by inference, and is its evidence instead
        of a solution. The *reading* of a ``Parse`` value takes the slot after all of them.
        """
        table = self._env.type_table
        givens = self._zonk_givens(self._current_givens)
        flexible_givens = any(contains_inference_var(given.trait) for given in givens.entries)
        deferred: list[_SlottedGoal] = []
        slot = first_slot
        if reading is not None:
            goals = (*goals, table.builtin_trait(BuiltinTrait.PARSE, (reading,)))
        for index, goal in enumerate(goals):
            reads = reading is not None and index == len(goals) - 1
            entry = explicit[index] if explicit and not reads else None
            slotted = _SlottedGoal(
                goal,
                slot,
                site=_GoalSite.READING
                if reads
                else _GoalSite.HOLE
                if explicit and entry is None
                else site,
                callee=callees[index] if callees and not reads else None,
                record=record,
            )
            slot += takes_evidence(goal, table)
            if entry is not None:
                self._record_explicit_evidence(slotted, entry, node_id, callee_name)
            elif flexible_givens or contains_inference_var(goal):
                deferred.append(slotted)
            else:
                self._solve_goal(slotted, givens, node_id, span, subject, provenance)
        if deferred and self._candidate is None:
            self._active_region().finalization_obligations.append(
                PendingTraitObligation(
                    goals=tuple(deferred),
                    givens=givens,
                    node_id=node_id,
                    span=span,
                    subject=subject,
                    provenance=provenance,
                )
            )

    def _require_builtin_trait(
        self,
        kind: BuiltinTrait,
        types: Sequence[Type],
        *,
        node_id: int,
        span: SourceSpan,
        subject: str,
        provenance: frozenset[int] = frozenset(),
        record: bool = True,
        site: _GoalSite = _GoalSite.CALL,
    ) -> None:
        """Require *kind* of each of *types* at one builtin-operation site.

        Without *record*, the site takes no evidence of them.
        """
        self._register_trait_goals(
            tuple(self._env.type_table.builtin_trait(kind, (typ,)) for typ in types),
            node_id=node_id,
            span=span,
            subject=subject,
            provenance=provenance,
            record=record,
            site=site,
        )

    def _require_show(
        self, typ: Type, node_id: int, span: SourceSpan, *, first_slot: int = 0
    ) -> None:
        """Record the ``Show`` evidence rendering *typ* at *node_id* needs, if not derived.

        A rendering shows *typ* by its custom instances, by the ``Show`` of each type variable
        it mentions, and by the derived way elsewhere. So a closed type records evidence only
        in a program declaring ``Show`` instances.
        """
        table = self._env.type_table
        if not (
            table.has_instances(BuiltinTrait.SHOW)
            or free_type_vars(typ)
            or contains_inference_var(typ)
        ):
            return
        self._register_trait_goals(
            (table.builtin_trait(BuiltinTrait.SHOW, (typ,)),),
            node_id=node_id,
            span=span,
            subject="Rendering",
            site=_GoalSite.RENDER,
            first_slot=first_slot,
        )

    def _record_explicit_evidence(
        self, slotted: _SlottedGoal, entry: Expr, node_id: int, callee_name: str
    ) -> None:
        """Check *entry* as the evidence of *slotted*'s goal given to *callee_name*; record it."""
        goal = slotted.goal
        if not source_names_evidence(self._env.type_table.builtin_trait_kind(goal)):
            raise AglTypeError(
                f"The evidence of builtin trait '{goal.name}' is derived; give '_' for it.",
                span=entry.span,
            )
        self._constrain_argument(
            goal,
            entry,
            role=ConstraintRole.EXPLICIT_INSTANTIATION,
            subject=callee_name,
            error_subject=f"the evidence of '{callee_name}'",
        )
        self._record_goal_site(node_id, slotted.slot, ExplicitEv(entry.node_id))

    def _finalize_trait_obligation(
        self, region: _InferenceRegion, obligation: PendingTraitObligation
    ) -> None:
        """Solve one site's queued goals against their final arguments and givens."""
        givens = self._zonk_givens(obligation.givens)
        for slotted in obligation.goals:
            self._solve_goal(
                slotted.zonked(region.engine),
                givens,
                obligation.node_id,
                obligation.span,
                obligation.subject,
                obligation.provenance,
            )

    def _unmet_error(
        self,
        component: Unreadable,
        *,
        subject: str,
        givens: Givens,
        site: _GoalSite,
        callee: _GoalCallee | None,
        node_id: int,
        span: SourceSpan,
        provenance: frozenset[int] = frozenset(),
    ) -> AglTypeError:
        """The error that reading needs *component*, whose instance does not apply."""
        if isinstance(component, UnmetNeed):
            subject = f"{subject}, because its '{component.type_var}' is 'Decodable',"
            site = _GoalSite.RENDER  # No source writes a hidden entry.
        if isinstance(component, UnboundedComponent):
            message = _unbounded_message(
                "read", component.owner, component.instance, component.needed
            )
            return self._frame_with_provenance(AglTypeError(message, span=span), set(provenance))
        message = _goal_failure_message(
            component.goal,
            component.failure,
            subject,
            self._env.type_table,
            givens,
            site=site,
            reader=self._reader(),
            callee=callee,
            spell_types=partial(self._env.spell_types_at, node_id=node_id),
            within=self._env.instance_modules,
        )
        if isinstance(component, UnmetComponent):
            message = f"{message} It is read at '${component.path}' of '{component.owner}'."
        error = AglTypeError(
            message,
            span=span,
            related=self._declaration_related(component.failure.candidates),
        )
        return self._frame_with_provenance(error, set(provenance))

    def _solve_goal(
        self,
        slotted: _SlottedGoal,
        givens: Givens,
        node_id: int,
        span: SourceSpan,
        subject: str,
        provenance: frozenset[int],
    ) -> None:
        """Solve one goal, or raise its (framed) error; record the evidence it takes."""
        table = self._env.type_table
        goal = slotted.goal
        within = self._env.instance_modules

        unmet = partial(
            self._unmet_error,
            subject=subject,
            givens=givens,
            site=slotted.site,
            callee=slotted.callee,
            node_id=node_id,
            span=span,
            provenance=provenance,
        )
        if slotted.site is _GoalSite.READING:
            self._unreadable[node_id] = unmet
            reading = ReadingRequest(goal.type_args[0])
            self._record_goal_site(
                node_id, slotted.slot, Recorded(reading, givens, self._need_node)
            )
            return
        result = solve_goal(goal, table, givens)
        if slotted.site is _GoalSite.RENDER:
            # A rendering fails nothing and takes evidence only where it runs user code.
            assert isinstance(result, Solved)
            self._record_goal_site(
                node_id,
                slotted.slot,
                Recorded(TraitRequest(goal, result), givens, self._need_node, rendering=True),
            )
            return
        if isinstance(result, Unsolved):
            error = AglTypeError(
                _goal_failure_message(
                    goal,
                    result,
                    subject,
                    table,
                    givens,
                    site=slotted.site,
                    reader=self._reader(),
                    callee=slotted.callee,
                    spell_types=partial(self._env.spell_types_at, node_id=node_id),
                    within=within,
                ),
                span=span,
                related=self._declaration_related(result.candidates),
            )
            raise self._frame_with_provenance(error, set(provenance))
        if slotted.record and takes_evidence(goal, table):
            self._unreadable.setdefault(node_id, unmet)
            self._record_goal_site(
                node_id,
                slotted.slot,
                Recorded(
                    TraitRequest(goal, result), givens, self._need_node, optional=slotted.optional
                ),
            )

    def _record_goal_site(self, node_id: int, slot: int, entry: Recorded | ExplicitEv) -> None:
        """Store *entry* as evidence slot *slot* of the occurrence at *node_id*.

        Slots are the evidence-taking entries of the callee's constraint block, in block
        order, and may be recorded in any order.
        """
        self._record_side_table_addition("goal_sites", self._goal_sites, node_id)
        self._goal_sites.setdefault(node_id, {})[slot] = entry

    def _record_node_type(self, node_id: int, typ: Type) -> None:
        """Store a node type provisionally while its inference region is open."""
        if self._inference_region is None:
            self._node_types[node_id] = typ
        else:
            self._inference_region.node_types[node_id] = typ

    def _record_function_call_param_types(
        self, node_id: int, param_types: tuple[Type, ...]
    ) -> None:
        """Store direct-call parameter types with the region that owns their variables."""
        self._active_region().function_call_param_types[node_id] = param_types

    def _infer_expr(self, expr: Expr, *, expected: Type | None) -> Type:
        """Bottom-up inference with optional top-down ``expected`` context."""
        if isinstance(expr, UnitLit):
            return UnitType()
        if isinstance(expr, IntLit):
            return IntType()
        if isinstance(expr, DecimalLit):
            return DecimalType()
        if isinstance(expr, BoolLit):
            return BoolType()
        if isinstance(expr, NullLit):
            return JsonType()
        if isinstance(expr, StringLit):
            return TextType()
        if isinstance(expr, Template):
            return self._check_template(expr)
        if isinstance(expr, VarRef):
            return self._check_varref(expr, expected=expected)
        if isinstance(expr, TypeApply):
            return self._check_type_apply(expr, expected=expected)
        if isinstance(expr, EvidenceApply):
            return self._check_evidence_apply(expr, expected=expected)
        if isinstance(expr, Call):
            return self._check_call(expr, expected=expected)
        if isinstance(expr, Lambda):
            return self._check_lambda(expr, expected=expected)
        if isinstance(expr, Block):
            return self._check_block(expr, expected=expected)
        if isinstance(expr, If):
            return self._check_if(expr, expected=expected)
        if isinstance(expr, Case):
            return self._check_case(expr, expected=expected)
        if isinstance(expr, Loop):
            return self._check_loop(expr)
        if isinstance(expr, Try):
            return self._check_try(expr, expected=expected)
        if isinstance(expr, Raise):
            return self._infer_raise(expr)
        if isinstance(expr, Return):
            return self._check_return(expr)
        if isinstance(expr, Break | Continue):
            return BottomType()
        if isinstance(expr, BinaryOp):
            return self._check_binary_op(expr)
        if isinstance(expr, OperatorRef):
            return self._check_operator_ref(expr, expected=expected)
        if isinstance(expr, UnaryNot):
            operand_type = self._check_operand(expr.operand)
            return self._when_operands_solved(
                (operand_type,),
                _BOOL_OPERANDS,
                lambda: self._judge_not(expr, operand_type),
                lambda _: BoolType(),
            )
        if isinstance(expr, UnaryNeg):
            return self._check_unary_neg(expr)
        if isinstance(expr, IsTest):
            return self._check_is_test(expr)
        if isinstance(expr, FieldAccess):
            return self._require_field_access_type(
                expr,
                self._check_field_access(expr, expected=expected),
                expected=expected,
            )
        if isinstance(expr, RecordUpdate):
            return self._check_record_update(expr, expected=expected)
        if isinstance(expr, IndexAccess):
            return self._check_index_access(expr)
        if isinstance(expr, ArrayLit):
            return self._check_array_lit(expr, expected=expected)
        if isinstance(expr, Cast):
            return self._check_cast(expr)
        return self._check_dict_lit(expr, expected=expected)

    # --- VarRef ---

    def _binding_for(self, node_id: int) -> BindingRef:
        """Return a checked binding, dereferencing a scope-created slot."""
        # Scope resolves every reference, and a slot is selected before its uses are checked.
        return cast(
            BindingRef,
            dereference_slot_binding(
                node_id,
                resolution=self._resolved.resolution,
                slot_resolution=self._slot_resolution,
            ),
        )

    def _constructor_ref_for(self, node_id: int) -> ConstructorRef | None:
        """Return a checked constructor reference, dereferencing a slot."""
        ref = dereference_slot_constructor_ref(
            node_id,
            resolution=self._resolved.resolution,
            constructor_refs=self._resolved.constructor_refs,
            slot_constructor_refs=self._slot_constructor_refs,
        )
        return None if ref is None else self._constructors.normalize_constructor_ref(ref)

    def _constructor_signature(
        self, ref: VarRef, ctor_ref: ConstructorRef, span: SourceSpan, *, applied: bool = False
    ) -> tuple[ConstructorRef, ConstructorSignature]:
        """Return the signature of the constructor *ctor_ref* that *ref* spells.

        An applied owner ``Owner[A]::Member`` selects the member at those
        arguments. A constructor spelled through an alias records the
        declaration it constructs for lowering. An ``@opaque`` record's
        constructor is rejected here, for value and call uses alike.
        """
        selected, sig = selected_constructor_signature(
            self._env, ref, ctor_ref, span, type_vars=self._current_type_vars, applied=applied
        )
        self._constructors.reject_opaque_constructor(sig.result_template, span)
        if sig.result_template.decl_id != ctor_ref.owner_decl_node_id:
            self._record_selected_constructor_ref(
                ref.node_id, ConstructorRef.for_nominal(sig.result_template)
            )
        return selected, sig

    def _live_builtin_signature(self, template: FunctionType) -> FunctionType:
        """Return *template* with every builtin nominal on this program's contracts.

        A ``builtin def``'s header names the standard library's own
        declarations. A program that declares its own ``builtin`` of one of
        those names owns the values the host mints for it
        (``lower.lowerer.builtin_nominals_from_declarations``), so every
        parameter and the result are re-pointed onto the selected
        declarations before the signature types a reference.
        """
        return FunctionType(
            params=tuple(
                transform_type(param, self._env.type_table.on_live_builtin)
                for param in template.params
            ),
            result=transform_type(template.result, self._env.type_table.on_live_builtin),
        )

    def _builtin_value_template(self, signature: FunctionSignature) -> FunctionType:
        """Build a required-parameter signature over the live host contracts."""
        return self._live_builtin_signature(
            FunctionType(
                params=tuple(param.type for param in signature.params if not param.has_default),
                result=signature.result,
            )
        )

    def _builtin_value_type(
        self,
        ref: BindingRef,
        *,
        node_id: int,
        span: SourceSpan,
        expected: Type | None,
        explicit_target: Type | None = None,
    ) -> FunctionType:
        """Specialize a runtime builtin reference as its defaulted eta closure."""
        kind = BUILTIN_CALL_NAMES.get(ref.name)
        signature = self._env.function_signature_of(ref.decl_node_id)
        template = self._builtin_value_template(signature)
        engine = self._active_inference_engine()

        target = explicit_target
        if target is None and kind in {BuiltinKind.ASK, BuiltinKind.EXEC}:
            target = expected.result if isinstance(expected, FunctionType) else None
        if target is None and kind is BuiltinKind.ASK_REQUEST:
            target = TextType()

        if isinstance(target, InferenceVarType):
            # Only an ask/exec result target is an inference variable.
            self._defer_builtin_default(target, span, ref.name)

        concrete: FunctionType
        if signature.type_params:
            if target is not None:
                concrete = substitute(template, {signature.type_params[0]: target})
                type_args: Mapping[str, Type] = {signature.type_params[0]: target}
            else:
                instantiation = engine.instantiate(signature.type_params, ())
                concrete = substitute(template, instantiation.variables)
                type_args = instantiation.variables
                for type_param in signature.type_params:
                    variable = instantiation.variables[type_param]
                    if kind is BuiltinKind.ASK or kind is BuiltinKind.EXEC:
                        self._defer_builtin_default(variable, span, ref.name)
                    engine.require_solved(
                        variable,
                        engine.origin(
                            span,
                            role=ConstraintRole.EXPECTED_RESULT,
                            subject=ref.name,
                            type_param=type_param,
                        ),
                    )
            self._register_trait_obligation(
                signature.constraints, type_args, node_id=node_id, span=span, subject=ref.name
            )
        else:
            concrete = template
        if kind in {BuiltinKind.PRINT, BuiltinKind.RENDER}:
            self._require_show(concrete.params[0], node_id, span)

        if expected is not None:
            engine.complete_from_context(
                concrete,
                expected,
                engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=ref.name),
            )

        if kind is not None:
            # An ask-request target is always set above.
            contract_target = (
                cast(Type, target) if kind is BuiltinKind.ASK_REQUEST else concrete.result
            )
            self._builtins.check_value(
                kind,
                node_id=node_id,
                target_type=contract_target,
                result_type=concrete.result,
                span=span,
                receiver_type=concrete.params[0] if ref.is_method else None,
            )
        return concrete

    def _check_varref(self, node: VarRef, *, expected: Type | None = None) -> Type:
        # Constructor references, qualified or bare, share one scope result.
        if (ctor_ref := self._constructor_ref_for(node.node_id)) is not None:
            ctor_ref, ctor_sig = self._constructor_signature(node, ctor_ref, node.span)
            if ctor_sig.type_params or isinstance(ctor_sig.result_template, TraitType):
                return self._constructors.check_generic_constructor_as_value(
                    ctor_ref=ctor_ref,
                    node_id=node.node_id,
                    span=node.span,
                    expected=expected,
                    sig=ctor_sig,
                )
            return self._constructors.check_constructor_as_value(
                owner=ctor_sig.result_template, span=node.span, expected=expected
            )
        ref = self._binding_for(node.node_id)
        if ref.kind is BinderKind.instance_binding:
            return self._instance_value_type(node, ref, expected)
        typ = self._require_binding_type(ref, node.span)
        if ref.kind is BinderKind.function_binding and ref.is_builtin:
            return self._builtin_value_type(
                ref,
                node_id=node.node_id,
                span=node.span,
                expected=expected,
            )
        # Every generic function occurrence receives fresh flexible variables.
        # They remain local to the enclosing expression region, so a higher-order
        # call can connect this occurrence to evidence from its other arguments.
        if ref.kind is BinderKind.function_binding:
            sig = self._env.get_function_signature_by_node_id(ref.decl_node_id)
            if sig is not None and sig.type_params:
                engine = self._active_inference_engine()
                instantiation = engine.instantiate(sig.type_params, ())
                concrete = substitute(sig.value_type, instantiation.variables)
                result = self._candidate_generic_result(
                    callee_declaration_id=ref.decl_node_id,
                    type_args=tuple(instantiation.variables[name] for name in sig.type_params),
                    result=concrete.result,
                    span=node.span,
                )
                concrete = FunctionType(params=concrete.params, result=result)
                for type_param in sig.type_params:
                    engine.require_solved(
                        instantiation.variables[type_param],
                        engine.origin(
                            node.span,
                            role=ConstraintRole.EXPECTED_RESULT,
                            subject=ref.name,
                            type_param=type_param,
                        ),
                    )
                self._register_trait_obligation(
                    sig.constraints,
                    instantiation.variables,
                    node_id=node.node_id,
                    span=node.span,
                    subject=ref.name,
                    decl=ref.decl_node_id,
                )
                if expected is not None:
                    engine.complete_from_context(
                        concrete,
                        expected,
                        engine.origin(
                            node.span, role=ConstraintRole.EXPECTED_RESULT, subject=ref.name
                        ),
                    )
                self._set_generic_function_expr_result_dependencies(
                    node.node_id, self._generic_function_result_dependencies(sig)
                )
                if ref.decl_node_id in self._candidate_records:
                    self._set_inferred_return_expr_provenance(node.node_id, {ref.decl_node_id})
                else:
                    self._set_inferred_return_expr_provenance(
                        node.node_id,
                        self._inferred_return_binding_provenance.get(ref.decl_node_id, set()),
                    )
                return concrete
        if isinstance(typ, FunctionType):
            self._set_generic_function_expr_result_dependencies(
                node.node_id,
                self._generic_function_binding_result_dependencies.get(ref.decl_node_id, ()),
            )
        if ref.decl_node_id in self._candidate_records:
            self._set_inferred_return_expr_provenance(node.node_id, {ref.decl_node_id})
        else:
            self._set_inferred_return_expr_provenance(
                node.node_id,
                self._inferred_return_binding_provenance.get(ref.decl_node_id, set()),
            )
        return typ

    def _active_region(self) -> _InferenceRegion:
        """Return the region of the expression being checked; callers run inside ``_check_expr``."""
        return cast(_InferenceRegion, self._inference_region)

    def _active_inference_engine(self) -> InferenceEngine:
        """Return the solver for the expression region currently being checked."""
        return self._active_region().engine

    def _when_solved[R](
        self, types: Sequence[Type], judge: Callable[..., R], otherwise: Callable[[], R]
    ) -> R:
        """Judge *types* once none has an unresolved part; a candidate pass defers to ``otherwise``.

        Outside any region the types hold no variables, so the judge runs directly.
        """
        if self._inference_region is None:
            return judge(*types)
        engine = self._inference_region.engine

        def judge_resolved(*given: Type) -> R:
            return judge(*(engine.zonk(typ) for typ in given))

        return engine.when_solved(types, judge_resolved, otherwise)

    def _fresh_variable(self) -> InferenceVarType:
        """Allocate a variable in the active region's solver."""
        return self._active_inference_engine().fresh()

    def _candidate_generic_result(
        self,
        *,
        callee_declaration_id: int,
        type_args: tuple[Type, ...],
        result: Type,
        span: SourceSpan,
    ) -> Type:
        """Delay a provisional generic result until its uniform edge is closed."""
        candidate = self._candidate
        if candidate is None:
            self._require_uniform_recursion(callee_declaration_id, type_args, span)
            return result
        if callee_declaration_id not in candidate.session.provisional_declaration_ids:
            return result
        delayed = self._active_inference_engine().fresh()
        candidate.session.record_generic_edge(
            caller_declaration_id=candidate.declaration_id,
            callee_declaration_id=callee_declaration_id,
            type_args=type_args,
            result=delayed,
            span=span,
        )
        return delayed

    def _require_uniform_recursion(
        self, callee_declaration_id: int, type_args: tuple[Type, ...], span: SourceSpan
    ) -> None:
        """Make an authoritative-pass call within the checked function's recursive group uniform.

        The candidate pass skips lambdas whose parameter types need an unresolved callee, so
        a call hidden there reaches only this pass; it must pass the caller's own type
        parameters unchanged.
        """
        caller = self._checked_candidate
        if caller is None or callee_declaration_id not in caller.recursive_group:
            return
        callee = self._candidate_records[callee_declaration_id]
        rigid = tuple(TypeVarType(name) for name in caller.signature.type_params)
        if len(type_args) != len(rigid):
            raise non_uniform_recursion_error(caller.name, callee.name, span)
        engine = self._active_inference_engine()
        origin = engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=callee.name)
        try:
            for type_arg, expected in zip(type_args, rigid, strict=True):
                engine.unify(type_arg, expected, origin)
        except InferenceError as exc:
            raise non_uniform_recursion_error(caller.name, callee.name, span) from exc
        if not all(map(same_identity, map(engine.zonk, type_args), rigid)):
            raise non_uniform_recursion_error(caller.name, callee.name, span)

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
        named: bool = True,
    ) -> Type:
        """Check ``arg_expr`` against ``slot_type`` and register the right constraint.

        A flexible slot or argument type is unified into the active inference region;
        a fully concrete position falls back to ordinary assignability. *named* says
        *subject* is a name rather than a description.

        A candidate pass leaves a flexible argument of a constructor field unconstrained
        when other types widen to the field's concrete type, as :meth:`_assert_assignable`
        does. A value widening to *widens_to*, the type the context fixes a flexible slot
        to, flows into the slot as that type. With *solved_context*, the argument is
        checked against what the context has solved of the slot.
        """
        flexible = contains_inference_var(slot_type)
        if widens_to is not None:
            argument_type = self._check_expr(arg_expr, expected=widens_to)
            if argument_type != widens_to:
                self._assert_assignable_from(argument_type, widens_to, arg_expr.span, arg_expr)
                engine = self._active_inference_engine()
                origin = engine.origin(arg_expr.span, role=role, subject=subject, named=named)
                engine.unify(widens_to, slot_type, origin)
                return argument_type
        hint = slot_type
        if flexible:
            engine = self._active_inference_engine()
            hint = engine.expectation(
                slot_type,
                keep_params=self._reads_parameter_types(arg_expr),
                partless=_is_empty_literal(arg_expr),
            )
            if solved_context and hint is slot_type:
                # Only a widening needs the solved type: a hint without one stays flexible,
                # so that the value keeps its own aliases.
                solved = engine.zonk(slot_type)
                if any(
                    has_widening_sources(self._env.type_table, node)
                    for node in iter_distinct_types(solved)
                ):
                    hint = solved
        if widens_to is None:
            argument_type = (
                self._check_flowing(arg_expr, hint)
                if flexible
                else self._check_expr(arg_expr, expected=hint)
            )
        if flexible or contains_inference_var(argument_type):
            engine = self._active_inference_engine()
            if role is ConstraintRole.CONSTRUCTOR_FIELD and engine.candidate:
                expected = engine.structure(slot_type)
                if not contains_inference_var(expected) and has_widening_sources(
                    self._env.type_table, expected
                ):
                    return argument_type
            try:
                engine.unify(
                    argument_type,
                    slot_type,
                    engine.origin(arg_expr.span, role=role, subject=subject, named=named),
                )
            except InferenceError as exc:
                expected, got = engine.positions(slot_type), engine.positions(argument_type)
                if (solved_context or isinstance(arg_expr, Lambda)) and not (
                    contains_inference_var(expected) or contains_type_var(expected)
                ):
                    # Checking against what is expected reports where the value departs
                    # from it: in a lambda's body, or in a literal of a known field.
                    checked = self._check_expr(arg_expr, expected=expected)
                    self._assert_assignable_from(checked, expected, arg_expr.span, arg_expr)
                raise _InferenceConstraintError(error_subject, expected, got, original=exc) from exc
        else:
            self._assert_assignable_from(argument_type, slot_type, arg_expr.span, arg_expr)
        return argument_type

    def _constrain_polymorphic_argument(
        self,
        template: Type,
        scheme: MemberScheme,
        variables: Mapping[str, Type],
        arg_expr: Expr,
        *,
        subject: str,
        error_subject: str,
    ) -> tuple[Type, MemberScheme]:
        """Check the argument of a trait member with type parameters or constraints of its own.

        The argument must be a lambda or a declared-function reference, possibly applied to
        type arguments or evidence, so that it can be given the member's evidence at each
        call. It is checked with the member's type parameters rigid, renamed apart from those
        in scope and from the free variables of the trait's arguments, and its constraints added
        to the givens; they must not leak into the trait's own arguments. *template* is the
        member's type over the trait's parameters, which *variables* instantiates in the same
        substitution that renames the member's own parameters, so none is captured. Returns the
        type the argument was checked against and the scheme over the renamed parameters.
        """
        if not self._is_function_literal_or_reference(arg_expr):
            raise AglTypeError(
                f"The argument for member '{subject}' of {error_subject} must be a lambda or a "
                "function reference, as the member has type parameters or constraints of its "
                "own.",
                span=arg_expr.span,
            )
        engine = self._active_inference_engine()
        taken = self._current_type_vars.union(
            *(free_type_vars(engine.zonk(arg), alias_args=True) for arg in variables.values())
        )
        skolems = {name: TypeVarType(fresh_type_var(name, taken)) for name in scheme.type_params}
        instance = {**variables, **skolems}
        own = tuple(spec.substituted(instance) for spec in scheme.constraints)
        rigid = {skolem.name for skolem in skolems.values()}
        self._record_member_evidence_base(arg_expr.node_id, len(self._current_constraints))
        checked = substitute(template, instance)
        with self._declaration_scope(
            (*self._current_type_vars, *rigid), (*self._current_constraints, *own)
        ):
            try:
                self._constrain_argument(
                    checked,
                    arg_expr,
                    role=ConstraintRole.CONSTRUCTOR_FIELD,
                    subject=subject,
                    error_subject=error_subject,
                )
            except AglTypeError as exc:
                # A renamed parameter is spelled as no source writes it: say what it stands for.
                exc.related = (
                    *exc.related,
                    *(
                        (
                            f"'{skolem.name}' is the type parameter '{name}' of member "
                            f"'{subject}', renamed apart from the '{name}' in scope.",
                            arg_expr.span,
                        )
                        for name, skolem in skolems.items()
                        if skolem.name != name
                    ),
                )
                raise
        if any(
            rigid & free_type_vars(engine.zonk(arg), alias_args=True) for arg in variables.values()
        ):
            raise AglTypeError(
                f"The argument for member '{subject}' makes a type argument of {error_subject} "
                f"depend on a type parameter of '{subject}' itself, which stands for a different "
                "type at each call.",
                span=arg_expr.span,
            )
        return checked, MemberScheme(tuple(skolem.name for skolem in skolems.values()), own)

    def _is_function_literal_or_reference(self, expr: Expr) -> bool:
        """Whether *expr* is a lambda or a reference to a declared function, applied or not."""
        match expr:
            case Lambda():
                return True
            case TypeApply(expr=inner) | EvidenceApply(expr=inner):
                return self._is_function_literal_or_reference(inner)
            case VarRef():
                binding = self._binding_for(expr.node_id)
                return (
                    self._constructor_ref_for(expr.node_id) is None
                    and binding.kind is BinderKind.function_binding
                )
            case _:
                return False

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
        decl: int | None = None,
    ) -> tuple[Type, Mapping[str, Type]]:
        """Freshen a generic constructor value in the active expression region.

        *constraints* (a trait's supertraits) are queued as obligations at *node_id*, as is
        the reading of a ``Parse`` value.

        *all_defaulted* extends the nullary-constructor rule: a
        field-bearing constructor whose fields all have declared defaults
        stays bare (constructs immediately) exactly like a fieldless one.

        Returns the value's type and the variables that instantiate *type_params*.
        """
        engine = self._active_inference_engine()
        instantiation = engine.instantiate(type_params, (*field_templates, result_template))
        for type_param in type_params:
            engine.require_solved(
                instantiation.variables[type_param],
                engine.origin(
                    span,
                    role=ConstraintRole.EXPECTED_RESULT,
                    subject=subject,
                    type_param=type_param,
                ),
            )
        result = instantiation.templates[-1]
        self._register_trait_obligation(
            constraints,
            instantiation.variables,
            node_id=node_id,
            span=span,
            subject=subject,
            decl=decl,
            reading=self._parse_reading(result),
        )
        concrete: Type = (
            FunctionType(params=instantiation.templates[:-1], result=result)
            if field_templates and not all_defaulted
            else result
        )
        if expected is not None:
            engine.complete_from_context(
                concrete,
                expected,
                engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=subject),
            )
        return concrete, instantiation.variables

    def _zonk_constructor_owner[N: RecordType | EnumType | ExceptionType | TraitType](
        self, owner: N
    ) -> N:
        """Resolve a nominal owner before a constructor-side TypeTable lookup."""
        owner = self._active_inference_engine().zonk(owner)
        assert not (self_validation_enabled() and contains_inference_var(owner)), (
            "TypeTable received a constructor owner with flexible type arguments"
        )
        return owner

    def _instance_value_type(self, node: VarRef, ref: BindingRef, expected: Type | None) -> Type:
        """Type a reference to a named instance: its head, generalized over its parameters.

        The header gives the type, so no body is read: the instance's type parameters are
        instantiated per occurrence and its context becomes obligations, as for a
        constrained generic declaration.
        """
        instance = self._env.type_table.instance_declared_at(ref.decl_node_id)
        assert instance is not None
        value_type, _variables = self._instantiate_generic_constructor_value(
            type_params=instance.type_params,
            field_templates=(),
            result_template=instance.head,
            constraints=instance.context,
            node_id=node.node_id,
            span=node.span,
            expected=expected,
            subject=ref.name,
            decl=ref.decl_node_id,
        )
        return value_type

    def _apply_explicit_type_args(
        self,
        node: TypeApply,
        ref_node: VarRef,
        ref: BindingRef,
        type_params: tuple[str, ...],
        constraints: tuple[ConstraintSpec, ...],
        head: Type | None = None,
    ) -> dict[str, Type]:
        """Resolve the explicit type arguments of *node* for the declaration *ref* names.

        Returns the substitution of *type_params*, at which the declaration's *constraints*
        become obligations of the reference *ref_node*. *head* is the type of the value
        referred to, where it is an instance's.
        """
        subst = self._resolve_explicit_type_args(
            owner_name=ref.name, type_params=type_params, type_args=node.type_args, span=node.span
        )
        self._register_trait_obligation(
            constraints,
            subst,
            node_id=ref_node.node_id,
            span=node.span,
            subject=ref.name,
            decl=ref.decl_node_id,
            reading=None
            if head is None or not type_params
            else self._parse_reading(substitute(head, subst)),
        )
        return subst

    def _check_instance_type_apply(
        self, node: TypeApply, ref_node: VarRef, ref: BindingRef
    ) -> Type:
        """Type ``instance::[T…]``: the head at the explicit arguments, the context obligations."""
        instance = self._env.type_table.instance_declared_at(ref.decl_node_id)
        assert instance is not None
        subst = self._apply_explicit_type_args(
            node, ref_node, ref, instance.type_params, instance.context, head=instance.head
        )
        head = substitute(instance.head, subst)
        self._record_node_type(ref_node.node_id, head)
        return head

    def _require_binding_type(self, ref: BindingRef, span: SourceSpan) -> Type:
        """Return the type of the binding *ref* read at *span*."""
        typ = self._env.resolve_binding(ref)
        if typ is None and self._candidate is not None:
            # During candidate discovery a top-level value binding is left untyped
            # when it reads a function whose return type is still being inferred in
            # this component (see ``_seed_candidate_visible_bindings``). Such a body
            # cannot be inferred best-effort; ask for an annotation rather than
            # crashing. The authoritative pass types the binding once signatures
            # are concrete.
            raise AglTypeError(
                f"Cannot infer return type: binding '{ref.name}' depends on a function whose "
                "return type is still being inferred. Add a return type annotation.",
                span=span,
            )
        # Outside candidate discovery every value binding is typed before its uses.
        return cast(Type, typ)

    # --- Explicit value-position type application ---

    def _resolve_explicit_type_args(
        self,
        *,
        owner_name: str,
        type_params: tuple[str, ...],
        type_args: tuple[TypeExpr, ...],
        span: SourceSpan,
    ) -> dict[str, Type]:
        if len(type_args) != len(type_params):
            raise _type_argument_count_error(owner_name, len(type_params), len(type_args), span)
        return {
            p: self._env.resolve_type_expr(ta, span=span, type_vars=self._current_type_vars)
            for p, ta in zip(type_params, type_args)
        }

    def _check_type_apply(self, node: TypeApply, *, expected: Type | None) -> Type:
        # A constructor used as a value with explicit type arguments
        # (e.g. ``some::[int]``; qualified refs use ``Option[int]::none``): delegate to the
        # constructor checker, which instantiates the constructor with the
        # supplied type arguments and returns a function value (payload) or
        # the constructed nominal value (nullary variant).
        # Only a variant qualified by its owning enum carries the type arguments
        # on the qualifier (``Box[T]::wrap``).  A qualifier on a record or
        # exception constructor is a scope or module route, not a type, so it
        # applies its arguments exactly as the unqualified spelling does.
        if (
            isinstance(node.expr, VarRef)
            and (ctor_ref := self._constructor_ref_for(node.expr.node_id)) is not None
        ):
            typ = self._constructors.check_constructor_type_apply(
                ref=node.expr,
                ctor_ref=ctor_ref,
                type_args=node.type_args,
                span=node.span,
                expected=expected,
            )
            self._record_node_type(node.expr.node_id, typ)
            return typ
        if isinstance(node.expr, FieldAccess):
            return self._require_field_access_type(
                node.expr,
                self._check_specialized_field_access(node.expr, type_args=node.type_args),
                expected=expected,
                type_args=node.type_args,
            )

        if not isinstance(node.expr, VarRef):
            raise _value_type_arguments_error(node.expr, len(node.type_args), node.span)

        ref = self._binding_for(node.expr.node_id)
        if ref.kind is BinderKind.instance_binding:
            return self._check_instance_type_apply(node, node.expr, ref)
        if ref.kind is not BinderKind.function_binding:
            raise _type_argument_count_error(ref.name, 0, len(node.type_args), node.span)

        sig = self._env.function_signature_of(ref.decl_node_id)
        builtin_kind = (
            BUILTIN_CALL_NAMES.get(ref.name)
            if ref.is_builtin and ref.kind is BinderKind.function_binding
            else None
        )
        if builtin_kind is not None and sig.type_params:
            if len(node.type_args) != 1:
                raise _type_argument_count_error(ref.name, 1, len(node.type_args), node.span)
            target = self._env.resolve_type_expr(
                node.type_args[0], span=node.span, type_vars=self._current_type_vars
            )
            self._record_explicit_builtin_target(node.expr.node_id, target)
            builtin_type = self._builtin_value_type(
                ref,
                node_id=node.expr.node_id,
                span=node.span,
                expected=expected,
                explicit_target=target,
            )
            self._record_node_type(node.expr.node_id, builtin_type)
            return builtin_type
        if not sig.type_params:
            raise _type_argument_count_error(ref.name, 0, len(node.type_args), node.span)

        subst = self._apply_explicit_type_args(
            node, node.expr, ref, sig.type_params, sig.constraints
        )
        concrete = substitute(sig.value_type, subst)
        concrete = FunctionType(
            params=concrete.params,
            result=self._candidate_generic_result(
                callee_declaration_id=ref.decl_node_id,
                type_args=tuple(subst[name] for name in sig.type_params),
                result=concrete.result,
                span=node.span,
            ),
        )
        self._record_node_type(node.expr.node_id, concrete)
        self._set_generic_function_expr_result_dependencies(
            node.node_id, self._generic_function_result_dependencies(sig)
        )
        self._set_inferred_return_expr_provenance(
            node.node_id,
            {ref.decl_node_id} if ref.decl_node_id in self._candidate_records else set(),
        )
        return concrete

    # --- Cast ---

    def _check_cast(self, node: Cast) -> Type:
        source_type = self._check_operand(node.expr)
        target_type = self._env.resolve_type_expr(
            node.target_type, span=node.span, type_vars=self._current_type_vars
        )
        table = self._env.type_table
        kind = as_cast_classification(source_type, target_type, table)
        generic_show = not node.test_only or isinstance(target_type, (TextType, TypeVarType))
        if kind is CastKind.STATIC_ERROR and self._has_own_parse(source_type, target_type):
            kind = CastKind.GENERIC
        if kind is CastKind.GENERIC:
            # First, as it reports why ``parse`` fails, where that says more.
            self._record_generic_cast_evidence(node, source_type, target_type, generic_show)
            if _reads_generically(source_type, target_type) and not self._reads_by_parse(
                source_type, target_type
            ):
                # Only for its diagnostic: the terms take each parameter's evidence. A bare
                # type parameter read from ``text`` needs no more than to be parsed.
                parsed = isinstance(source_type, TextType) and isinstance(target_type, TypeVarType)
                self._require_builtin_trait(
                    BuiltinTrait.PARSE if parsed else BuiltinTrait.DECODABLE,
                    (target_type,),
                    node_id=node.node_id,
                    span=node.span,
                    subject="A cast",
                    record=False,
                    site=_GoalSite.CAST,
                )
        parses = self._require_cast_parse(node, source_type, target_type, kind)
        if parses:
            kind = CastKind.FALLIBLE
        elif kind is not CastKind.GENERIC:
            self._reject_conversion(source_type, target_type, kind, node.span, exprs=(node.expr,))
        if not parses and kind == CastKind.FALLIBLE and decode_source_of(source_type) is not None:
            self._require_builtin_trait(
                BuiltinTrait.DECODABLE,
                (target_type,),
                node_id=node.node_id,
                span=node.span,
                subject="A cast",
            )
        self._record_cast_spec(
            node.node_id,
            CastSpec(
                target_type=target_type,
                kind=kind,
                parses=parses,
                generic_show=generic_show,
            ),
        )
        renders_source = kind is CastKind.TOTAL_RENDER or (
            not node.test_only
            and (
                kind is CastKind.NOMINAL_DOWNCAST
                or (kind is CastKind.TOTAL_JSON and self._reaches_exception(source_type))
                or (kind is CastKind.FALLIBLE and decode_source_of(source_type) is None)
            )
        )
        if renders_source:
            self._require_show(source_type, node.node_id, node.span)
        elif (
            kind is CastKind.FALLIBLE and isinstance(source_type, JsonType) and source_type.aliases
        ):
            # Only a custom instance of an alias shows a ``json`` source its own way; the
            # decoding's descriptor takes the first slot.
            self._require_show(source_type, node.node_id, node.span, first_slot=1)
        if not node.test_only:
            return target_type
        return self._env.type_table.option_handle(target_type)

    def _reaches_exception(self, source: Type) -> bool:
        """Whether *source*, which converts to ``json``, may hold an exception.

        One declared where this module cannot see it may have a field without a JSON form.
        Of the types converting to ``json``, just those reaching an exception fail the
        structure of ``Decodable``.
        """
        return not satisfies(source, BuiltinTrait.DECODABLE, self._env.type_table, None)

    def _has_own_parse(self, source: Type, target: Type) -> bool:
        """Whether ``source as target``, mentioning type variables, may read ``text`` by a
        ``parse`` the target has of its own: by an instance or a constraint, not derived.

        A bare type variable may be ``text``. A closed target of a ``text`` source is none of
        these: it is read statically.
        """
        if not (
            isinstance(source, TypeVarType)
            or (isinstance(source, TextType) and free_type_vars(target))
        ):
            return False
        solved = self._solve_parse(target)[1]
        return isinstance(solved, Solved) and (
            solved.instance is not None or solved.given is not None
        )

    def _reads_by_parse(self, source: Type, target: Type) -> bool:
        """Whether the generic cast of *source* into *target* needs no ``Decodable`` target.

        It reads by the target's ``Parse`` under the current givens, from a ``text`` source, or
        from a bare type variable, which may be ``text``, where no types for the variables of
        *target* make it ``Decodable``.
        """
        if not isinstance(source, TextType):
            if not isinstance(source, TypeVarType):
                return False
            # ``text`` stands for every data type: it is ``Hashable``, so it fills any ``dict`` key.
            table = self._env.type_table
            data = substitute(target, dict.fromkeys(free_type_vars(target), TextType()))
            goal = table.builtin_trait(BuiltinTrait.DECODABLE, (data,))
            if isinstance(solve_goal(goal, table, NO_GIVENS), Solved):
                return False
        goal, solved, givens = self._solve_parse(target)
        return isinstance(solved, Solved) and not isinstance(
            self._trial_evidence(TraitRequest(goal, solved), givens), Unreadable
        )

    def _solve_parse(self, target: Type) -> tuple[TraitType, Solved | Unsolved, Givens]:
        """Solve the ``Parse`` goal of *target* under the current givens."""
        table = self._env.type_table
        goal = table.builtin_trait(BuiltinTrait.PARSE, (target,))
        givens = self._zonk_givens(self._current_givens)
        return goal, solve_goal(goal, table, givens), givens

    def _record_generic_cast_evidence(
        self, node: Cast, source: Type, target: Type, needs_show: bool
    ) -> None:
        """Record the terms and evidence needed by a generic cast."""
        # Optional casts only render when their target can be text; failures need no raw value.
        if needs_show:
            self._require_builtin_trait(
                BuiltinTrait.SHOW, (source,), node_id=node.node_id, span=node.span, subject="A cast"
            )
        givens = self._zonk_givens(self._current_givens)
        for slot, typ in enumerate((source, target), start=1):
            self._record_goal_site(
                node.node_id, slot, Recorded(TermRequest(typ), givens, self._need_node)
            )
        if not isinstance(source, (TextType, TypeVarType)):
            return
        goal, solved, givens = self._solve_parse(target)
        table = self._env.type_table
        # A closed target without a reading fails the cast if the source is ``text`` when it
        # runs. One mentioning type variables is reported here where the cast's requirement
        # reports nothing, as it is ``Decodable``, or where the source is ``text`` and its
        # ``Parse`` says why.
        open_target = bool(free_type_vars(target))
        has_data = open_target and isinstance(
            solve_goal(table.builtin_trait(BuiltinTrait.DECODABLE, (target,)), table, givens),
            Solved,
        )
        required = has_data or (open_target and isinstance(source, TextType))
        component: Unreadable | None = None
        if isinstance(solved, Solved):
            term = self._trial_evidence(TraitRequest(goal, solved), givens)
            if not isinstance(term, Unreadable):
                # Building may still fail, by what instances infer or render.
                self._solve_goal(
                    _SlottedGoal(goal, 3, site=_GoalSite.CAST, optional=not open_target),
                    givens,
                    node.node_id,
                    node.span,
                    "A cast",
                    frozenset(),
                )
                return
            component = term
        elif not (solved.via or solved.failure is GoalFailure.AMBIGUOUS):
            required = has_data
        if not required:
            return
        if component is not None:
            raise self._unmet_error(
                component,
                subject="A cast",
                givens=givens,
                site=_GoalSite.CAST,
                callee=None,
                node_id=node.node_id,
                span=node.span,
            )
        self._solve_goal(
            _SlottedGoal(goal, 3, site=_GoalSite.CAST),
            givens,
            node.node_id,
            node.span,
            "A cast",
            frozenset(),
        )

    def _reject_conversion(
        self,
        source_type: Type,
        target_type: Type,
        kind: CastKind,
        span: SourceSpan,
        *,
        exprs: tuple[Expr, ...],
    ) -> None:
        """Raise the diagnostic of a cast whose *kind* is ``STATIC_ERROR``."""
        if kind == CastKind.STATIC_ERROR:
            # A rejected `as json` can usually name the culprit — the non-data
            # type reached, or the declaration field carrying it.
            obstacle = (
                self._env.type_table.json_representation_obstacle(source_type)
                if isinstance(target_type, JsonType)
                else None
            )
            detail = "" if obstacle is None else f": {obstacle}"
            error = AglTypeError(
                f"Cannot cast '{source_type!r}' to '{target_type!r}'{detail}.",
                span=span,
            )
            raise self._frame_inferred_return_error(error, exprs=exprs) from error

    def _require_cast_parse(
        self, node: Cast, source_type: Type, target_type: Type, kind: CastKind
    ) -> bool:
        """Whether the cast of *kind* reads by ``Parse``; if so, require its evidence.

        It reads by ``Parse`` where a ``text`` source does not convert by itself into a closed
        target that has its own ``parse`` or holds a value read by one. Other casts decode by
        structure. Raises where an instance matches and cannot be applied.
        """
        if not isinstance(source_type, TextType) or free_type_vars(target_type):
            return False
        if kind not in (CastKind.FALLIBLE, CastKind.STATIC_ERROR):
            return False
        goal, solved, givens = self._solve_parse(target_type)
        if isinstance(solved, Solved):
            unmet = partial(
                self._unmet_error,
                subject="A cast",
                givens=givens,
                site=_GoalSite.CAST,
                callee=None,
                node_id=node.node_id,
                span=node.span,
            )
            # A derived reading makes no cast valid, and is ``Decodable``'s where it is plain.
            if not self._reads_by_parts(TraitRequest(goal, solved), givens, unmet):
                return False
        elif not (solved.via or solved.failure is GoalFailure.AMBIGUOUS):
            # An instance that fails, or several that match, is no reason to decode: the goal
            # reports it.
            return False
        self._solve_goal(
            _SlottedGoal(goal, 0, site=_GoalSite.CAST),
            givens,
            node.node_id,
            node.span,
            "A cast",
            frozenset(),
        )
        return True

    # --- Call dispatch ---

    def _check_call(self, node: Call, *, expected: Type | None) -> Type:
        """Dispatch a Call node to the appropriate checker."""
        holes = self._partial_hole_indices(node)
        subject, callee_ids = _evidence_occurrence(node.callee)
        with self._explicit_evidence_scope(
            node.evidence, node.span, (node.node_id, *callee_ids) if callee_ids else (), subject
        ):
            return self._check_call_dispatch(node, expected=expected, hole_indices=holes)

    def _check_evidence_apply(self, node: EvidenceApply, *, expected: Type | None) -> Type:
        """Check a callee value with explicit evidence, ``f::{…}``, that is not called."""
        subject, callee_ids = _evidence_occurrence(node.expr)
        with self._explicit_evidence_scope(node.entries, node.span, callee_ids, subject):
            return self._check_expr(node.expr, expected=expected)

    @staticmethod
    def _partial_hole_indices(node: Call) -> dict[int, int]:
        holes = [
            expr
            for expr in (*node.args, *(arg.value for arg in node.named_args))
            if isinstance(expr, Placeholder)
        ]
        if all(hole.index is None for hole in holes):
            return {hole.node_id: index for index, hole in enumerate(holes)}
        return {hole.node_id: hole.index - 1 for hole in holes if hole.index is not None}

    @staticmethod
    def _call_result_type(
        params: tuple[ParamSpec, ...],
        result: Type,
        binding: tuple[CallArg | None, ...],
        hole_indices: Mapping[int, int],
    ) -> Type:
        if not hole_indices:
            return result
        # Binding places every hole at a parameter; hole indices form a permutation.
        hole_types = {
            hole_indices[bound_expr.node_id]: spec.type
            for spec, bound_expr in zip(params, binding)
            if isinstance(bound_expr, Placeholder)
        }
        return FunctionType(
            params=tuple(hole_types[index] for index in range(len(hole_indices))),
            result=result,
        )

    def _record_side_table_addition(
        self, table_name: str, table: Mapping[int, object], node_id: int
    ) -> None:
        """Remember an insertion so a failed region can remove just its delta."""
        region = self._inference_region
        if region is not None and node_id not in table:
            region.added_side_table_keys.setdefault(table_name, set()).add(node_id)

    def _rollback_region_side_tables(self, region: _InferenceRegion) -> None:
        """Discard provisional side-table additions and append-only suffixes."""
        for table_name, table in (
            ("function_call_bindings", self._function_call_bindings),
            ("constructor_call_bindings", self._constructor_call_bindings),
            ("constructor_pattern_bindings", self._constructor_pattern_bindings),
            ("pattern_classifications", self._pattern_classifications),
            ("slot_resolution", self._slot_resolution),
            ("slot_constructor_refs", self._slot_constructor_refs),
            ("selected_constructor_refs", self._selected_constructor_refs),
            ("pattern_binding_refs", self._pattern_binding_refs),
            ("pattern_constructor_refs", self._pattern_constructor_refs),
            ("pattern_constructor_owners", self._pattern_constructor_owners),
            ("partial_calls", self._partial_calls),
            ("method_selections", self._method_selections),
            ("goal_sites", self._goal_sites),
            ("member_evidence_bases", self._member_evidence_bases),
            ("cast_specs", self._cast_specs),
            ("explicit_builtin_targets", self._explicit_builtin_targets),
            ("constructor_signatures", self._constructor_signatures),
        ):
            for node_id in region.added_side_table_keys.get(table_name, set()):
                table.pop(node_id, None)
        del self._warnings[region.warnings_start :]

    def _record_cast_spec(self, node_id: int, spec: CastSpec) -> None:
        self._record_side_table_addition("cast_specs", self._cast_specs, node_id)
        self._cast_specs[node_id] = spec

    def _record_explicit_builtin_target(self, node_id: int, target_type: Type) -> None:
        self._record_side_table_addition(
            "explicit_builtin_targets", self._explicit_builtin_targets, node_id
        )
        self._explicit_builtin_targets[node_id] = target_type

    def _record_constructor_signature(self, node_id: int, signature: ConstructorSignature) -> None:
        """Publish the instantiated *signature* the constructor occurrence *node_id* checks against.

        Its types may mention the region's solver variables, which the region zonks when it
        closes. The region owns the entry even where it replaces an earlier region's, so it
        zonks or rolls back every entry it wrote.
        """
        self._active_region().added_side_table_keys.setdefault("constructor_signatures", set()).add(
            node_id
        )
        self._constructor_signatures[node_id] = signature
        owner = signature.result_template
        if isinstance(owner, TraitType) and self._candidate is None:
            self._active_region().generic_uses.append(self._trait_value_use(node_id, owner))

    def _record_function_call_binding(self, node_id: int, binding: tuple[Expr | None, ...]) -> None:
        self._record_side_table_addition(
            "function_call_bindings", self._function_call_bindings, node_id
        )
        self._function_call_bindings[node_id] = binding

    def _record_constructor_pattern_binding(
        self, node_id: int, binding: tuple[tuple[str, Pattern], ...]
    ) -> None:
        """Store a region-owned constructor-pattern argument binding."""
        self._record_side_table_addition(
            "constructor_pattern_bindings", self._constructor_pattern_bindings, node_id
        )
        self._constructor_pattern_bindings[node_id] = binding

    def _record_pattern_classification(
        self, node_id: int, selected: tuple[ConstructorRef, RecordType] | None
    ) -> None:
        """Publish one final bare/as-pattern classification for this check region.

        A *selected* constructor is paired with the record it matches -- for
        an alias's constructor, the member its template names.
        """
        self._record_side_table_addition(
            "pattern_classifications", self._pattern_classifications, node_id
        )
        self._pattern_classifications[node_id] = None if selected is None else selected[0]
        if selected is not None:
            self._record_pattern_constructor_ref(node_id, *selected)

    def _record_selected_constructor_ref(self, node_id: int, constructor: ConstructorRef) -> None:
        """Publish the declaration an ``is`` test or constructor spelling at *node_id* selects."""
        self._record_side_table_addition(
            "selected_constructor_refs", self._selected_constructor_refs, node_id
        )
        self._selected_constructor_refs[node_id] = constructor

    def _record_pattern_binding_ref(self, node_id: int, binding: BindingRef) -> None:
        """Publish the selected immutable binding for one pattern occurrence."""
        self._record_side_table_addition(
            "pattern_binding_refs", self._pattern_binding_refs, node_id
        )
        self._pattern_binding_refs[node_id] = binding

    def _record_pattern_constructor_ref(
        self, node_id: int, constructor: ConstructorRef, owner_type: RecordType
    ) -> None:
        """Publish the selected constructor and the record it matches."""
        self._record_side_table_addition(
            "pattern_constructor_refs", self._pattern_constructor_refs, node_id
        )
        self._pattern_constructor_refs[node_id] = constructor
        self._record_side_table_addition(
            "pattern_constructor_owners", self._pattern_constructor_owners, node_id
        )
        self._pattern_constructor_owners[node_id] = NominalId(owner_type.decl_id)

    def _record_constructor_call_binding(self, node_id: int, binding: dict[str, Expr]) -> None:
        self._record_side_table_addition(
            "constructor_call_bindings", self._constructor_call_bindings, node_id
        )
        self._constructor_call_bindings[node_id] = binding

    def _append_warning(self, warning: Diagnostic) -> None:
        self._warnings.append(warning)

    def _record_method_selection(self, node_id: int, method: MethodDef) -> None:
        """Publish the checker-selected method for one dot access."""
        self._record_side_table_addition("method_selections", self._method_selections, node_id)
        self._method_selections[node_id] = method

    def _record_partial_call(
        self,
        node: Call | CompleteCall,
        binding: Sequence[CallArg | None],
        hole_indices: Mapping[int, int],
        *,
        callee_kind: PartialCalleeKind = "declared",
    ) -> None:
        self._record_side_table_addition("partial_calls", self._partial_calls, node.node_id)
        self._partial_calls[node.node_id] = PartialCallSpec(
            arguments=tuple(
                hole_indices[arg.node_id] if isinstance(arg, Placeholder) else arg
                for arg in binding
            ),
            callee_kind=callee_kind,
        )

    @staticmethod
    def _store_or_clear[T](table: dict[int, T], node_id: int, value: T, *, keep: bool) -> None:
        """Record ``value`` for ``node_id`` when ``keep`` holds, otherwise clear it."""
        if keep:
            table[node_id] = value
        else:
            table.pop(node_id, None)

    def _set_inferred_return_expr_provenance(self, node_id: int, declaration_ids: set[int]) -> None:
        """Record candidate-return evidence for one expression's static type."""
        self._store_or_clear(
            self._inferred_return_expr_provenance,
            node_id,
            set(declaration_ids),
            keep=bool(declaration_ids),
        )

    def _set_inferred_return_binding_provenance(
        self, node_id: int, declaration_ids: set[int]
    ) -> None:
        """Record candidate-return evidence retained by an unannotated binding."""
        self._store_or_clear(
            self._inferred_return_binding_provenance,
            node_id,
            set(declaration_ids),
            keep=bool(declaration_ids),
        )

    def _set_generic_function_expr_result_dependencies(
        self, node_id: int, dependencies: tuple[bool, ...]
    ) -> None:
        """Record which arguments of a generic function value select its result."""
        self._store_or_clear(
            self._generic_function_expr_result_dependencies,
            node_id,
            dependencies,
            keep=any(dependencies),
        )

    def _set_generic_function_binding_result_dependencies(
        self, node_id: int, dependencies: tuple[bool, ...]
    ) -> None:
        """Retain a function value's result dependencies across a binding."""
        self._store_or_clear(
            self._generic_function_binding_result_dependencies,
            node_id,
            dependencies,
            keep=any(dependencies),
        )

    def _inferred_return_provenance_for_exprs(self, exprs: Sequence[Expr]) -> set[int]:
        """Return the conservative union of the expressions' static evidence."""
        result: set[int] = set()
        if not self._inferred_return_expr_provenance:
            return result
        for expr in exprs:
            result.update(self._inferred_return_expr_provenance.get(expr.node_id, ()))
        return result

    def _node_type(self, node_id: int) -> Type:
        """Return a checked child type: of the active expression region, else final."""
        region = self._inference_region
        if region is None:
            return self._node_types[node_id]
        return region.engine.zonk(region.node_types[node_id])

    def _provenance_for_result(self, result_type: Type, exprs: Sequence[Expr]) -> set[int]:
        """Keep evidence only from children that choose this result's static type."""
        if not self._inferred_return_expr_provenance:
            return set()
        return self._inferred_return_provenance_for_exprs(
            tuple(expr for expr in exprs if self._node_type(expr.node_id) == result_type)
        )

    @staticmethod
    def _provenance_for_return_result(
        result_type: Type, returned: Sequence[tuple[Type, set[int]]]
    ) -> set[int]:
        """Keep inferred-lambda return evidence only when it fixes the result type."""
        return set().union(*(provenance for typ, provenance in returned if typ == result_type))

    def _provenance_for_container_result(
        self, result_type: Type, obj: Expr, *, on: Literal["value", "key"]
    ) -> set[int]:
        """Carry container evidence only when a container operation exposes *result_type*.

        *on* selects which ``DictType`` component the operation exposes:
        ``"value"`` for indexing, ``"key"`` for iteration. An array always
        exposes its element type.
        """
        obj_type = self._node_type(obj.node_id)
        if isinstance(obj_type, ArrayType):
            exposes_result = obj_type.elem == result_type
        elif isinstance(obj_type, DictType):
            component = obj_type.value if on == "value" else obj_type.key
            exposes_result = component == result_type
        else:
            exposes_result = False
        if exposes_result:
            return self._inferred_return_provenance_for_exprs((obj,))
        return set()

    def _constructor_field_depends_on_owner_type(self, owner_type: RecordType, field: str) -> bool:
        """Whether a constructor field's static type depends on its owner arguments."""
        typedef = self._env.type_table.typedef_of(owner_type.decl_id)
        return bool(frozenset(typedef.type_params) & free_type_vars(dict(typedef.fields)[field]))

    def _provenance_for_field_result(
        self, owner_type: RecordType, field: str, obj: Expr
    ) -> set[int]:
        """Carry evidence only through a field selected by owner type arguments."""
        if not self._constructor_field_depends_on_owner_type(owner_type, field):
            return set()
        return self._inferred_return_provenance_for_exprs((obj,))

    def _set_generic_constructor_result_provenance(
        self,
        node_id: int,
        result_template: Type,
        field_templates: Mapping[str, Type],
        bound_exprs: Mapping[str, CallArg],
    ) -> None:
        """Propagate field evidence only through generic result type parameters."""
        result_vars = free_type_vars(result_template)
        self._set_inferred_return_expr_provenance(
            node_id,
            self._inferred_return_provenance_for_exprs(
                tuple(
                    expr
                    for name, expr in bound_exprs.items()
                    if not isinstance(expr, Placeholder)
                    and result_vars.intersection(free_type_vars(field_templates[name]))
                )
            ),
        )

    @contextmanager
    def _frame_direct_candidate_use(
        self,
        *,
        exprs: Sequence[Expr] = (),
        binding_node_ids: Sequence[int] = (),
    ) -> Iterator[None]:
        """Frame a failed check only from the expressions it directly consumes."""
        try:
            yield
        except AglTypeError as exc:
            framed = self._frame_inferred_return_error(
                exc, exprs=exprs, binding_node_ids=binding_node_ids
            )
            if framed is exc:
                raise
            raise framed from exc

    def _assert_assignable_from(
        self,
        value_type: Type,
        target_type: Type,
        span: SourceSpan,
        expr: Expr,
        *,
        binding_node_ids: Sequence[int] = (),
    ) -> None:
        """Validate a final boundary using evidence from its direct participants."""
        with self._frame_direct_candidate_use(exprs=(expr,), binding_node_ids=binding_node_ids):
            self._assert_assignable(value_type, target_type, span, expr)

    def _generic_function_result_dependencies(
        self, signature: FunctionSignature
    ) -> tuple[bool, ...]:
        """Return whether each generic parameter's static type selects the result."""
        result_vars = free_type_vars(signature.result)
        return tuple(
            bool(result_vars.intersection(free_type_vars(param.type))) for param in signature.params
        )

    def _generic_result_provenance(
        self, signature: FunctionSignature, binding: tuple[CallArg | None, ...]
    ) -> set[int]:
        """Carry evidence only from arguments that select the generic result type."""
        return self._result_dependent_provenance(
            self._generic_function_result_dependencies(signature), binding
        )

    def _result_dependent_provenance(
        self, dependencies: Sequence[bool], binding: Sequence[CallArg | None]
    ) -> set[int]:
        """Return marked evidence from arguments whose types select the result."""
        return self._inferred_return_provenance_for_exprs(
            tuple(
                expr
                for depends_on_result, expr in zip(dependencies, binding)
                if depends_on_result and expr is not None and not isinstance(expr, Placeholder)
            )
        )

    def _constraint_participants(
        self, exc: AglTypeError, exprs: Sequence[Expr]
    ) -> tuple[Expr, ...]:
        """Return only arguments whose solver constraints caused *exc*.

        Ordinary errors have no solver-origin metadata and retain their supplied
        direct participants.  Constraint errors instead select the exact AST
        expressions named by the solver, preventing unrelated generic arguments
        from lending their candidate-return provenance to the diagnostic.
        """
        if not isinstance(exc, _InferenceConstraintError):
            return tuple(exprs)
        origin_spans = {origin.span for origin in exc.origins}
        return tuple(expr for expr in exprs if expr.span in origin_spans)

    def _frame_generic_constraint_error(
        self, exc: AglTypeError, exprs: Sequence[Expr]
    ) -> AglTypeError:
        """Frame a generic-call conflict from the constraints that caused it."""
        return self._frame_inferred_return_error(
            exc, exprs=self._constraint_participants(exc, exprs)
        )

    def _frame_inferred_return_error(
        self,
        exc: AglTypeError,
        *,
        exprs: Sequence[Expr] = (),
        binding_node_ids: Sequence[int] = (),
    ) -> AglTypeError:
        """Add inference guidance only when a failed check consumes marked input."""
        declaration_ids = self._inferred_return_provenance_for_exprs(exprs)
        declaration_ids.update(
            declaration_id
            for node_id in binding_node_ids
            for declaration_id in self._inferred_return_binding_provenance.get(node_id, ())
        )
        return self._frame_with_provenance(exc, declaration_ids)

    def _frame_with_provenance(self, exc: AglTypeError, declaration_ids: set[int]) -> AglTypeError:
        """Frame *exc* by the inferred-return functions *declaration_ids* name, if any."""
        if isinstance(exc, _FramedCandidateEvidenceError):
            return exc
        records: list[FunctionSignatureRecord] = [
            self._candidate_records[declaration_id]
            for declaration_id in declaration_ids
            if declaration_id in self._candidate_records
        ]

        def declaration_order(
            record: FunctionSignatureRecord,
        ) -> tuple[tuple[str, ...], int, int]:
            return (
                record.module_id.segments,
                record.declaration_span.start_offset,
                record.declaration_node_id,
            )

        records.sort(key=declaration_order)
        if not records:
            return exc

        names = ", ".join(f"'{record.name}'" for record in records)
        singular = len(records) == 1
        # Keep the real type error as the primary diagnostic at its own source
        # span so the failure is reported where it happens; append guidance that
        # names the inferred function(s) the value's type came from, and point to
        # each declaration and its evidence through related notes. The annotation
        # hint is conditional — it helps only when the inferred type is actually
        # the mistake, not when a consumer's explicit annotation disagrees.
        guidance = (
            f"{exc} The value's inferred return type here comes from function {names}; "
            "add an explicit return type annotation there if that inferred type is wrong."
            if singular
            else f"{exc} The value's inferred return types here come from functions {names}; "
            "add explicit return type annotations there if those inferred types are wrong."
        )
        related: list[tuple[str, SourceSpan]] = list(exc.related)
        for record in records:
            related.append(
                (
                    f"Function '{record.name}' has an inferred return type.",
                    record.declaration_span,
                )
            )
            related.extend(
                (f"The return type of function '{record.name}' is inferred from here.", evidence)
                for evidence in record.candidate_evidence
            )
        return _FramedCandidateEvidenceError(
            guidance,
            span=exc.span,
            related=related,
        )

    def _check_call_dispatch(
        self,
        node: Call,
        *,
        expected: Type | None,
        hole_indices: Mapping[int, int],
    ) -> Type:
        # Built-in?
        builtin_kind = self._resolved.builtin_calls.get(node.node_id)
        static_kind = self._resolved.builtin_static_calls.get(node.node_id)
        kind = builtin_kind or static_kind
        if isinstance(node.callee, VarRef) and kind is not None:
            call_kind: BuiltinKind | BuiltinStaticKind = kind
            return self._check_builtin_call(
                node,
                BUILTIN_CALL_DISPLAY_NAMES[call_kind],
                lambda target: self._check_free_builtin_call(call_kind, node, expected=target),
                expected=expected,
                hole_indices=hole_indices,
            )

        # Constructor call?
        if (
            isinstance(node.callee, VarRef)
            and (ctor_ref := self._constructor_ref_for(node.callee.node_id)) is not None
        ):
            if node.type_args and applies_owner(node.callee.qualifier):
                raise self._qualified_constructor_typed_call_error(node.span)
            _selected, sig = self._constructor_signature(
                node.callee, ctor_ref, node.span, applied=bool(node.type_args)
            )
            return self._constructors.check_constructor_callee_call(
                node,
                ctor_ref=ctor_ref,
                sig=sig,
                expected=expected,
                hole_indices=hole_indices,
            )

        # Qualified agent and Session method calls retain their declared named
        # and optional arguments. The receiver is their first positional operand.
        if isinstance(node.callee, VarRef):
            callee_ref = self._binding_for(node.callee.node_id)
            if callee_ref.is_builtin and callee_ref.is_method:
                signature = self._env.function_signature_of(callee_ref.decl_node_id)
                declared_receiver = signature.params[0].type
                checker: _BuiltinMethodChecker | None = None
                if isinstance(declared_receiver, (RecordType, EnumType)):
                    receiver_key = _builtin_method_receiver_key(declared_receiver)
                    checker = self._builtin_method_checkers.get(receiver_key, {}).get(
                        callee_ref.name
                    )
                    if checker is None:
                        checker = self._agent_builtin_method_checkers.get(callee_ref.name)
                if checker is not None and node.args:
                    receiver_expr = node.args[0]
                    receiver_type = self._check_call_arg(receiver_expr, expected=declared_receiver)
                    if not isinstance(receiver_expr, Placeholder):
                        self._assert_assignable_from(
                            receiver_type, declared_receiver, receiver_expr.span, receiver_expr
                        )
                    return self._check_builtin_call(
                        node,
                        callee_ref.name,
                        lambda target: checker(
                            replace(node, args=node.args[1:]),
                            expected=target,
                            receiver_type=receiver_type,
                            signature=signature,
                        ),
                        expected=expected,
                        hole_indices=hole_indices,
                    )

        # Other qualified builtin methods are unbound positional function values.
        if isinstance(node.callee, VarRef):
            callee_ref = self._binding_for(node.callee.node_id)
            if callee_ref.is_builtin and callee_ref.is_method:
                signature = self._env.function_signature_of(callee_ref.decl_node_id)
                explicit_target: Type | None = None
                if node.type_args:
                    if len(signature.type_params) != 1 or len(node.type_args) != 1:
                        raise _type_argument_count_error(
                            callee_ref.name,
                            len(signature.type_params),
                            len(node.type_args),
                            node.span,
                        )
                    explicit_target = self._env.resolve_type_expr(
                        node.type_args[0], span=node.span, type_vars=self._current_type_vars
                    )
                    self._record_explicit_builtin_target(node.callee.node_id, explicit_target)
                result_context = (
                    expected.result
                    if hole_indices and isinstance(expected, FunctionType)
                    else expected
                )
                kind = BUILTIN_CALL_NAMES.get(callee_ref.name)
                callee_expected = (
                    None
                    if result_context is None or kind not in {BuiltinKind.ASK, BuiltinKind.EXEC}
                    else FunctionType(
                        params=tuple(
                            param.type for param in signature.params if not param.has_default
                        ),
                        result=result_context,
                    )
                )
                callee_type = self._builtin_value_type(
                    callee_ref,
                    node_id=node.callee.node_id,
                    span=node.callee.span,
                    expected=callee_expected,
                    explicit_target=explicit_target,
                )
                self._record_node_type(node.callee.node_id, callee_type)
                return self._check_value_call(
                    node,
                    expected=expected,
                    hole_indices=hole_indices,
                    callee_type=callee_type,
                )

        # Declared functions take the named/default-argument path only when
        # the callee is a bare VarRef that resolves to a top-level ``def``.
        # Let/var-bound function values, parameters, and field accesses use
        # the value-call path, which does not support named/defaulted arguments.
        if isinstance(node.callee, VarRef):
            callee_ref = self._binding_for(node.callee.node_id)
            if callee_ref.kind is BinderKind.function_binding:
                return self._check_declared_name_call(
                    node,
                    node.callee.name,
                    expected=expected,
                    callee_ref=callee_ref,
                    hole_indices=hole_indices,
                )
        # Member call (``p.f(...)``, complete or partial)? A callee that resolves to a
        # method takes the declared-name path so named arguments and defaults work
        # exactly as they do for the qualified ``Type::f(p, ...)`` spelling.
        if isinstance(node.callee, FieldAccess):
            return self._check_member_call(
                node, node.callee, expected=expected, hole_indices=hole_indices
            )

        # Value call (lambda or higher-order).
        if node.type_args:
            raise _value_type_arguments_error(node.callee, len(node.type_args), node.span)
        return self._check_value_call(node, expected=expected, hole_indices=hole_indices)

    # --- built-in calls ---

    def _check_builtin_call(
        self,
        node: Call,
        name: str,
        check: Callable[[Type | None], Type],
        *,
        expected: Type | None,
        hole_indices: Mapping[int, int],
    ) -> Type:
        """Check a call of the built-in *name*, complete or partial.

        *check* checks the call's arguments and returns its result, given that result's
        expected type. A partial call is checked as the call its function makes, with each
        placeholder of its parameter's type (:meth:`_check_call_arg`).
        """
        if not hole_indices:
            return check(expected)
        engine = self._active_inference_engine()
        context = None if expected is None else engine.zonk(expected)
        result = check(context.result if isinstance(context, FunctionType) else None)
        written = (*node.args, *(argument.value for argument in node.named_args))
        self._record_partial_call(node, written, hole_indices, callee_kind="builtin")
        node_types = self._active_region().node_types
        partial_type = FunctionType(
            params=tuple(
                node_types[hole] for hole in sorted(hole_indices, key=hole_indices.__getitem__)
            ),
            result=result,
        )
        origin = engine.origin(node.span, role=ConstraintRole.EXPECTED_RESULT, subject=name)
        if context is not None:
            engine.complete_from_context(partial_type, context, origin)
        for param in partial_type.params:
            if isinstance(param, InferenceVarType):
                engine.require_solved(param, origin)
        return partial_type

    def _check_call_arg(self, argument: CallArg, *, expected: Type | None) -> Type:
        """Check a built-in call's *argument*: a placeholder has the *expected* type, or a
        fresh one that the partial call's context must solve."""
        if not isinstance(argument, Placeholder):
            return self._check_expr(argument, expected=expected)
        typ = self._active_inference_engine().fresh() if expected is None else expected
        self._record_node_type(argument.node_id, typ)
        return typ

    def _check_free_builtin_call(
        self, kind: BuiltinKind | BuiltinStaticKind, node: Call, *, expected: Type | None
    ) -> Type:
        """Check a call of the free or static built-in *kind* as if it were complete."""
        match kind:
            case BuiltinKind.PRINT:
                return self._builtins.check_print(node)
            case BuiltinKind.RENDER:
                return self._builtins.check_render(node)
            case BuiltinKind.COPY:
                return self._builtins.check_copy(node)
            case BuiltinKind.SHALLOW_COPY:
                return self._builtins.check_shallow_copy(node)
            case BuiltinKind.ASK:
                return self._builtins.check_ask(node, expected=expected)
            case BuiltinKind.ASK_REQUEST:
                return self._builtins.check_ask_request(node)
            case BuiltinKind.RESOURCE:
                return self._builtins.check_resource(node)
            case BuiltinKind.RESOURCE_DIR:
                return self._builtins.check_resource_dir(node)
            case BuiltinStaticKind.SESSION_OPEN:
                return self._builtins.check_session_open(node)
            case BuiltinStaticKind.SESSION_DEFAULT:
                return self._builtins.check_session_default(node)
            case BuiltinKind.EXEC:
                return self._builtins.check_exec(node, expected=expected)
            case BuiltinKind.SHELL:
                return self._builtins.check_shell(node)
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    # --- shared call-argument checker ---

    @staticmethod
    def _bind_call_args(
        params: tuple[ParamSpec, ...],
        node: Call | CompleteCall,
        func_name: str,
    ) -> tuple[CallArg | None, ...]:
        """Bind a call's positional/named args against *params* (declaration order).

        Shared by concrete checking and generic inference, so a bare-name shorthand
        in named-only territory is always matched to its parameter by NAME rather
        than by raw positional index. Raises ``AglTypeError`` on any binding violation.
        """
        return bind_call_args(
            params,
            node.args,
            node.named_args,
            call_span=node.span,
            context_desc=lambda: f"call to '{func_name}'",
        )

    def _argument_check_order(self, binding: Sequence[CallArg | None]) -> tuple[int, ...]:
        """Check arguments that depend on context after the evidence of the others.

        Generic references follow the ordinary arguments, so that they take no part in
        choosing a type the others determine; lambdas with unannotated parameters come last.
        """

        def rank(index: int) -> int:
            argument = binding[index]
            if isinstance(argument, Lambda) and any(p.type_expr is None for p in argument.params):
                return 2
            return int(
                argument is not None
                and not isinstance(argument, Placeholder)
                and self._is_generic_reference(argument)
            )

        return tuple(sorted(range(len(binding)), key=rank))

    def _is_generic_reference(self, expr: Expr) -> bool:
        """Whether *expr* is a generic function, constructor or operator used as a value.

        A list or dictionary literal holding one counts.
        """
        match expr:
            case TypeApply(expr=inner) | EvidenceApply(expr=inner):
                return self._is_generic_reference(inner)
            case ArrayLit(elements=elements):
                return any(map(self._is_generic_reference, elements))
            case DictLit(entries=entries):
                return any(self._is_generic_reference(entry.value) for entry in entries)
            case OperatorRef():
                return True
            case VarRef():
                constructor = self._constructor_ref_for(expr.node_id)
                if constructor is not None:
                    return bool(constructor.type_params)
                ref = self._binding_for(expr.node_id)
                if ref.kind is not BinderKind.function_binding:
                    return False
                signature = self._env.get_function_signature_by_node_id(ref.decl_node_id)
                return signature is not None and bool(signature.type_params)
            case _:
                return False

    @staticmethod
    def _reads_parameter_types(expr: Expr) -> bool:
        """Whether *expr* holds a lambda taking parameter types from its context."""
        found = False

        def visit(node: object) -> None:
            nonlocal found
            if isinstance(node, Lambda) and any(p.type_expr is None for p in node.params):
                found = True

        walk(expr, visit)
        return found

    def _constrain_bound_arguments(
        self,
        param_types: Sequence[Type],
        binding: Sequence[CallArg | None],
        *,
        subject: str,
        error_subject: str,
        named: bool = True,
    ) -> None:
        """Constrain every supplied argument against its parameter, in check order.

        Unlike :meth:`_check_bound_call_args`' post-solve assignability check,
        this unifies a still-flexible parameter slot with its argument, which
        is what selects a generic instantiation. Unfilled and placeholder
        positions contribute nothing.
        """
        for index in self._argument_check_order(binding):
            bound_expr = binding[index]
            if bound_expr is None or isinstance(bound_expr, Placeholder):
                continue
            self._constrain_argument(
                param_types[index],
                bound_expr,
                role=ConstraintRole.FUNCTION_ARGUMENT,
                subject=subject,
                error_subject=error_subject,
                named=named,
            )

    def _check_bound_call_args(
        self,
        params: tuple[ParamSpec, ...],
        binding: tuple[CallArg | None, ...],
    ) -> None:
        for spec, bound_expr in zip(params, binding, strict=True):
            if bound_expr is None or isinstance(bound_expr, Placeholder):
                continue
            at = self._check_expr(bound_expr, expected=spec.type)
            self._assert_assignable_from(at, spec.type, bound_expr.span, bound_expr)

    def _check_command_args(
        self,
        params: tuple[ParamSpec, ...],
        binding: tuple[CallArg | None, ...],
    ) -> None:
        """Queue a hole check of each argument *binding* a ``@shell-command`` parameter."""
        for spec, bound_expr in zip(params, binding, strict=True):
            if spec.shell_command and not isinstance(bound_expr, Placeholder | None):
                self._active_region().finalization_obligations.append(_PendingCommand(bound_expr))

    def _finish_declared_call(
        self,
        node: Call | CompleteCall,
        params: tuple[ParamSpec, ...],
        result: Type,
        binding: tuple[CallArg | None, ...],
        hole_indices: Mapping[int, int],
        *,
        check_args: bool = True,
    ) -> Type:
        """Record direct-call side tables and build the result type."""
        self._check_command_args(params, binding)
        supplied = tuple(arg for arg in binding if not isinstance(arg, Placeholder))
        if len(supplied) == len(binding):
            self._record_function_call_binding(node.node_id, supplied)
        else:
            self._record_partial_call(node, binding, hole_indices)
        self._record_function_call_param_types(node.node_id, tuple(p.type for p in params))
        if check_args:
            self._check_bound_call_args(params, binding)
        return self._call_result_type(params, result, binding, hole_indices)

    # --- generic declared-name call ---

    def _check_generic_declared_call(
        self,
        node: Call,
        func_name: str,
        sig: FunctionSignature,
        binding: tuple[CallArg | None, ...],
        hole_indices: Mapping[int, int],
        *,
        callee_declaration_id: int,
        expected: Type | None,
    ) -> Type:
        """Check a generic declared call with fresh expression-local variables."""
        spelled_callee = (
            render_qualified_name(node.callee.qualifier, node.callee.name)
            if isinstance(node.callee, VarRef)
            else None
        )
        if node.type_args:
            if len(node.type_args) != len(sig.type_params):
                raise _type_argument_count_error(
                    func_name, len(sig.type_params), len(node.type_args), node.span
                )
            subst = {
                type_param: self._env.resolve_type_expr(
                    type_arg, span=node.span, type_vars=self._current_type_vars
                )
                for type_param, type_arg in zip(sig.type_params, node.type_args, strict=True)
            }
            params = tuple(
                replace(param, type=substitute(param.type, subst)) for param in sig.params
            )
            result = self._candidate_generic_result(
                callee_declaration_id=callee_declaration_id,
                type_args=tuple(subst[name] for name in sig.type_params),
                result=substitute(sig.result, subst),
                span=node.span,
            )
            self._register_trait_obligation(
                sig.constraints,
                subst,
                node_id=node.node_id,
                span=node.span,
                subject=func_name,
                callee=spelled_callee,
                decl=callee_declaration_id,
            )
            return self._finish_declared_call(node, params, result, binding, hole_indices)

        engine = self._active_inference_engine()
        templates = (*tuple(param.type for param in sig.params), sig.result)
        instantiation = engine.instantiate(sig.type_params, templates)
        params = tuple(
            replace(param, type=instantiation.templates[index])
            for index, param in enumerate(sig.params)
        )
        result = self._candidate_generic_result(
            callee_declaration_id=callee_declaration_id,
            type_args=tuple(instantiation.variables[name] for name in sig.type_params),
            result=instantiation.templates[-1],
            span=node.span,
        )
        for type_param in sig.type_params:
            engine.require_solved(
                instantiation.variables[type_param],
                engine.origin(
                    node.span,
                    role=ConstraintRole.EXPECTED_RESULT,
                    subject=func_name,
                    type_param=type_param,
                ),
            )
        self._register_trait_obligation(
            sig.constraints,
            instantiation.variables,
            node_id=node.node_id,
            span=node.span,
            subject=func_name,
            callee=spelled_callee,
            decl=callee_declaration_id,
        )

        # Check every supplied argument before allowing expected-result context
        # to fill a still-unresolved variable. Exact constraints select the
        # generic instantiation; ordinary assignability remains a post-solve
        # check for fully concrete parameter positions.
        participants = tuple(
            expr for expr in binding if expr is not None and not isinstance(expr, Placeholder)
        )
        try:
            self._constrain_bound_arguments(
                tuple(param.type for param in params),
                binding,
                subject=func_name,
                error_subject=f"call to '{func_name}'",
            )

            produced = self._call_result_type(params, result, binding, hole_indices)
            if expected is not None:
                engine.complete_from_context(
                    produced,
                    expected,
                    engine.origin(
                        node.span, role=ConstraintRole.EXPECTED_RESULT, subject=func_name
                    ),
                )
            return self._finish_declared_call(
                node, params, result, binding, hole_indices, check_args=False
            )
        except AglTypeError as exc:
            framed = self._frame_generic_constraint_error(exc, participants)
            if framed is exc:
                raise
            raise framed from exc

    # --- declared-name call ---

    def _check_declared_name_call(
        self,
        node: Call,
        func_name: str,
        *,
        expected: Type | None,
        callee_ref: BindingRef,
        hole_indices: Mapping[int, int],
    ) -> Type:
        # Use the node-id-keyed lookup populated by the whole-program
        # function-signature pre-pass and by this module's own
        # _preregister_funcdef.  Keying by the callee's globally-unique
        # decl_node_id avoids the same-name collision
        # where two modules define functions with identical names but different
        # signatures, which would cause the name-keyed table to return the wrong
        # signature for a qualified cross-module call.
        sig = self._env.function_signature_of(callee_ref.decl_node_id)

        binding = self._bind_call_args(sig.params, node, func_name)

        # Dispatch to the generic path when the function has type parameters.
        if sig.type_params:
            result_type = self._check_generic_declared_call(
                node,
                func_name,
                sig,
                binding,
                hole_indices,
                callee_declaration_id=callee_ref.decl_node_id,
                expected=expected,
            )
        else:
            # Non-generic path: reject unexpected explicit type args.
            if node.type_args:
                raise _type_argument_count_error(func_name, 0, len(node.type_args), node.span)
            result_type = self._finish_declared_call(
                node, sig.params, sig.result, binding, hole_indices
            )

        provenance = (
            {callee_ref.decl_node_id}
            if callee_ref.decl_node_id in self._candidate_records
            else set()
        )
        if sig.type_params:
            # Explicit type arguments choose this occurrence's instantiation;
            # they do not annotate its result. A generic result still depends
            # on marked arguments wherever its declared result mentions their
            # type parameters.
            provenance.update(self._generic_result_provenance(sig, binding))
        self._set_inferred_return_expr_provenance(node.node_id, provenance)
        return result_type

    # --- member call (``p.f(...)``) ---

    def _check_member_call(
        self,
        node: Call,
        field_access: FieldAccess,
        *,
        expected: Type | None,
        hole_indices: Mapping[int, int],
    ) -> Type:
        """Check a member call, complete or partial, preferring the declared-name path.

        The callee is checked exactly once here, specialized by the call's explicit type
        arguments if any, because a ``FieldAccess`` callee that selects a generic method
        freshens that method's own type variables as a side effect (``_bound_method_type``),
        and checking it a second time would leave the first set of variables permanently
        unsolved. When the callee did not select a method (a plain
        field holding a function value), this falls back to the value-call
        finish, reusing the callee type already computed here instead of
        re-checking it. A selected method always
        has a registered signature: header registration publishes the signature
        before the method, so selection can never observe an unregistered one.
        """
        if node.type_args:
            callee_type = self._check_specialized_field_access(
                field_access, type_args=node.type_args
            )
        else:
            callee_type = self._check_field_access(field_access, expected=None)
            if not isinstance(callee_type, _SelectedBuiltinMethod):
                self._record_node_type(field_access.node_id, callee_type)
        if isinstance(callee_type, _SelectedBuiltinMethod):
            checker: _BuiltinMethodChecker | None = None
            if isinstance(callee_type.receiver_type, (RecordType, EnumType)):
                receiver_key = _builtin_method_receiver_key(callee_type.receiver_type)
                checker = self._builtin_method_checkers.get(receiver_key, {}).get(callee_type.name)
                if checker is None:
                    checker = self._agent_builtin_method_checkers.get(callee_type.name)
            if checker is not None:
                selected = callee_type
                return self._check_builtin_call(
                    node,
                    selected.name,
                    lambda target: checker(
                        node,
                        expected=target,
                        receiver_type=selected.receiver_type,
                        signature=self._env.function_signature_of(selected.method.decl_node_id),
                    ),
                    expected=expected,
                    hole_indices=hole_indices,
                )
            callee_type = self._bound_method_type(
                callee_type.method,
                callee_type.receiver_type,
                type_args=node.type_args or None,
                expected=expected,
                node_id=field_access.node_id,
                span=field_access.span,
            )
        method = self._method_selections.get(field_access.node_id)
        if method is None:
            return self._check_value_call(
                node, expected=expected, hole_indices=hole_indices, callee_type=callee_type
            )
        sig = method_call_signature(self._env, method)
        # A selected method's callee type is its bound function type.
        callee_type = cast(FunctionType, callee_type)
        # The receiver is bound apart from the written arguments.
        self._check_command_args(sig.params[:1], (field_access.obj,))
        params = tuple(
            replace(param, type=param_type)
            for param, param_type in zip(sig.params[1:], callee_type.params, strict=True)
        )
        binding = self._bind_call_args(params, node, method.name)
        # ``bound.params``/``bound.result`` may still carry unsolved inference
        # variables for the method's own generics (freshened by
        # ``_bound_method_type`` when it could not resolve them from the
        # receiver alone). ``_finish_declared_call``'s ordinary assignability
        # check cannot solve those; only ``_constrain_argument`` unifies a
        # flexible slot with its argument's type, exactly like the generic
        # declared-call path does for a plain function.
        self._constrain_bound_arguments(
            tuple(param.type for param in params),
            binding,
            subject=method.name,
            error_subject=f"call to '{method.name}'",
        )
        result_type = self._finish_declared_call(
            node, params, callee_type.result, binding, hole_indices, check_args=False
        )
        if expected is not None:
            engine = self._active_inference_engine()
            engine.complete_from_context(
                result_type,
                expected,
                engine.origin(node.span, role=ConstraintRole.EXPECTED_RESULT, subject=method.name),
            )
        return result_type

    # --- value call (lambda / higher-order) ---

    def _check_value_call_head(
        self,
        node: Call | CompleteCall,
        *,
        callee_type: Type | None = None,
    ) -> FunctionType | None:
        """Validate a function-value call site and return the callee's function type.

        Rejects named arguments (accepted only at declared-function call sites),
        requires the callee to be a function value, and checks positional arity.
        A candidate pass defers a callee whose type is a bare unresolved variable: it
        checks the arguments alone and returns ``None``, skipping lambdas whose
        parameter types need the callee (a ``return`` inside targets the lambda,
        so no return evidence is lost).

        When *callee_type* is supplied, it is used as-is instead of re-checking
        ``node.callee``: the member-call declared path (``_check_member_call``)
        already checks a ``FieldAccess`` callee once while probing for a method
        selection, and checking it again would freshen a generic method's own
        type variables a second time, leaving the first, now-orphaned set
        permanently unsolved.
        """
        if callee_type is None:
            callee_type = self._check_expr(node.callee, expected=None)
        return self._when_operands_solved(
            (callee_type,),
            _bare_head,
            lambda: self._judge_value_call_head(node, callee_type),
            lambda _: self._defer_value_call(node),
        )

    def _defer_value_call(self, node: Call | CompleteCall) -> None:
        """Check the arguments of a call whose callee is not yet known, apart from lambdas."""
        for arg in (*node.args, *(named.value for named in node.named_args)):
            if isinstance(arg, Placeholder) or (
                isinstance(arg, Lambda)
                and (arg.implicit_self or any(p.type_expr is None for p in arg.params))
            ):
                continue
            self._check_expr(arg, expected=None)

    def _judge_value_call_head(self, node: Call | CompleteCall, callee_type: Type) -> FunctionType:
        """Require the known callee type of a value call to be a function of matching arity."""
        with self._frame_direct_candidate_use(exprs=(node.callee,)):
            if not isinstance(callee_type, FunctionType):
                # No builtin default is a function type: settling only clarifies the report.
                got = self._describe_failed_operand(self._known_operand_type(callee_type))
                name, _ids = _evidence_occurrence(node.callee)
                raise AglTypeError(
                    f"{f"'{name}'" if name else 'The called value'} is not a function; "
                    f"got '{got}'.",
                    span=node.callee.span,
                )
            if node.named_args:
                raise AglTypeError(
                    f"{_called_value(node.callee)} takes no named arguments; "
                    "pass every argument by position.",
                    span=node.span,
                )
            if len(node.args) != len(callee_type.params):
                expected = len(callee_type.params)
                raise AglTypeError(
                    f"{_called_value(node.callee)} takes {counted(expected, 'argument')}, "
                    f"got {len(node.args)}.",
                    span=node.span,
                )
        return callee_type

    def _check_value_call(
        self,
        node: Call | CompleteCall,
        *,
        expected: Type | None,
        hole_indices: Mapping[int, int],
        callee_type: Type | None = None,
    ) -> Type:
        head = self._check_value_call_head(node, callee_type=callee_type)
        if head is None:
            return self._active_inference_engine().fresh()
        callee_type = head
        binding: tuple[CallArg | None, ...] = node.args
        if hole_indices:
            self._record_partial_call(node, binding, hole_indices, callee_kind="value")
        self._constrain_bound_arguments(
            callee_type.params,
            node.args,
            subject="function value",
            error_subject="function value call",
            named=False,
        )
        self._resolve_operator_values(self._active_region())
        params = tuple(
            ParamSpec(
                name=f"arg{index}",
                type=ptype,
                kind=ParamZone.STANDARD,
                has_default=False,
            )
            for index, ptype in enumerate(callee_type.params)
        )
        result_type = self._call_result_type(params, callee_type.result, binding, hole_indices)
        if expected is not None:
            engine = self._active_inference_engine()
            engine.complete_from_context(
                result_type,
                expected,
                engine.origin(
                    node.span,
                    role=ConstraintRole.EXPECTED_RESULT,
                    subject="function value",
                    named=False,
                ),
            )
        dependencies = self._generic_function_expr_result_dependencies.get(node.callee.node_id, ())
        provenance = set(self._inferred_return_expr_provenance.get(node.callee.node_id, ()))
        provenance.update(self._result_dependent_provenance(dependencies, binding))
        self._set_inferred_return_expr_provenance(node.node_id, provenance)
        return result_type

    # --- Lambda ---

    def _may_take_params(self, expected: FunctionType, param_types: Sequence[Type]) -> bool:
        """Whether *param_types* are those of *expected*, as far as inference knows them."""
        engine = self._active_inference_engine()
        wanted = [engine.structure(param) for param in expected.params]
        return len(wanted) == len(param_types) and all(
            param == given or contains_inference_var(param)
            for param, given in zip(wanted, param_types, strict=True)
        )

    def _check_lambda(self, node: Lambda, *, expected: Type | None) -> Type:
        omitted = tuple(index for index, param in enumerate(node.params) if param.type_expr is None)
        if expected is not None and (node.implicit_self or omitted):
            expected = self._active_inference_engine().zonk(expected)
        # A leading-dot expression is represented as a unary lambda whose
        # generated receiver has no source annotation. Its concrete type must
        # already be available from the surrounding function context.
        if node.implicit_self and (
            not isinstance(expected, FunctionType)
            or len(expected.params) != 1
            or contains_inference_var(expected.params[0])
        ):
            raise AglTypeError(
                "Cannot infer the receiver type for a leading-dot expression: it needs an expected "
                "type of a function with one parameter. Write a lambda with an annotated "
                "parameter instead, as in 'fn (x: T) => x.…'.",
                span=node.span,
            )

        known = (
            expected.params
            if isinstance(expected, FunctionType) and len(expected.params) == len(node.params)
            else None
        )
        for index in omitted:
            if known is None or contains_inference_var(known[index]):
                param = node.params[index]
                raise AglTypeError(
                    f"Cannot infer type of lambda parameter '{param.name}': no function type "
                    f"known here gives it. Annotate it, as in 'fn ({param.name}: T) => …'.",
                    span=param.span,
                )

        # Lambda annotations may reference the rigid type variables of an
        # enclosing generic ``def`` body (the body is checked with them in scope).
        type_vars = self._current_type_vars
        param_types: list[Type] = []
        for index, p in enumerate(node.params):
            if p.type_expr is None:
                # An omitted annotation requires a matching function context (checked above).
                pt = cast(FunctionType, expected).params[index]
            else:
                pt = self._env.resolve_type_expr(p.type_expr, type_vars=type_vars)
            param_types.append(pt)
            self._env.set_binding_type(p.node_id, pt)

        if node.return_type is not None:
            result_type = self._env.resolve_type_expr(
                node.return_type, span=node.span, type_vars=type_vars
            )
            with self._return_context(result_type):
                body_type = self._check_expr(node.body, expected=result_type)
            if not isinstance(body_type, BottomType):
                self._assert_assignable_from(body_type, result_type, node.span, node.body)
        else:
            contextual_result = (
                expected.result
                if isinstance(expected, FunctionType)
                and self._may_take_params(expected, param_types)
                else None
            )
            concrete_contextual_result = (
                contextual_result
                if contextual_result is not None and not contains_inference_var(contextual_result)
                else None
            )
            with self._return_context(concrete_contextual_result) as collected:
                body_type = self._check_expr(node.body, expected=concrete_contextual_result)
                return_provenance = tuple(self._return_collected_provenance_stack[-1])
            if concrete_contextual_result is not None:
                if not isinstance(body_type, BottomType):
                    self._assert_assignable_from(
                        body_type, concrete_contextual_result, node.span, node.body
                    )
                result_type = concrete_contextual_result
            elif isinstance(contextual_result, EnumType) and self._widens_to_enum(
                values := [
                    value for value in (*collected, body_type) if not isinstance(value, BottomType)
                ],
                contextual_result,
            ):
                # A lambda body is a direct value boundary even when the lambda
                # itself occupies a nested generic function slot. Widen enum
                # members and subsets here, before exact function-type
                # unification, so their arguments contribute to this
                # instantiation without making containers or arbitrary nested
                # types covariant.
                engine = self._active_inference_engine()
                for value in values:
                    wanted, got = engine.zonk(contextual_result), engine.zonk(value)
                    try:
                        engine.unify(
                            value,
                            contextual_result,
                            engine.origin(
                                node.body.span,
                                role=ConstraintRole.EXPECTED_RESULT,
                                subject="lambda's result",
                                named=False,
                            ),
                        )
                    except InferenceError as exc:
                        raise _InferenceConstraintError(
                            "the lambda's result", wanted, got, original=exc
                        ) from exc
                result_type = engine.zonk(contextual_result)
            else:
                if isinstance(body_type, BottomType) and not collected:
                    raise AglTypeError(
                        "Cannot infer return type of lambda: its body never yields a value. "
                        "Add a return type annotation.",
                        span=node.span,
                    )
                try:
                    result_type = self._unify_branch_types(
                        [*collected, body_type], node.span, "Return values of the lambda"
                    )
                except AglTypeError as exc:
                    raise AglTypeError(
                        f"{exc} Cannot infer return type of lambda; add a return type annotation.",
                        span=node.span,
                        related=exc.related,
                    ) from exc
            self._set_inferred_return_expr_provenance(
                node.node_id,
                self._provenance_for_result(result_type, (node.body,))
                | self._provenance_for_return_result(result_type, return_provenance),
            )

        return FunctionType(params=tuple(param_types), result=result_type)

    def _widens_to_enum(self, values: Sequence[Type], enum: EnumType) -> bool:
        """Whether all *values* are of *enum*, its members or subsets, and not all of *enum*."""
        table = self._env.type_table
        members = table.enum_member_ids(enum).keys()
        return any(
            not (isinstance(value, EnumType) and value.decl_id == enum.decl_id) for value in values
        ) and all(
            (
                isinstance(value, RecordType)
                and table.enum_member_by_decl(enum, value.decl_id) is not None
            )
            or (isinstance(value, EnumType) and table.enum_member_ids(value).keys() <= members)
            for value in values
        )

    # --- if ---

    def _check_if(self, node: If, *, expected: Type | None) -> Type:
        has_else = any(isinstance(b.cond, ElseSentinel) for b in node.branches)
        branch_types: list[Type] = []
        body_expected = expected if has_else else UnitType()
        for branch in node.branches:
            if not isinstance(branch.cond, ElseSentinel):
                cond_type = self._check_expr(branch.cond, expected=None)
                try:
                    self._require_bool_condition(cond_type, branch.cond.span, "if")
                except AglTypeError as exc:
                    raise self._frame_inferred_return_error(exc, exprs=(branch.cond,)) from exc
            bt = self._check_expr(branch.body, expected=body_expected)
            if not has_else:
                self._assert_assignable_from(bt, UnitType(), branch.body.span, branch.body)
            if has_else:
                branch_types.append(self._branch_evidence(bt, body_expected, branch.body))
            else:
                branch_types.append(bt)

        if not has_else:
            return UnitType()

        try:
            result = self._unify_branch_types(
                branch_types, node.span, "If expression branches", node_id=node.node_id
            )
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(
                exc, exprs=tuple(branch.body for branch in node.branches)
            ) from exc
        self._set_inferred_return_expr_provenance(
            node.node_id,
            self._provenance_for_result(result, tuple(branch.body for branch in node.branches)),
        )
        return result

    # --- case ---

    def _check_case(self, node: Case, *, expected: Type | None) -> Type:
        subj_type = self._check_expr(node.subject, expected=None)
        subject_provenance = self._inferred_return_provenance_for_exprs((node.subject,))
        branch_types: list[Type] = []
        for branch in node.branches:
            try:
                self._bind_pattern_types(
                    branch.pattern, subj_type, branch, candidate_provenance=subject_provenance
                )
                self._select_match_site_pattern_slots(branch)
            except AglTypeError as exc:
                raise self._frame_inferred_return_error(exc, exprs=(node.subject,)) from exc
            bt = self._check_expr(branch.body, expected=expected)
            branch_types.append(self._branch_evidence(bt, expected, branch.body))
        try:
            result = self._unify_branch_types(
                branch_types, node.span, "Case expression branches", node_id=node.node_id
            )
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(
                exc, exprs=tuple(branch.body for branch in node.branches)
            ) from exc
        # Catch-all patterns need no shape; enclosing expressions can still constrain it.
        subj_type = self._active_inference_engine().zonk(subj_type)
        if isinstance(subj_type, InferenceVarType):
            self._active_region().finalization_obligations.append(
                _PendingCaseSubject(subj_type, node.subject.span)
            )
        else:
            self._check_case_subject(subj_type, node.subject.span)
        self._set_inferred_return_expr_provenance(
            node.node_id,
            self._provenance_for_result(result, tuple(branch.body for branch in node.branches)),
        )
        return result

    @staticmethod
    def _check_case_subject(subject_type: Type, span: SourceSpan) -> None:
        if isinstance(subject_type, TraitType):
            raise AglTypeError(
                f"Cannot match on a value of trait type '{subject_type!r}'.", span=span
            )

    # --- loop ---

    def _check_loop(self, node: Loop) -> Type:
        if node.bound is not None:
            bound_type = self._check_expr(node.bound, expected=None)
            with self._frame_direct_candidate_use(exprs=(node.bound,)):
                if not self._is_type_or_bottom(bound_type, IntType):
                    raise AglTypeError(
                        f"Do-loop bound must be int; got '{bound_type!r}'.",
                        span=node.bound.span,
                    )
        if node.for_range_to is not None:
            # Integer-range for: for VAR in a to/downto b [by k]; a range has a start.
            range_start = cast(Expr, node.for_iter)
            start_type = self._check_expr(range_start, expected=None)
            with self._frame_direct_candidate_use(exprs=(range_start,)):
                if not self._is_type_or_bottom(start_type, IntType):
                    raise AglTypeError(
                        f"'for' range start must be int; got '{start_type!r}'.",
                        span=range_start.span,
                    )
            to_type = self._check_expr(node.for_range_to, expected=None)
            with self._frame_direct_candidate_use(exprs=(node.for_range_to,)):
                if not self._is_type_or_bottom(to_type, IntType):
                    raise AglTypeError(
                        f"'for' range bound must be int; got '{to_type!r}'.",
                        span=node.for_range_to.span,
                    )
            if node.for_range_step is not None:
                by_type = self._check_expr(node.for_range_step, expected=None)
                with self._frame_direct_candidate_use(exprs=(node.for_range_step,)):
                    if not self._is_type_or_bottom(by_type, IntType):
                        raise AglTypeError(
                            f"'for' range step must be int; got '{by_type!r}'.",
                            span=node.for_range_step.span,
                        )
                # Static guard: a literal step <= 0 is always wrong.
                # IntLit(0) → zero; UnaryNeg(IntLit(k)) with k >= 1 → always negative.
                by_expr = node.for_range_step
                if isinstance(by_expr, IntLit) and by_expr.value <= 0:
                    raise AglTypeError(
                        f"Loop step must be positive; got a literal step of {by_expr.value}.",
                        span=by_expr.span,
                    )
                if isinstance(by_expr, UnaryNeg) and isinstance(by_expr.operand, IntLit):
                    raise AglTypeError(
                        "Loop step must be positive; got a literal negative step.",
                        span=by_expr.span,
                    )
            self._env.set_binding_type(node.node_id, IntType())
        elif node.for_iter is not None:
            # Collection for: for VAR in COLLECTION
            iter_type = self._check_operand(node.for_iter)
            with self._frame_direct_candidate_use(exprs=(node.for_iter,)):
                if isinstance(iter_type, ArrayType):
                    elem_type: Type = iter_type.elem
                elif isinstance(iter_type, DictType):
                    elem_type = iter_type.key
                elif isinstance(iter_type, TextType):
                    elem_type = TextType()
                else:
                    raise AglTypeError(
                        f"'for' collection must be array[T], dict[K,V], or text; "
                        f"got '{iter_type!r}'.",
                        span=node.for_iter.span,
                    )
            self._env.set_binding_type(node.node_id, elem_type)
            self._set_inferred_return_binding_provenance(
                node.node_id,
                self._provenance_for_container_result(elem_type, node.for_iter, on="key"),
            )
        if node.while_cond is not None:
            while_type = self._check_expr(node.while_cond, expected=None)
            with self._frame_direct_candidate_use(exprs=(node.while_cond,)):
                self._require_bool_condition(while_type, node.while_cond.span, "while")
        self._check_discarded(node.body)
        if node.until_cond is not None:
            cond_type = self._check_expr(node.until_cond, expected=None)
            with self._frame_direct_candidate_use(exprs=(node.until_cond,)):
                self._require_bool_condition(cond_type, node.until_cond.span, "until")
        return UnitType()

    def _check_discarded(self, expr: Expr) -> None:
        """Check *expr* as a discarded-value position: it must be `unit` or bottom."""
        expr_type = self._check_expr(expr, expected=UnitType())
        self._assert_assignable_from(expr_type, UnitType(), expr.span, expr)

    # --- try ---

    def _check_try(self, node: Try, *, expected: Type | None) -> Type:
        body_type = self._branch_evidence(
            self._check_expr(node.body, expected=expected), expected, node.body
        )
        handler_types: list[Type] = [body_type]
        handler_bodies: list[Expr] = []
        earlier_clause_types: list[ExceptionType | None] = []
        for clause in node.handlers:
            ht, clause_type = self._check_catch_clause(clause, expected=expected)
            self._check_catch_reachable(clause, clause_type, earlier_clause_types)
            earlier_clause_types.append(clause_type)
            handler_types.append(self._branch_evidence(ht, expected, clause.body))
            handler_bodies.append(clause.body)
        try:
            result = self._unify_branch_types(
                handler_types, node.span, "Try expression branches", node_id=node.node_id
            )
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(
                exc, exprs=(node.body, *handler_bodies)
            ) from exc
        self._set_inferred_return_expr_provenance(
            node.node_id, self._provenance_for_result(result, (node.body, *handler_bodies))
        )
        if node.finalizer is not None:
            self._check_discarded(node.finalizer)
        return result

    def _check_catch_clause(
        self, clause: CatchClause, *, expected: Type | None
    ) -> tuple[Type, ExceptionType | None]:
        """Check a catch clause; also return its resolved type, or ``None`` for `_`."""
        clause_type: ExceptionType | None
        if clause.exc_type is None or clause.exc_type == "_":
            exc_type: ExceptionType = self._env.type_table.exception_root()
            clause_type = None
        else:
            resolved = self._env.resolve_selected_type_name(
                clause.node_id, clause.exc_type, span=clause.span
            )
            if not isinstance(resolved, ExceptionType):
                raise AglTypeError(
                    f"'{clause.exc_type}' is not an exception type.",
                    span=clause.span,
                )
            exc_type = resolved
            self._builtins.check_caught_exception_contract(exc_type, span=clause.span)
            clause_type = exc_type
        if clause.binding is not None:
            self._env.set_binding_type(clause.node_id, exc_type)
        return self._check_expr(clause.body, expected=expected), clause_type

    def _check_catch_reachable(
        self,
        clause: CatchClause,
        clause_type: ExceptionType | None,
        earlier: list[ExceptionType | None],
    ) -> None:
        """Reject *clause* when an earlier handler already catches everything it would.

        An earlier `_` (``None``) or built-in ``Exception`` root catches
        everything; otherwise *clause* is unreachable when an earlier handler's
        type equals its own or is one of its ancestors.
        """
        table = self._env.type_table
        for earlier_type in earlier:
            if earlier_type is None or table.is_builtin_exception_root(earlier_type.decl_id):
                raise AglTypeError(
                    "This catch handler can never match: an earlier handler already"
                    " catches everything. Move this one before it.",
                    span=clause.span,
                )
            if clause_type is not None and (
                earlier_type.decl_id == clause_type.decl_id
                or table.is_exception_ancestor(earlier_type.decl_id, clause_type.decl_id)
            ):
                raise AglTypeError(
                    f"This catch handler can never match: an earlier handler for"
                    f" '{earlier_type!r}' already catches '{clause_type!r}'.",
                    span=clause.span,
                )

    # --- raise ---

    def _infer_raise(self, node: Raise) -> BottomType:
        if node.exc is None:
            return BottomType()
        exc_type = self._check_operand(node.exc)
        if not isinstance(exc_type, ExceptionType):
            error = AglTypeError(
                f"'raise' requires an exception value, such as 'Abort(message = …)'; "
                f"got '{exc_type!r}'.",
                span=node.exc.span,
            )
            raise self._frame_inferred_return_error(error, exprs=(node.exc,)) from error
        return BottomType()

    # --- return ---

    def _check_return(self, node: Return) -> BottomType:
        # Scope resolution rejects a ``return`` outside a function.
        expected = self._return_expected_stack[-1]
        if (
            self._candidate is not None
            and node.value is not None
            and len(self._return_collected_stack) == self._candidate.return_depth
        ):
            self._candidate.result_nodes.update(
                item.node_id for item in result_positions(node.value)
            )
        value_type = (
            UnitType() if node.value is None else self._check_expr(node.value, expected=expected)
        )
        if expected is None:
            self._return_collected_stack[-1].append(value_type)
            self._return_collected_provenance_stack[-1].append(
                (
                    value_type,
                    self._provenance_for_result(
                        value_type, () if node.value is None else (node.value,)
                    ),
                )
            )
        else:
            self._assert_assignable_from(
                value_type, expected, node.span, node if node.value is None else node.value
            )
        return BottomType()

    # --- template ---

    def _check_template(self, node: Template) -> TextType:
        for seg in node.segments:
            if isinstance(seg, InterpSegment):
                seg_type = self._check_expr(seg.expr, expected=None)
                self._holes[seg.node_id] = seg.expr.node_id
                self._require_show(seg_type, seg.node_id, seg.span)
        return TextType()

    # --- binary ops ---

    @staticmethod
    def _is_type_or_bottom(t: Type, *allowed: type[Type]) -> bool:
        """Whether ``t`` is one of ``allowed`` or the bottom type.

        A bottom-typed operand (from ``return``/``raise``) is accepted wherever a
        concrete operand type is required, since bottom is assignable to any type.
        """
        return isinstance(t, allowed) or isinstance(t, BottomType)

    def _judge_not(self, node: UnaryNot, operand_type: Type) -> Type:
        if not isinstance(operand_type, BoolType):
            raise self._frame_inferred_return_error(
                AglTypeError(
                    f"'not' requires a bool operand; got '{operand_type!r}'.",
                    span=node.operand.span,
                ),
                exprs=(node.operand,),
            )
        return BoolType()

    def _when_operands_solved[R](
        self,
        types: Sequence[Type],
        admissible: Callable[[tuple[Type, ...]], bool],
        judge: Callable[[], R],
        placeholder: Callable[[tuple[Type, ...]], R],
    ) -> R:
        """Judge operand *types*; a candidate pass with an unresolved part defers.

        The deferral yields the placeholder result ``placeholder(resolved)`` while
        *admissible* holds: the operands may still become valid, and the construct
        gives return evidence without choosing an operand type. Otherwise it judges
        now, so the error surfaces at the construct.
        """
        engine = self._active_inference_engine()

        def judged(*_: Type) -> R:
            return judge()

        def defer() -> R:
            resolved = tuple(engine.zonk(typ) for typ in types)
            return placeholder(resolved) if admissible(resolved) else judge()

        return engine.when_solved(types, judged, defer)

    @staticmethod
    def _same_family_admissible(operands: tuple[Type, ...]) -> bool:
        """Whether every known operand of an arithmetic operation is ``int`` or ``decimal``."""
        return all(
            isinstance(typ, (InferenceVarType, BottomType, IntType, DecimalType))
            for typ in operands
        )

    def _same_family_placeholder(self, operands: tuple[Type, ...]) -> Type:
        """Provisional result of an arithmetic operation over partly unresolved operands."""
        concrete = [typ for typ in operands if isinstance(typ, (IntType, DecimalType))]
        if any(isinstance(typ, DecimalType) for typ in concrete):
            return DecimalType()
        if concrete:
            return IntType()
        # Both operands are still unresolved provisional results. Their families
        # need not agree (``int + decimal`` is legal and widens to ``decimal``),
        # so forcing them equal would spuriously reject valid mixed-numeric mutual
        # recursion. Yield a fresh provisional result and leave the operation's
        # type for later concrete evidence; an unsolved result requires an
        # annotation like any other underconstrained group.
        return self._fresh_variable()

    def _in_operands_admissible(self, operands: tuple[Type, ...]) -> bool:
        """Whether partially known membership operands could form a valid operation."""
        left, right = operands
        if isinstance(right, InferenceVarType):
            return True
        if isinstance(right, ArrayType):
            # Defer while the element type is still unresolved; a concrete
            # element type must already satisfy 'Eq' to keep deferring, or
            # '_check_in_op' raises with a precise diagnostic now.
            return self._goal_may_hold(BuiltinTrait.EQ, right.elem)
        if isinstance(right, TextType):
            return contains_inference_var(left) or isinstance(left, (TextType, BottomType))
        if isinstance(right, DictType):
            # Defer while the key type is still unresolved; a concrete key
            # type must already be assignable and satisfy 'Hashable' to keep
            # deferring, or '_check_in_op' raises with a precise diagnostic now.
            if contains_inference_var(right.key):
                return True
            return contains_inference_var(left) or (
                is_assignable_in(self._env.type_table, left, right.key)
                and self._goal_may_hold(BuiltinTrait.HASHABLE, right.key)
            )
        return False

    def _goal_may_hold(self, kind: BuiltinTrait, typ: Type) -> bool:
        """Whether ``kind[typ]`` holds here or awaits an unsolved part of *typ*."""
        return goal_may_hold(
            self._env.type_table.builtin_trait(kind, (typ,)),
            self._env.type_table,
            self._zonk_givens(self._current_givens),
        )

    def _equality_admissible(self, operands: tuple[Type, ...]) -> bool:
        """Whether every equality operand is bottom or may satisfy ``Eq``."""
        return all(
            isinstance(typ, BottomType) or self._goal_may_hold(BuiltinTrait.EQ, typ)
            for typ in operands
        )

    def _check_binary_op(self, node: BinaryOp) -> Type:
        if node.op in (BinOp.EQ, BinOp.NEQ):
            # Check both before settling: the right may constrain the left or diverge.
            left_type = self._check_expr(node.left, expected=None)
            right_type = self._check_expr(node.right, expected=None)
        else:
            left_type = self._check_operand(node.left)
            right_type = self._check_operand(node.right)
        try:
            result = self._check_binary_operands(
                node.op,
                left_type,
                right_type,
                node_id=node.node_id,
                span=node.span,
                left_span=node.left.span,
                right_span=node.right.span,
                provenance=frozenset(
                    self._inferred_return_provenance_for_exprs((node.left, node.right))
                ),
            )
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(exc, exprs=(node.left, node.right)) from exc
        if node.op in (BinOp.ADD, BinOp.SUB, BinOp.MUL):
            self._set_inferred_return_expr_provenance(
                node.node_id, self._provenance_for_result(result, (node.left, node.right))
            )
        return result

    def _check_operator_ref(self, node: OperatorRef, *, expected: Type | None) -> FunctionType:
        """Type ``(op)`` as the eta closure over its context's operand types.

        Operands unknown here are selected once the inference region supplies them.
        """
        if isinstance(expected, FunctionType) and len(expected.params) == 2:
            function_type = expected
        else:
            engine = self._active_inference_engine()
            function_type = FunctionType(
                params=(engine.fresh(), engine.fresh()),
                result=engine.fresh(),
            )
        region = self._active_region()
        region.operator_values.append((node, function_type))
        self._resolve_operator_values(region)
        return function_type

    def _resolve_operator_values(self, region: _InferenceRegion, *, require: bool = False) -> None:
        """Check pending operator values whose operand types are now known.

        Each selection can solve another value's operands, so iterate to a fixpoint.
        """
        engine = region.engine
        progress = True
        while progress:
            progress = False
            for pending in tuple(region.operator_values):
                node, function_type = pending
                left, right = (engine.zonk(param) for param in function_type.params)
                if contains_inference_var(left) or contains_inference_var(right):
                    continue
                region.operator_values.remove(pending)
                progress = True
                op_result = self._check_binary_operands(
                    node.op,
                    left,
                    right,
                    node_id=node.node_id,
                    span=node.span,
                    left_span=node.span,
                    right_span=node.span,
                )
                result = engine.zonk(function_type.result)
                if not contains_inference_var(result):
                    self._assert_assignable_from(op_result, result, node.span, node)
                    continue
                try:
                    engine.unify(
                        result,
                        op_result,
                        engine.origin(
                            node.span,
                            role=ConstraintRole.EXPECTED_RESULT,
                            subject=f"({node.op.symbol})",
                        ),
                    )
                except InferenceError as exc:
                    raise _InferenceConstraintError(
                        f"the result of '({node.op.symbol})'", result, op_result, original=exc
                    ) from exc
        if require and region.operator_values:
            node = region.operator_values[0][0]
            raise AglTypeError(
                f"Cannot infer operand types for '({node.op.symbol})'; "
                "add a function type annotation.",
                span=node.span,
            )

    def _check_binary_operands(
        self,
        op: BinOp,
        left_type: Type,
        right_type: Type,
        *,
        node_id: int,
        span: SourceSpan,
        left_span: SourceSpan,
        right_span: SourceSpan,
        provenance: frozenset[int] = frozenset(),
    ) -> Type:
        """Check ``left op right`` operand types; return the operation's result type.

        *provenance* names the inferred-return functions behind the operands.
        """
        operands = (left_type, right_type)
        if op in (BinOp.AND, BinOp.OR):
            return self._when_operands_solved(
                operands,
                _BOOL_OPERANDS,
                lambda: self._judge_and_or(op, operands, left_span, right_span),
                lambda _: BoolType(),
            )
        if op in (BinOp.EQ, BinOp.NEQ):
            return self._when_operands_solved(
                operands,
                self._equality_admissible,
                lambda: self._judge_equality(op, operands, node_id, span, provenance),
                lambda _: BoolType(),
            )
        if op in (BinOp.LT, BinOp.LE, BinOp.GT, BinOp.GE):
            return self._when_operands_solved(
                operands,
                _ORDERED_OPERANDS,
                lambda: self._judge_ordering(operands, span),
                lambda _: BoolType(),
            )
        if op == BinOp.IN:
            return self._when_operands_solved(
                operands,
                self._in_operands_admissible,
                lambda: self._judge_in_op(operands, node_id, span, provenance),
                lambda _: BoolType(),
            )
        if op in (BinOp.ADD, BinOp.SUB, BinOp.MUL):
            return self._when_operands_solved(
                operands,
                self._same_family_admissible,
                lambda: self._judge_arithmetic(operands, span, op.symbol),
                self._same_family_placeholder,
            )
        if op == BinOp.DIV:
            return self._when_operands_solved(
                operands,
                _NUMERIC_OPERANDS,
                lambda: self._judge_division(operands, span),
                lambda _: DecimalType(),
            )
        raise AglTypeError(  # pragma: no cover
            f"Unknown binary operator: {op!r}",
            span=span,
        )

    def _judge_and_or(
        self,
        op: BinOp,
        operands: tuple[Type, Type],
        left_span: SourceSpan,
        right_span: SourceSpan,
    ) -> Type:
        left_type, right_type = operands
        if not self._is_type_or_bottom(left_type, BoolType):
            raise AglTypeError(
                f"'{op.symbol}' requires bool operands; left operand has type '{left_type!r}'.",
                span=left_span,
            )
        if not self._is_type_or_bottom(right_type, BoolType):
            raise AglTypeError(
                f"'{op.symbol}' requires bool operands; right operand has type '{right_type!r}'.",
                span=right_span,
            )
        return BoolType()

    def _judge_equality(
        self,
        op: BinOp,
        operands: tuple[Type, Type],
        node_id: int,
        span: SourceSpan,
        provenance: frozenset[int],
    ) -> Type:
        left_type, right_type = operands
        if isinstance(left_type, BottomType) or isinstance(right_type, BottomType):
            return BoolType()
        left_type = self._known_operand_type(left_type)
        right_type = self._known_operand_type(right_type)
        if not comparable_shape(left_type, right_type, self._env.type_table):
            left, right = map(self._describe_failed_operand, operands)
            raise AglTypeError(
                f"Equality operands must have the same type; got '{left}' and '{right}'."
                f"{self._enum_cast_hint(left_type, right_type)}",
                span=span,
            )
        self._require_builtin_trait(
            BuiltinTrait.EQ,
            (left_type, right_type),
            node_id=node_id,
            span=span,
            subject=f"'{op.symbol}'",
            provenance=provenance,
        )
        return BoolType()

    def _judge_ordering(self, operands: tuple[Type, Type], span: SourceSpan) -> Type:
        left_type, right_type = operands
        self._reject_abstract_operands(operands, span, "Ordering")
        numeric_pair = self._is_type_or_bottom(
            left_type, IntType, DecimalType
        ) and self._is_type_or_bottom(right_type, IntType, DecimalType)
        text_pair = self._is_type_or_bottom(left_type, TextType) and self._is_type_or_bottom(
            right_type, TextType
        )
        if not (numeric_pair or text_pair):
            raise AglTypeError(
                f"Ordering operators require both operands to be numeric "
                f"(int or decimal) or both to be text; "
                f"got '{left_type!r}' and '{right_type!r}'.",
                span=span,
            )
        return BoolType()

    def _judge_division(self, operands: tuple[Type, Type], span: SourceSpan) -> Type:
        self._require_numeric_operands(operands, span, "/")
        return DecimalType()

    def _judge_arithmetic(self, operands: tuple[Type, Type], span: SourceSpan, symbol: str) -> Type:
        self._require_numeric_operands(operands, span, symbol)
        if any(isinstance(typ, DecimalType) for typ in operands):
            return DecimalType()
        return IntType()

    def _reject_abstract_operands(
        self, operands: tuple[Type, Type], span: SourceSpan, what: str
    ) -> None:
        """Reject an operand that is a bare type variable."""
        for typ in operands:
            if isinstance(typ, TypeVarType):
                raise _not_permitted_on_type_var(what, typ, span)

    def _require_numeric_operands(
        self,
        operands: tuple[Type, Type],
        span: SourceSpan,
        symbol: str,
    ) -> None:
        """Require ``int``/``decimal`` (or bottom) operands."""
        self._reject_abstract_operands(operands, span, f"Operation '{symbol}'")
        left_type, right_type = operands
        if not (
            self._is_type_or_bottom(left_type, IntType, DecimalType)
            and self._is_type_or_bottom(right_type, IntType, DecimalType)
        ):
            hint = ""
            if symbol == BinOp.ADD.symbol:
                texts = sum(isinstance(typ, TextType) for typ in operands)
                hint = (
                    "",
                    " Build text by interpolation, as in '\"%{x}%{y}\"'.",
                    " Use '++' to concatenate text.",
                )[texts]
            raise AglTypeError(
                f"'{symbol}' requires numeric operands; got '{left_type!r}' and "
                f"'{right_type!r}'.{hint}",
                span=span,
            )

    def _judge_in_op(
        self,
        operands: tuple[Type, Type],
        node_id: int,
        span: SourceSpan,
        provenance: frozenset[int],
    ) -> Type:
        left_type, right_type = operands
        if (
            self._is_type_or_bottom(left_type, TextType)
            and self._is_type_or_bottom(right_type, TextType)
            and (isinstance(left_type, BottomType) or convertible(left_type, right_type))
        ):
            return BoolType()
        if isinstance(right_type, ArrayType):
            if not is_assignable_in(self._env.type_table, left_type, right_type.elem):
                left, right = map(self._describe_failed_operand, operands)
                raise AglTypeError(
                    f"'in' element type mismatch: '{left}' in '{right}'."
                    f"{json_cast_hint(left_type, right_type.elem, self._env.type_table)}",
                    span=span,
                )
            self._require_constraint(
                BuiltinTrait.EQ,
                right_type.elem,
                node_id=node_id,
                span=span,
                subject="'in'",
                provenance=provenance,
            )
            return BoolType()
        if isinstance(right_type, DictType):
            if not is_assignable_in(self._env.type_table, left_type, right_type.key):
                left, right = map(self._describe_failed_operand, operands)
                raise AglTypeError(
                    f"'in' key type mismatch: '{left}' in '{right}'."
                    f"{json_cast_hint(left_type, right_type.key, self._env.type_table)}",
                    span=span,
                )
            self._require_constraint(
                BuiltinTrait.HASHABLE,
                right_type.key,
                node_id=node_id,
                span=span,
                subject="'in'",
                provenance=provenance,
            )
            return BoolType()
        if isinstance(right_type, BottomType):
            return BoolType()
        left, right = map(self._describe_failed_operand, operands)
        raise AglTypeError(
            f"'in' requires (text in text), (K in array[K]), or (K in dict[K, V]); "
            f"got '{left}' in '{right}'.",
            span=span,
        )

    # --- unary ---

    def _check_unary_neg(self, node: UnaryNeg) -> Type:
        t = self._check_operand(node.operand)
        with self._frame_direct_candidate_use(exprs=(node.operand,)):
            return self._when_solved(
                [t], lambda operand: self._judge_unary_neg(node, operand), lambda: t
            )

    def _judge_unary_neg(self, node: UnaryNeg, t: Type) -> Type:
        # Reject operations on bare type variables.
        if isinstance(t, TypeVarType):
            raise _not_permitted_on_type_var("Unary '-'", t, node.span)
        if not isinstance(t, (IntType, DecimalType)):
            raise AglTypeError(
                f"Unary '-' requires a numeric operand; got '{t!r}'.",
                span=node.span,
            )
        self._set_inferred_return_expr_provenance(
            node.node_id, self._provenance_for_result(t, (node.operand,))
        )
        return with_aliases(t, ())

    # --- is test ---

    def _check_is_test(self, node: IsTest) -> BoolType:
        expr_type = self._check_expr(node.expr, expected=None)
        with self._frame_direct_candidate_use(exprs=(node.expr,)):
            return self._when_solved(
                [expr_type],
                lambda subject: self._judge_is_test(node, subject),
                BoolType,
            )

    def _judge_is_test(self, node: IsTest, expr_type: Type) -> BoolType:
        # Reject operations on bare type variables.
        if isinstance(expr_type, TypeVarType):
            raise _not_permitted_on_type_var("'is'", expr_type, node.span)
        if isinstance(expr_type, ExceptionType):
            return self._check_exception_is_test(node, expr_type)
        if not isinstance(expr_type, EnumType):
            raise AglTypeError(
                "'is' / 'is not' requires an enum-typed or exception-typed left-hand side; "
                f"got '{expr_type!r}'.",
                span=node.span,
            )
        _constructor, member = self._select_enum_member(
            node.node_id,
            node.qualifier,
            node.variant,
            expr_type,
            self._resolved.is_test_constructor_candidates.get(node.node_id, ()),
            node.span,
            subject="'is' member",
        )
        self._record_selected_constructor_ref(node.node_id, ConstructorRef.for_nominal(member))
        return BoolType()

    def _check_exception_is_test(self, node: IsTest, exception_type: ExceptionType) -> BoolType:
        """Check ``is``/``is not`` whose left-hand side is an exception type.

        The right-hand side must name the same exception declaration, an
        ancestor, or a descendant, mirroring the cast matrix
        (``x is T`` ⟺ ``x as? T`` is ``Some``); an unrelated exception is a
        static error.
        """
        constructor = self._constructor_ref_for(node.node_id)
        if node.qualifier is None:
            matching = {
                candidate: related.decl_id
                for candidate in self._resolved.is_test_constructor_candidates.get(node.node_id, ())
                if (related := self._related_exception(exception_type, candidate)) is not None
            }
            constructor = self._unique_constructor_candidate(
                node.variant,
                node.span,
                exception_type,
                matching,
                subject="'is' member",
            )
        related = (
            None if constructor is None else self._related_exception(exception_type, constructor)
        )
        if related is None:
            raise AglTypeError(
                f"This test can never hold: '{node.variant}' is neither '{exception_type!r}' "
                "nor an ancestor or descendant of it.",
                span=node.span,
            )
        self._record_selected_constructor_ref(node.node_id, ConstructorRef.for_nominal(related))
        return BoolType()

    def _related_exception(
        self, exception_type: ExceptionType, candidate: ConstructorRef
    ) -> ExceptionType | None:
        """Return the exception *candidate* constructs when related to *exception_type*.

        Related means the same exception, an ancestor, or a descendant.
        """
        table = self._env.type_table
        constructed = constructed_template(self._env, candidate).template
        if not isinstance(constructed, ExceptionType):
            return None
        decl_id = constructed.decl_id
        target_id = exception_type.decl_id
        related = (
            decl_id == target_id
            or table.is_exception_ancestor(decl_id, target_id)
            or table.is_exception_ancestor(target_id, decl_id)
        )
        return constructed if related else None

    def _qualified_constructor_typed_call_error(self, span: SourceSpan) -> AglTypeError:
        return AglTypeError(
            "Type-qualified constructors take explicit type arguments on the type name; "
            "write 'Type[T]::Ctor(...)' instead of applying '::[T]' to the constructor.",
            span=span,
        )

    def _local_qualified_owner(
        self, qualifier: QualifierChain, span: SourceSpan
    ) -> tuple[Type | None, tuple[str, ...]]:
        """Return the type owning what *qualifier* selects inline, and its open parameters.

        An enum owns its inline members, a record its own constructor
        spellings. No type when scope recorded no owner's inline member for
        *qualifier*.
        """
        return self._env.owner_type_for_qualifier(
            qualifier, span=span, type_vars=self._current_type_vars
        ) or (None, ())

    # --- member access ---

    def _bound_method_type(
        self,
        method: MethodDef,
        receiver: Type,
        *,
        type_args: tuple[TypeExpr, ...] | None,
        expected: Type | None,
        node_id: int,
        span: SourceSpan,
        required_only: bool = False,
        explicit_target: Type | None = None,
    ) -> FunctionType:
        """Specialize *method* for *receiver* and remove its receiver parameter."""
        receiver_template = method.signature.params[0]
        substitutions: dict[str, Type] = {}
        engine = self._active_inference_engine()
        if method.supertrait_application is not None:
            # A supertrait's member takes the supertrait at the receiver's arguments.
            selected = self._env.type_table.traits_by_id()[cast(TraitType, receiver).decl_id]
            receiver = substitute(
                method.supertrait_application,
                dict(zip(selected.type_params, cast(TraitType, receiver).type_args, strict=True)),
            )
        if isinstance(receiver_template, (RecordType, EnumType, TraitType)):
            # Selection matched the receiver to the method's nominal receiver.
            nominal_receiver = cast(RecordType | EnumType | TraitType, receiver)
            substitutions = {
                template_arg.name: receiver_arg
                for template_arg, receiver_arg in zip(
                    receiver_template.type_args, nominal_receiver.type_args, strict=True
                )
                if isinstance(template_arg, TypeVarType)
            }
        elif isinstance(receiver_template, (ArrayType, DictType, TypeVarType)):
            # A trait method's receiver template is the type variable ``Self`` (or the
            # trait's first parameter): it binds to the receiver, and the trait's other
            # parameters stay unsolved until the method's trait goal fixes them.
            # Selection tests compatibility without changing inference state.
            # Unify again in the active engine to bind receiver variables.
            receiver_type_params = method.type_params[: method.receiver_type_param_arity]
            fresh = {name: engine.fresh() for name in receiver_type_params}
            freshened_template = (
                substitute(receiver_template, fresh) if fresh else receiver_template
            )
            engine.unify(
                freshened_template,
                receiver,
                engine.origin(span, role=ConstraintRole.RECEIVER_WIDENING, subject=method.name),
            )
            substitutions.update({name: engine.zonk(var) for name, var in fresh.items()})
        own_type_params = method.type_params[method.receiver_type_param_arity :]
        # Freshen the method's own type parameters in the same substitution pass
        # that applies the receiver's type arguments, rather than as a later,
        # separate pass over the already receiver-substituted signature. A
        # later pass cannot distinguish a method's own type parameter from a
        # same-spelled rigid variable the receiver substitution just
        # introduced (e.g. a caller's own generic parameter reaching the
        # receiver's type argument), and would rewrite both alike, capturing
        # the caller's variable.
        own_fresh: dict[str, InferenceVarType] = {name: engine.fresh() for name in own_type_params}
        combined: dict[str, Type] = {**substitutions, **own_fresh}
        # Written type arguments provide the context for checking explicit evidence.
        if type_args is not None:
            explicit = (
                {own_type_params[0]: explicit_target}
                if explicit_target is not None
                else self._resolve_explicit_type_args(
                    owner_name=method.name,
                    type_params=own_type_params,
                    type_args=type_args,
                    span=span,
                )
            )
            for name in own_type_params:
                engine.unify(
                    own_fresh[name],
                    explicit[name],
                    engine.origin(
                        span,
                        role=ConstraintRole.EXPLICIT_INSTANTIATION,
                        subject=method.name,
                        type_param=name,
                    ),
                )
        declared_signature = method_call_signature(self._env, method)
        self._register_trait_obligation(
            declared_signature.constraints,
            combined,
            node_id=node_id,
            span=span,
            subject=method.name,
            receiver_params=method.type_params[: method.receiver_type_param_arity],
            decl=method.decl_node_id,
        )
        specialized = substitute(method.signature, combined) if combined else method.signature
        parameter_indices = tuple(range(1, len(specialized.params)))
        if required_only:
            signature = declared_signature
            parameter_indices = tuple(
                index for index in parameter_indices if not signature.params[index].has_default
            )
        result = specialized.result
        if method.type_params:
            result = self._candidate_generic_result(
                callee_declaration_id=method.decl_node_id,
                type_args=tuple(combined[name] for name in method.type_params),
                result=result,
                span=span,
            )
        bound = FunctionType(
            params=tuple(specialized.params[index] for index in parameter_indices),
            result=result,
        )
        if method.is_builtin:
            bound = self._live_builtin_signature(bound)
        if type_args is not None:
            return engine.zonk(bound)
        if not own_type_params:
            return bound

        if required_only and method.is_builtin and method.name in {"ask", "ask-request"}:
            for name in own_type_params:
                self._defer_builtin_default(own_fresh[name], span, method.name)
        for name in own_type_params:
            engine.require_solved(
                own_fresh[name],
                engine.origin(
                    span,
                    role=ConstraintRole.EXPECTED_RESULT,
                    subject=method.name,
                    type_param=name,
                ),
            )
        if expected is not None:
            engine.complete_from_context(
                bound,
                expected,
                engine.origin(span, role=ConstraintRole.EXPECTED_RESULT, subject=method.name),
            )
        return bound

    def _check_specialized_field_access(
        self, field_access: FieldAccess, *, type_args: tuple[TypeExpr, ...]
    ) -> Type | _SelectedBuiltinMethod:
        """Check a member access carrying explicit type arguments and publish its type.

        This is reached both from value-position ``expr::[T]`` (``TypeApply``) and from
        a direct member call's typed-call syntax ``callee::[T](args)`` (``Call``), which
        route their explicit type arguments through a ``TypeApply`` and a bare ``Call``
        respectively rather than both wrapping a ``TypeApply`` node. Either way, the
        specialized member's type must be recorded on the inner ``FieldAccess`` node
        itself, not only returned to the immediate caller: partial lowering and
        direct-call argument coercion both read the callee's type straight off that
        node rather than off the outer node wrapping it. A selected built-in method
        publishes its type later, when its direct-call or receiver-capturing value
        route has specialized the host operation.
        """
        typ = self._check_field_access(field_access, type_args=type_args)
        if not isinstance(typ, _SelectedBuiltinMethod):
            self._record_node_type(field_access.node_id, typ)
        return typ

    def _require_field_access_type(
        self,
        node: FieldAccess,
        typ: Type | _SelectedBuiltinMethod,
        *,
        expected: Type | None,
        type_args: tuple[TypeExpr, ...] | None = None,
    ) -> Type:
        """Turn a selected builtin method into a receiver-capturing function value."""
        if not isinstance(typ, _SelectedBuiltinMethod):
            return typ
        method = typ.method
        explicit_target: Type | None = None
        own_type_params = method.type_params[method.receiver_type_param_arity :]
        if type_args and len(type_args) == 1 and len(own_type_params) == 1:
            explicit_target = self._env.resolve_type_expr(
                type_args[0], span=node.span, type_vars=self._current_type_vars
            )
        bound = self._bound_method_type(
            method,
            typ.receiver_type,
            type_args=type_args,
            expected=expected,
            node_id=node.node_id,
            span=node.span,
            required_only=True,
            explicit_target=explicit_target,
        )
        kind = BUILTIN_CALL_NAMES.get(typ.name)
        if kind is not None:
            if explicit_target is not None:
                self._record_explicit_builtin_target(node.node_id, explicit_target)
            target = (
                explicit_target
                if explicit_target is not None
                else TextType()
                if kind is BuiltinKind.ASK_REQUEST
                else bound.result
            )
            self._builtins.check_value(
                kind,
                node_id=node.node_id,
                target_type=target,
                result_type=bound.result,
                span=node.span,
                receiver_type=typ.receiver_type,
            )
        self._record_node_type(node.node_id, bound)
        return bound

    def _select_trait_member(
        self, obj_type: TraitType, name: str, span: SourceSpan
    ) -> MethodDef | None:
        """Select the member *name* of the trait *obj_type* applies or of a supertrait, if any."""
        table = self._env.type_table
        trait = table.traits_by_id()[obj_type.decl_id]
        found = find_trait_member(trait, name, table)
        if found is None:
            return None
        if isinstance(found, GoalFailure):
            raise AglTypeError(
                f"Member '{name}' of '{obj_type!r}' is ambiguous: it is reached along several "
                "supertrait paths, which may hold different values.",
                span=span,
            )
        declaring, path, member = found
        return trait_member_method(self._env, trait, member, declaring, path)

    def _select_member(self, obj_type: Type, name: str, span: SourceSpan) -> Type | _SelectedMethod:
        """Select a field (its type) or visible method, rejecting a field/method kind clash.

        Method candidates are one flat selection level (``method_candidates``):
        a record's own methods plus its counted owning enums', an exception's
        own plus its ancestors', an enum's own only. Visibility decides selection;
        the only priority is an inline member's declaring enum over enums merely
        referencing it (:meth:`_prefer_declaring_enum`), on this and the trait level.
        A trait value's own members come first. When the own level finds nothing,
        the trait level applies: a method of a trait that applies to the receiver
        (:meth:`_applicable_trait_methods`) — by a given or an instance for a user
        trait, by derivation for a builtin one — selected on the receiver itself or, for a
        member record, widened to an owning enum. Implied traits form a last level
        (:meth:`_select_trait_methods`).
        """
        if isinstance(obj_type, TraitType):
            member = self._select_trait_member(obj_type, name, span)
            if member is not None:
                return _SelectedMethod(member)
        fields: Mapping[str, Type] | None = None
        if isinstance(obj_type, ExceptionType):
            fields = self._env.type_table.exception_fields(obj_type)
        elif isinstance(obj_type, RecordType):
            fields = self._env.type_table.record_fields(obj_type)
        field_type = None if fields is None else fields.get(name)

        candidates = self._env.type_table.method_candidates(obj_type, name)
        visible = self._prefer_declaring_enum(
            obj_type, self._visible_methods(candidates), _receiver_enum_id
        )
        if field_type is not None and visible:
            declarations = _declaration_names(visible, self._reader())
            owner = self._field_owner_name(cast(RecordType | ExceptionType, obj_type), name)
            raise AglTypeError(
                f"Field '{owner}::{name}' and visible method {declarations} are ambiguous.",
                span=span,
                related=self._declaration_related(visible),
            )
        if field_type is not None:
            return field_type

        if len(visible) == 1:
            return _SelectedMethod(visible[0], self._own_widening(obj_type, visible[0]))
        if visible:
            declarations = _declaration_names(visible, self._reader())
            raise AglTypeError(
                f"Member '{name}' of '{obj_type!r}' is ambiguous between {declarations}.",
                span=span,
                related=self._declaration_related(visible),
            )
        # No visible candidate on the own level: the trait level may still apply.
        trait_candidates = self._trait_methods_named(name)
        visible_trait_methods = self._visible_methods(trait_candidates)
        applicable = self._select_trait_methods(obj_type, visible_trait_methods)
        if len(applicable) == 1:
            return applicable[0]
        if applicable and not all(selected.definite for selected in applicable):
            raise AglTypeError(
                f"Method '{name}' of '{obj_type!r}' may belong to several traits, but the "
                f"receiver's type {_RECEIVER_NOT_KNOWN_YET}",
                span=span,
                related=self._declaration_related([selected.method for selected in applicable]),
            )
        if applicable:
            # Sorted: the owning enums come in registration order, which caching varies.
            declarations = ", ".join(
                sorted(
                    f"'{_declaration_name(selected.method, self._reader())}' (for '"
                    + (
                        repr(obj_type)
                        if selected.widening is None
                        else qualified_decl_name(selected.widening[0])
                    )
                    + "')"
                    for selected in applicable
                )
            )
            raise AglTypeError(
                f"Method '{name}' of '{obj_type!r}' is ambiguous between the trait methods "
                f"{declarations}.",
                span=span,
                related=self._declaration_related(
                    [
                        method
                        for method in visible_trait_methods
                        if any(selected.method == method for selected in applicable)
                    ]
                ),
            )
        if candidates:
            raise self._method_not_visible(obj_type, name, candidates, span)
        if visible_trait_methods:
            raise self._no_instance_for_method(obj_type, name, visible_trait_methods, span)
        hidden = tuple(method for method in trait_candidates if method not in visible_trait_methods)
        applying = self._applicable_trait_methods(obj_type, hidden)
        if applying:
            raise self._method_not_visible(
                obj_type, name, [selected.method for selected in applying], span
            )
        raise self._no_member(obj_type, name, span)

    def _method_not_visible(
        self, obj_type: Type, name: str, methods: Sequence[MethodDef], span: SourceSpan
    ) -> AglTypeError:
        """Return the diagnostic for the *methods* a receiver has that no import brings here."""
        # No module can import the entry.
        modules = sorted({m.module_id.path_str() for m in methods if not m.module_id.is_entry})
        hint = f"; add {one_of([f"'import {module}'" for module in modules])}" if modules else ""
        return AglTypeError(
            f"Method '{name}' exists for '{obj_type!r}' but is not visible here{hint}.",
            span=span,
            related=self._declaration_related(methods),
        )

    def _no_member(self, obj_type: Type, field: str, span: SourceSpan) -> AglTypeError:
        """Return the diagnostic for a member the receiver declares neither way.

        It tells what to write instead: a space where *field* looks like a verbatim literal
        written without one (``a.ask$ "hi"``), the enum member that has the field, or the
        members the receiver has.
        """
        if isinstance(obj_type, TypeVarType):
            return _no_type_var_members(obj_type, "fields or methods", span)
        if isinstance(obj_type, (RecordType, EnumType, ExceptionType)):
            subject = f"{obj_type.kind.capitalize()} '{obj_type!r}'"
        elif isinstance(obj_type, TraitType):
            subject = f"Trait value '{obj_type!r}'"
        else:
            subject = f"Type '{obj_type!r}'"
        hint = dollar_spacing_hint(field) or (
            self._enum_member_field_hint(obj_type, field)
            or name_hint(field, self._member_names(obj_type), "known fields and methods")
        )
        return AglTypeError(f"{subject} has no field or method '{field}'.{hint}", span=span)

    def _enum_member_field_hint(self, obj_type: Type, field: str) -> str:
        """Say which members of the enum *obj_type* have *field*; empty if none, or no enum."""
        if not isinstance(obj_type, EnumType):
            return ""
        table = self._env.type_table
        owners = [
            f"'{_spell_declared(member, self._reader())}'"
            for member in table.enum_members(obj_type)
            if field in table.record_fields(member)
        ]
        if not owners:
            return ""
        return f" It belongs to {one_of(owners)}; select the member first, with 'case' or 'as'."

    def _member_names(self, obj_type: Type) -> tuple[str, ...]:
        """The fields, then the visible methods, that can be selected on *obj_type*."""
        table = self._env.type_table
        fields: Iterable[str] = ()
        if isinstance(obj_type, TraitType):
            trait = table.traits_by_id()[obj_type.decl_id]
            names = {member.name for other in table.traits() for member in other.members}
            fields = sorted(name for name in names if find_trait_member(trait, name, table))
        elif isinstance(obj_type, ExceptionType):
            fields = table.exception_fields(obj_type)
        elif isinstance(obj_type, RecordType):
            fields = table.record_fields(obj_type)
        methods = (
            name
            for name in table.method_names(obj_type)
            if self._visible_methods(table.method_candidates(obj_type, name))
            or self._applicable_trait_methods(
                obj_type, self._visible_methods(self._trait_methods_named(name))
            )
        )
        return (*fields, *methods)

    def _select_trait_methods(
        self, obj_type: Type, methods: tuple[MethodDef, ...]
    ) -> tuple[_SelectedMethod, ...]:
        """Select the trait *methods* applying to *obj_type*, an implied trait's last.

        A method of an implied trait is considered only when no other one applies.
        """
        table = self._env.type_table
        for level in (False, True):
            selected = self._prefer_declaring_enum(
                obj_type,
                self._applicable_trait_methods(
                    obj_type,
                    tuple(
                        method
                        for method in methods
                        if table.is_implied(_owning_trait(method)) is level
                    ),
                ),
                _widening_enum_id,
            )
            if selected:
                break
        return selected

    def _trait_methods_named(self, name: str) -> tuple[MethodDef, ...]:
        """Return every method named *name* of a current trait: derived and self-members alike."""
        table = self._env.type_table
        traits = table.traits_by_id()
        methods: list[MethodDef] = []
        for trait_id in table.trait_methods_named(name):
            trait = traits[trait_id]
            methods.extend(table.derived_methods(trait_id, name))
            methods.extend(
                trait_receiver_method(self._env, trait, member)
                for member in trait.self_members(name)
            )
        return tuple(methods)

    def _applicable_trait_methods(
        self, obj_type: Type, methods: tuple[MethodDef, ...]
    ) -> tuple[_SelectedMethod, ...]:
        """Select each of the trait *methods* on the receiver *obj_type* its trait applies to.

        Views of the receiver are tried in order: the receiver itself, then, for a member
        record, its owning enums, to which it then widens. A method is selected at the first
        view its trait applies to (:func:`~agnette.agl.semantics.traits.trait_applicability`); a
        later view is not considered. Only several owning enums at the same view, or
        several methods, yield several selections.
        """
        table = self._env.type_table
        givens = self._zonk_givens(self._current_givens)

        def applicability(trait: DeclId, receiver: Type) -> Applicability:
            return trait_applicability(trait, receiver, table, givens, self._env.instance_modules)

        def selections(method: MethodDef) -> tuple[_SelectedMethod, ...]:
            trait = _owning_trait(method)
            own = applicability(trait, obj_type)
            if own is not Applicability.NO:
                return (_SelectedMethod(method, definite=own is Applicability.DEFINITELY),)
            if not isinstance(obj_type, RecordType):
                return ()
            views = (
                (
                    enum_def,
                    bindings,
                    applicability(
                        trait,
                        enum_def.enum_handle(
                            tuple(
                                bindings[param] if param in bindings else InferenceVarType()
                                for param in enum_def.type_params
                            )
                        ),
                    ),
                )
                for enum_def, bindings in table.owning_enums_for_selection(obj_type)
            )
            return tuple(
                _SelectedMethod(method, (enum_def, bindings), applies is Applicability.DEFINITELY)
                for enum_def, bindings, applies in views
                if applies is not Applicability.NO
            )

        return tuple(selected for method in methods for selected in selections(method))

    def _no_instance_for_method(
        self, obj_type: Type, name: str, methods: tuple[MethodDef, ...], span: SourceSpan
    ) -> AglTypeError:
        """Return the diagnostic for trait methods *name* whose traits all lack *obj_type*.

        No given or instance matches even with the receiver's unknown parts (spelled ``…``)
        left open: a receiver one could match once they are fixed is not reported here.
        """
        table = self._env.type_table
        reader = self._reader()
        traits = {
            _owning_trait(method): table.traits_by_id()[_owning_trait(method)] for method in methods
        }
        spelled = {
            decl_id: spell_nominal(*table.trait_source_key(decl_id), decl_id, reader=reader)
            for decl_id in traits
        }
        names = " or ".join(f"'{spelling}'" for spelling in sorted(spelled.values()))
        message = (
            f"Method '{name}' belongs to {names}, but there is no instance of "
            f"{'it' if len(traits) == 1 else 'them'} for '{obj_type!r}'."
        )
        if free_type_vars(obj_type) and not contains_inference_var(obj_type):
            hints = [
                f"{spelled[decl_id]}[{obj_type!r}]"
                for decl_id, trait in traits.items()
                if len(trait.type_params) == 1
            ]
            if hints:
                message += f" {_constraint_hint(hints)}."
        return AglTypeError(message, span=span, related=self._declaration_related(methods))

    def _visible_methods(self, candidates: tuple[MethodDef, ...]) -> tuple[MethodDef, ...]:
        """Filter method candidates through declarations reachable by this module."""
        return tuple(
            method
            for method in candidates
            if method.declaration_key in self._resolved.reachable_declarations
        )

    def _reader(self) -> Reader:
        """The module whose spelling diagnostics use."""
        return Reader(self._module_id, self._resolved.declared_segments)

    def _declaration_related(
        self, declarations: Sequence[MethodDef | InstanceDef]
    ) -> tuple[tuple[str, SourceSpan], ...]:
        """Return declaration locations for member-selection and instance diagnostics."""
        return tuple(
            (
                f"'{_declaration_name(declaration, self._reader())}' is declared here",
                declaration_span,
            )
            for declaration in declarations
            if (declaration_span := self._declaration_spans.get(declaration.declaration_key))
            is not None
        )

    def _field_owner_name(self, obj_type: RecordType | ExceptionType, name: str) -> str:
        """Return the declaration path that owns a selected field."""
        owner_ids: tuple[int, ...] = (obj_type.decl_id,)
        if isinstance(obj_type, ExceptionType):
            owner_ids += tuple(
                ancestor.decl_node_id
                for ancestor in self._env.type_table.ancestor_defs(obj_type.decl_id)
            )
        typedefs = [self._env.type_table.typedef_of(owner_id) for owner_id in owner_ids]
        owner = next(
            (
                typedef
                for typedef in typedefs
                if any(field_name == name for field_name, _field_type in typedef.fields)
            ),
            typedefs[0],
        )
        return qualified_decl_name(owner)

    def _prefer_declaring_enum[C](
        self, obj_type: Type, candidates: tuple[C, ...], enum_of: Callable[[C], DeclId | None]
    ) -> tuple[C, ...]:
        """Drop referencing enums' candidates for member *obj_type* if its declaring enum has one.

        *enum_of* names the owning enum a candidate selects through, ``None`` for one that is not
        an owning enum's.
        """
        if not isinstance(obj_type, RecordType):
            return candidates
        table = self._env.type_table

        def declaring(candidate: C) -> bool:
            enum_id = enum_of(candidate)
            return enum_id is not None and table.declares_inline_member(enum_id, obj_type.decl_id)

        if not any(declaring(candidate) for candidate in candidates):
            return candidates
        return tuple(
            candidate
            for candidate in candidates
            if enum_of(candidate) is None or declaring(candidate)
        )

    def _own_widening(
        self, obj_type: Type, method: MethodDef
    ) -> tuple[TypeDef, Mapping[str, Type]] | None:
        """Return the owning enum a member receiver widens to when *method* is the enum's own."""
        template = method.signature.params[0]
        if not (isinstance(obj_type, RecordType) and isinstance(template, EnumType)):
            return None
        return next(
            (enum_def, bindings)
            for enum_def, bindings in self._env.type_table.owning_enums_for_selection(obj_type)
            if enum_def.decl_node_id == template.decl_id
        )

    def _widened_method_receiver(
        self, obj_type: Type, selected: _SelectedMethod, span: SourceSpan
    ) -> Type:
        """Widen a member receiver to the enum its *selected* method widens to, if any.

        An identity upcast, not a copy: a captured enum type parameter keeps
        the member's argument, and an uncaptured (phantom) one becomes a fresh
        inference variable this region must resolve. Exception receivers and a
        record's own methods pass through unchanged — exceptions are never
        generic, and an enum-typed receiver already matches its own methods.
        """
        if selected.widening is None:
            return obj_type
        enum_def, bindings = selected.widening
        engine = self._active_inference_engine()
        args = tuple(
            bindings[param]
            if param in bindings
            else self._fresh_widened_receiver_arg(engine, enum_def.name, param, span)
            for param in enum_def.type_params
        )
        return enum_def.enum_handle(args)

    def _fresh_widened_receiver_arg(
        self, engine: InferenceEngine, enum_name: str, param: str, span: SourceSpan
    ) -> InferenceVarType:
        """Allocate a phantom enum type argument that this inference region must resolve."""
        var = engine.fresh()
        engine.require_solved(
            var,
            engine.origin(
                span, role=ConstraintRole.RECEIVER_WIDENING, subject=enum_name, type_param=param
            ),
        )
        return var

    def _check_field_access(
        self,
        node: FieldAccess,
        expected: Type | None = None,
        *,
        type_args: tuple[TypeExpr, ...] | None = None,
    ) -> Type | _SelectedBuiltinMethod:
        return self._when_solved(
            [self._check_expr(node.obj, expected=None)],
            lambda obj_type: self._judge_field_access(node, obj_type, expected, type_args),
            lambda: self._defer_field_access(node),
        )

    def _defer_field_access(self, node: FieldAccess) -> Type:
        """Leave evidence validation to the pass that can select the member."""
        holder = self._explicit_evidence.get(node.node_id)
        if holder is not None:
            holder.handled = True
        return self._fresh_variable()

    def _judge_field_access(
        self,
        node: FieldAccess,
        obj_type: Type,
        expected: Type | None,
        type_args: tuple[TypeExpr, ...] | None,
    ) -> Type | _SelectedBuiltinMethod:
        obj_type = self._settle_defaults_within(obj_type)
        try:
            selected = self._select_member(obj_type, node.field, node.span)
            if not isinstance(selected, _SelectedMethod):
                if type_args is not None:
                    raise _type_argument_count_error(node.field, 0, len(type_args), node.span)
                if isinstance(obj_type, RecordType):
                    self._set_inferred_return_expr_provenance(
                        node.node_id,
                        self._provenance_for_field_result(obj_type, node.field, node.obj),
                    )
                return selected

            method = selected.method
            receiver = self._widened_method_receiver(obj_type, selected, node.span)
            self._record_method_selection(node.node_id, method)
            if method.is_builtin:
                return _SelectedBuiltinMethod(
                    name=method.name, receiver_type=receiver, method=method
                )
            bound = self._bound_method_type(
                method,
                receiver,
                type_args=type_args,
                expected=expected,
                node_id=node.node_id,
                span=node.span,
            )
            return bound
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(exc, exprs=(node.obj,)) from exc

    # --- record update ---

    def _check_record_update(self, node: RecordUpdate, expected: Type | None = None) -> Type:
        """Check ``target with field = value, ...``; the result type is the target's type."""
        target_type = self._check_expr(node.target, expected=expected)
        return self._when_solved(
            [target_type],
            lambda obj_type: self._judge_record_update(node, obj_type),
            lambda: self._defer_record_update(node, target_type),
        )

    def _defer_record_update(self, node: RecordUpdate, target_type: Type) -> Type:
        """The result has the target's type even before it is solved; the field checks wait."""
        for update in node.updates:
            self._check_expr(update.value, expected=None)
        return target_type

    def _judge_record_update(self, node: RecordUpdate, obj_type: Type) -> Type:
        try:
            if isinstance(obj_type, TypeVarType):
                raise _no_type_var_members(obj_type, "fields", node.span)
            if isinstance(obj_type, ExceptionType):
                kind_label = "Exception type"
            elif isinstance(obj_type, RecordType):
                if obj_type.decl_id in self._env.type_table.opaque_declaration_ids():
                    raise AglTypeError(
                        f"'{obj_type!r}' is an opaque record and cannot be updated with 'with'.",
                        span=node.span,
                    )
                kind_label = "Record"
            else:
                raise AglTypeError(
                    f"'with' requires a record or exception value; got '{obj_type!r}'.",
                    span=node.span,
                )
            signature = constructor_signature_of_nominal(self._env, obj_type, ())
            self._record_constructor_signature(node.node_id, signature)
            fields = dict(zip(signature.field_names, signature.field_templates, strict=True))
            seen: set[str] = set()
            for update in node.updates:
                if update.name in seen:
                    raise AglTypeError(
                        f"Duplicate field '{update.name}' in 'with' update.",
                        span=update.span,
                    )
                seen.add(update.name)
                if update.name not in fields:
                    hint = name_hint(update.name, fields, "known fields")
                    raise AglTypeError(
                        f"{kind_label} '{obj_type!r}' has no field '{update.name}'.{hint}",
                        span=update.span,
                    )
                field_type = fields[update.name]
                value_type = self._check_expr(update.value, expected=field_type)
                self._assert_assignable_from(
                    value_type, field_type, update.value.span, update.value
                )
            return obj_type
        except AglTypeError as exc:
            raise self._frame_inferred_return_error(exc, exprs=(node.target,)) from exc

    # --- index access ---

    def _require_constraint(
        self,
        kind: BuiltinTrait,
        typ: Type,
        *,
        node_id: int,
        span: SourceSpan,
        subject: str,
        provenance: frozenset[int] = frozenset(),
    ) -> None:
        """Require *kind* on *typ* at one structural-constraint operation site.

        Shared by dict hashing (indexing, indexed assignment, ``in``) and
        array ``in`` (``Eq``): the goal ``kind[typ]`` is derived for a
        concrete type, and a type-variable type needs a given of the
        enclosing declaration (``Hashable`` supplies ``Eq`` as a supertrait).
        It is registered as any trait goal is (:meth:`_register_trait_goals`).
        """
        self._require_builtin_trait(
            kind, (typ,), node_id=node_id, span=span, subject=subject, provenance=provenance
        )

    def _check_index_access(self, node: _IndexLike) -> Type:
        obj_type = self._settle_defaults_within(self._check_expr(node.obj, expected=None))
        result = self._check_index_operand(
            obj_type, node.index, node_id=node.node_id, span=node.span, obj_expr=node.obj
        )
        self._set_inferred_return_expr_provenance(
            node.node_id, self._provenance_for_container_result(result, node.obj, on="value")
        )
        return result

    def _check_index_operand(
        self,
        obj_type: Type,
        index: Expr,
        *,
        node_id: int,
        span: SourceSpan,
        obj_expr: Expr,
    ) -> Type:
        return self._when_solved(
            [obj_type],
            lambda solved: self._judge_index_operand(
                solved, index, node_id=node_id, span=span, obj_expr=obj_expr
            ),
            lambda: self._defer_index_operand(index),
        )

    def _defer_index_operand(self, index: Expr) -> Type:
        """Check the index alone; the result stays a fresh variable until the object is known."""
        self._check_expr(index, expected=None)
        return self._fresh_variable()

    def _judge_index_operand(
        self,
        obj_type: Type,
        index: Expr,
        *,
        node_id: int,
        span: SourceSpan,
        obj_expr: Expr,
    ) -> Type:
        # reject operations on bare type variables.
        if isinstance(obj_type, TypeVarType):
            error = _not_permitted_on_type_var("Indexing", obj_type, span)
            raise self._frame_inferred_return_error(error, exprs=(obj_expr,)) from error
        if isinstance(obj_type, ArrayType):
            index_type = self._check_expr(index, expected=IntType())
            self._assert_assignable_from(index_type, IntType(), index.span, index)
            return obj_type.elem

        if isinstance(obj_type, TextType):
            index_type = self._check_expr(index, expected=IntType())
            self._assert_assignable_from(index_type, IntType(), index.span, index)
            return TextType()

        if isinstance(obj_type, DictType):
            index_type = self._check_expr(index, expected=obj_type.key)
            self._assert_assignable_from(index_type, obj_type.key, index.span, index)
            self._require_constraint(
                BuiltinTrait.HASHABLE,
                obj_type.key,
                node_id=node_id,
                span=span,
                subject="Dict indexing",
            )
            return obj_type.value

        error = AglTypeError(
            f"Indexing requires an array, dict or text; got '{obj_type!r}'.",
            span=span,
        )
        raise self._frame_inferred_return_error(error, exprs=(obj_expr,)) from error

    # --- array / dict literals ---

    def _expected_elem_type(self, expected: Type | None) -> Type | None:
        if isinstance(expected, ArrayType):
            return expected.elem
        if isinstance(expected, JsonType):
            return JsonType()
        return None

    def _expected_value_type(self, expected: Type | None) -> Type | None:
        if isinstance(expected, DictType):
            return expected.value
        if isinstance(expected, JsonType):
            return JsonType()
        return None

    @staticmethod
    def _literal_result_type(expected: Type | None, container: Type) -> Type:
        """Return a literal's type, preserving direct expected-json construction."""
        return JsonType() if isinstance(expected, JsonType) else container

    def _complete_empty_literal_shape(
        self,
        expected: Type | None,
        *,
        make_type: Callable[[Callable[[], Type]], Type],
        literal_name: str,
        span: SourceSpan,
    ) -> Type:
        """Return an empty literal's provisional container shape.

        An uncontextualized empty literal introduces one fresh inference
        variable per type parameter *make_type* draws from the fresh-variable
        factory it is called with (element; or key and value for a dict) that
        must resolve before the owning expression region closes. When a
        generic call supplies a flexible expected type, the literal also
        gives that type its container shape, leaving its parameters to be
        solved by sibling arguments or the enclosing result context.
        """
        engine = self._active_inference_engine()
        if isinstance(expected, InferenceVarType):
            solution = engine.solution_of(expected)
            if solution is None:
                shape = make_type(engine.fresh)
                engine.unify(
                    expected,
                    shape,
                    engine.origin(span, role=ConstraintRole.LITERAL_ELEMENT, subject=literal_name),
                )
                return engine.zonk(expected)
            expected = engine.zonk(expected) if isinstance(solution, JsonType) else solution
        if expected is not None:
            # Still flexible where the slot is: an empty literal takes no chain from it.
            return expected
        elements: list[InferenceVarType] = []

        def fresh() -> Type:
            element = engine.fresh()
            elements.append(element)
            return element

        shape = make_type(fresh)
        for element in elements:
            engine.require_solved(
                element,
                engine.origin(span, role=ConstraintRole.LITERAL_ELEMENT, subject=literal_name),
            )
        return shape

    def _check_array_lit(self, node: ArrayLit, *, expected: Type | None) -> Type:
        if not node.elements:
            expected = self._complete_empty_literal_shape(
                expected,
                make_type=lambda fresh: ArrayType(fresh()),
                literal_name="empty array literal",
                span=node.span,
            )
        elem_expected = self._expected_elem_type(expected)
        if not node.elements:
            if elem_expected is None:
                raise _empty_literal_mismatch(expected, "array", node.span)
            return self._literal_result_type(expected, ArrayType(elem=elem_expected))
        if elem_expected is not None and not contains_inference_var(elem_expected):
            for elem in node.elements:
                et = self._check_expr(elem, expected=elem_expected)
                self._assert_assignable_from(et, elem_expected, elem.span, elem)
            # Under an expected type of json, elem_expected is json too (see
            # _expected_elem_type), so every element — homogeneous or not —
            # is individually json-shaped. The literal itself is then typed
            # as json directly rather than array[json]: this is a fresh
            # construction, not an existing value being absorbed, so typing
            # it as its own container shape and requiring a further cast
            # would reject exactly the heterogeneous-literal pattern the
            # narrowed json assignability rule is not meant to touch.
            return self._literal_result_type(expected, ArrayType(elem=elem_expected))
        with self._frame_direct_candidate_use(exprs=node.elements):
            unified = self._unify_elements(
                node.elements,
                kind="Array",
                parts="elements",
                span=node.span,
                node_id=node.node_id,
            )
        self._set_inferred_return_expr_provenance(
            node.node_id, self._provenance_for_result(unified, node.elements)
        )
        return ArrayType(elem=unified)

    def _constructor_ref_for_key(self, ref: VarRef) -> Hashable | None:
        """Constructor identity for a bare constructor reference, for ``constant_key``.

        ``None`` when *ref* does not denote a constructor. The identity is the
        normalized ``ConstructorRef`` itself, already canonical across
        occurrences of the same constructor.
        """
        return self._constructor_ref_for(ref.node_id)

    def _resolve_constructor_alias(self, ref: VarRef) -> ConstructorRef | None:
        """Follow *ref* through fixed-binding initializers to a constructor identity.

        Direct when *ref* itself names a constructor; otherwise chases a
        chain of constant ``let`` aliases (``let make = Point``) through the
        same fixed-bindings resolver ``constant_key`` uses elsewhere, so an
        alias to a constructor is itself provably a constructor for static
        duplicate detection.
        """
        ctor = self._constructor_ref_for(ref.node_id)
        if ctor is not None:
            return ctor
        resolved = self._constant_bindings.initializer_for(ref.node_id)
        if resolved is None:
            return None
        target, _annotation = resolved
        return self._resolve_constructor_alias(target) if isinstance(target, VarRef) else None

    def _call_binding_for_key(
        self, call: CompleteCall
    ) -> tuple[Hashable, Mapping[str, Expr]] | None:
        """Identity and field bindings for a constant call, for ``constant_key``.

        A constructor call — direct or through a chain of constant aliases —
        binds with the same ``bind_constructor_args`` the call itself was
        already checked with, so a positional and a named spelling of the
        same arguments bind to the same field names and compare equal. A
        constant builtin call (``resource``, ``resource-dir``) binds by argument
        position — neither admits a named argument (see ``resource_path``). ``None``
        when *call*'s callee denotes neither.
        """
        # ``constant_key`` binds only calls whose callee is a ``VarRef``.
        callee = cast(VarRef, call.callee)
        ctor = self._resolve_constructor_alias(callee)
        if ctor is not None:
            _ctor, signature = constructor_signature_of(
                self._env,
                ctor,
                callee.span,
                spelling=render_qualified_name(callee.qualifier, callee.name),
            )
            owner = signature.result_template
            bound = bind_constructor_args(
                signature.field_kinds,
                call.args,
                call.named_args,
                has_default=signature.field_has_default,
                call_span=call.span,
                context_desc=lambda: f"constructor '{owner!r}'",
            )
            return ctor, bound
        kind = self._resolved.builtin_calls.get(call.node_id)
        if kind is None:
            return None
        return kind, {str(index): arg for index, arg in enumerate(call.args)}

    def _check_dict_literal_duplicate_keys(self, entries: tuple[DictEntry, ...]) -> None:
        """Static error for two dict-literal entries with an equal constant key.

        Only pairs of entries whose keys are constant expressions
        (``self._is_constant_expr``) and whose constant value has a comparable
        canonical key (``constant_key``) are checked here; every other key (a
        ``var``, an ``@param`` binding, an interpolated hole reading something
        uncomparable, ...) may only collide at runtime, where
        ``IrMakeDict``/``IrMakeJsonObject`` raise ``DuplicateKeyError``. The
        caller requires the key type ``Hashable`` first, so a non-hashable
        key (``unit``, a record with a non-hashable field) is reported as
        that, never as a spurious duplicate.

        Keys that reach a hole are compared once the module is checked.
        """
        if not self._holes_known and any(
            self._constant_bindings.reaches_hole(entry.key) for entry in entries
        ):
            self._once_holes_are_known(lambda ctx: ctx._check_dict_literal_duplicate_keys(entries))
            return
        seen: dict[Hashable, SourceSpan] = {}
        for entry in entries:
            if not self._is_constant_expr(entry.key):
                continue
            signature = constant_key(
                entry.key,
                initializer_for=self._constant_bindings.initializer_for,
                constructor_ref_for=self._constructor_ref_for_key,
                call_binding=self._call_binding_for_key,
            )
            if signature is None:
                continue
            if signature in seen:
                raise AglTypeError(
                    f"Duplicate key{_literal_spelling(entry.key)} in dict literal.",
                    span=entry.span,
                    related=(("The key first appears here.", seen[signature]),),
                )
            seen[signature] = entry.span

    def _check_dict_keys_against(self, entries: tuple[DictEntry, ...], key_type: Type) -> None:
        """Check each entry's key against *key_type*.

        Shared by an ordinary dict literal whose key type is already known and
        a ``json``-typed literal, whose keys are always ``text``.
        """
        for entry in entries:
            kt = self._check_expr(entry.key, expected=key_type)
            self._assert_assignable_from(kt, key_type, entry.key.span, entry.key)

    def _expected_key_type(self, expected: Type | None) -> Type | None:
        """Return the key type a dict/json expectation implies, or ``None`` when it implies none."""
        if isinstance(expected, DictType):
            return expected.key
        if isinstance(expected, JsonType):
            return TextType()
        return None

    def _check_dict_lit(self, node: DictLit, *, expected: Type | None) -> Type:
        if not node.entries:
            expected = self._complete_empty_literal_shape(
                expected,
                make_type=lambda fresh: DictType(key=fresh(), value=fresh()),
                literal_name="empty dict literal",
                span=node.span,
            )
        if not node.entries:
            if not isinstance(expected, (DictType, JsonType)):
                raise _empty_literal_mismatch(expected, "dict", node.span)
            return expected
        key_expected = self._expected_key_type(expected)
        if key_expected is not None and not contains_inference_var(key_expected):
            self._check_dict_keys_against(node.entries, key_expected)
            key_type = key_expected
        else:
            keys = tuple(entry.key for entry in node.entries)
            with self._frame_direct_candidate_use(exprs=keys):
                key_type = self._unify_elements(
                    keys, kind="Dict", parts="keys", span=node.span, node_id=node.node_id
                )
        # Hashable is required before a static duplicate is even looked for: a
        # non-hashable key type (unit, a record with a non-hashable field)
        # must report that, not a spurious duplicate. A key type with an
        # inference variable is never known to fail, so it is only queued.
        self._require_constraint(
            BuiltinTrait.HASHABLE,
            key_type,
            node_id=node.node_id,
            span=node.span,
            subject="A dict literal",
        )
        self._check_dict_literal_duplicate_keys(node.entries)
        val_expected = self._expected_value_type(expected)
        if val_expected is not None and not contains_inference_var(val_expected):
            for entry in node.entries:
                et = self._check_expr(entry.value, expected=val_expected)
                self._assert_assignable_from(et, val_expected, entry.span, entry.value)
            return self._literal_result_type(expected, DictType(key=key_type, value=val_expected))
        values = tuple(entry.value for entry in node.entries)
        with self._frame_direct_candidate_use(exprs=values):
            unified = self._unify_elements(
                values, kind="Dict", parts="values", span=node.span, node_id=node.node_id
            )
        self._set_inferred_return_expr_provenance(
            node.node_id, self._provenance_for_result(unified, values)
        )
        return DictType(key=key_type, value=unified)

    def _common_enum(self, types: Sequence[Type]) -> EnumType | None:
        """The enum that sibling member records, or an enum and its members, have in common.

        Without a known enum slot, neither joins the other (no widening while inferring).
        """
        table = self._env.type_table
        records = tuple(typ for typ in types if isinstance(typ, RecordType))
        enums = tuple(typ for typ in types if isinstance(typ, EnumType))
        if not records or len(records) + len(enums) != len(types):
            return None
        if not enums:
            return table.shared_enum(records)
        joined = all(is_assignable_in(table, record, enums[0]) for record in records)
        return enums[0] if joined else None

    def _enum_annotation_hint(self, *types: Type, elements: bool) -> str:
        """Prompt an annotation with the enum the *types* of branches or *elements* share."""
        enum = self._common_enum(types)
        if enum is None:
            return ""
        if elements:
            return f" Annotate the literal so that its elements have the enum type '{enum!r}'."
        return f" Annotate the expression with its enum type '{enum!r}'."

    def _enum_cast_hint(self, *types: Type) -> str:
        """Prompt a cast to the enum the compared *types* share."""
        enum = self._common_enum(types)
        return "" if enum is None else f" Cast one of them to the enum, as in '… as {enum!r}'."

    def _unify_elements(
        self, elements: Sequence[Expr], *, kind: str, parts: str, span: SourceSpan, node_id: int
    ) -> Type:
        """Find the common type of a *kind* literal's *parts* without coercing flexibles."""
        types = [self._check_flowing(e, None) for e in elements]
        engine = self._active_inference_engine()
        if all(isinstance(engine.zonk(typ), BottomType) for typ in types):
            # No element carries a type, so it must be annotated.
            element = engine.fresh()
            engine.require_solved(
                element,
                engine.origin(
                    span,
                    role=ConstraintRole.LITERAL_ELEMENT,
                    subject=f"{kind.lower()} literal with only non-returning {parts}",
                ),
            )
            return element
        return self._common_types(types, span, f"{kind} literal {parts}", node_id=node_id)

    def _widen_pair(self, left: Type, right: Type) -> Type | None:
        """Return the common concrete type of two branch results, when one exists."""
        if left == right:
            return join_aliases(left, right)
        if {type(left), type(right)} == {IntType, DecimalType}:
            return DecimalType()
        return None

    def _common_concrete_types(
        self, types: Sequence[Type], span: SourceSpan, subject: str, *, branches: bool
    ) -> Type:
        """Apply ordinary equality and numeric widening to concrete evidence."""
        result = types[0]
        for typ in types[1:]:
            widened = self._widen_pair(result, typ)
            if widened is None:
                raise self._common_type_error(result, typ, span, subject, branches=branches)
            result = widened
        return result

    def _common_type_error(
        self,
        first: Type,
        second: Type,
        span: SourceSpan,
        subject: str,
        *,
        branches: bool,
        related: Sequence[tuple[str, SourceSpan]] = (),
    ) -> AglTypeError:
        """Return the error for the branches or elements *subject* names lacking a common type."""
        if branches:
            mismatch = "incompatible"
            hint = self._enum_annotation_hint(first, second, elements=False)
        else:
            mismatch = "inconsistent"
            table = self._env.type_table
            hint = json_cast_hint(first, second, table) or json_cast_hint(second, first, table)
            hint += self._enum_annotation_hint(first, second, elements=True)
        return AglTypeError(
            f"{subject} have {mismatch} types: '{first!r}' and '{second!r}'.{hint}",
            span=span,
            related=related,
        )

    def _common_types(
        self,
        types: Sequence[Type],
        span: SourceSpan,
        subject: str,
        *,
        engine: InferenceEngine | None = None,
        node_id: int | None = None,
        branches: bool = False,
    ) -> Type:
        """Join concrete evidence before binding unresolved types.

        *node_id* names the expression whose values are combined (see
        :class:`_CandidateEvidenceError`).
        """
        if engine is None:
            engine = self._active_inference_engine()
        try:
            resolved = [engine.zonk(typ) for typ in types]
            evidence = [typ for typ in resolved if not isinstance(typ, BottomType)]
            if not evidence:
                return BottomType()
            concrete = [typ for typ in evidence if not contains_inference_var(typ)]
            # As they flow, not as read: a representative stands for other positions.
            flowing = [
                typ for typ, known in zip(types, resolved) if not isinstance(known, BottomType)
            ]
            if any(map(contains_inference_var, flowing)) and _same_shape(
                [engine.structure(typ) for typ in flowing]
            ):
                # Values of one shape all flow into one variable, whichever comes first: the
                # aliases the solver still decides are joined there.
                return self._join_flows(flowing, span, subject, engine=engine, branches=branches)
            pending: Sequence[Type] = [typ for typ in evidence if contains_inference_var(typ)]
            if concrete:
                result = self._common_concrete_types(concrete, span, subject, branches=branches)
            else:
                result, pending = pending[0], pending[1:]
            for typ in pending:
                self._unify_provisional_common_types(
                    result, typ, span=span, subject=subject, engine=engine, branches=branches
                )
                # Earlier unifications can leave both candidates concrete.
                result = self._common_concrete_types(
                    (engine.zonk(result), engine.zonk(typ)), span, subject, branches=branches
                )
            return result
        except AglTypeError as exc:
            if self._candidate is None:
                raise
            raise _CandidateEvidenceError(
                str(exc), span=exc.span, related=exc.related, node_id=node_id
            ) from exc

    def _join_flows(
        self,
        types: Sequence[Type],
        span: SourceSpan,
        subject: str,
        *,
        engine: InferenceEngine,
        branches: bool,
    ) -> Type:
        """The variable every one of *types*, of one structure, flows into."""
        joined = engine.fresh()
        origin = engine.origin(span, role=ConstraintRole.LITERAL_ELEMENT, subject=subject)
        for typ in types:
            try:
                engine.unify(typ, joined, origin, allow_widening=False)
            except InferenceError as exc:
                raise self._common_type_error(
                    engine.zonk(joined),
                    engine.zonk(typ),
                    span,
                    subject,
                    branches=branches,
                    related=exc.related,
                ) from exc
        return joined

    def _unify_provisional_common_types(
        self,
        left: Type,
        right: Type,
        *,
        span: SourceSpan,
        subject: str,
        engine: InferenceEngine,
        branches: bool,
    ) -> None:
        """Unify common-type candidates, if either has flexibles."""
        wanted, got = engine.zonk(left), engine.zonk(right)
        if not (contains_inference_var(wanted) or contains_inference_var(got)):
            return
        try:
            engine.unify(
                left,
                right,
                engine.origin(span, role=ConstraintRole.LITERAL_ELEMENT, subject=subject),
                allow_widening=False,
            )
        except InferenceError as exc:
            raise self._common_type_error(
                wanted, got, span, subject, branches=branches, related=exc.related
            ) from exc

    # ------------------------------------------------------------------
    # Pattern binding helpers
    # ------------------------------------------------------------------

    def _bind_pattern_types(
        self,
        pattern: Pattern,
        subj_type: Type,
        owner: object,
        *,
        field_name: str | None = None,
        field_names: frozenset[str] = frozenset(),
        candidate_provenance: set[int] | None = None,
    ) -> None:
        """Type and finally classify one pattern at its matched occurrence.

        A binder or wildcard binds whatever type it meets, solved or not. A literal or
        constructor pattern needs the shape: at a bare unresolved variable it takes the
        builtin default or reports the pending requirement
        (``_known_operand_type``).

        In a candidate pass, a node whose *subj_type* is still a bare unresolved
        variable cannot be judged: its literal is only checked, its constructor
        pattern binds every subpattern at a fresh unknown type, and a bare name
        is read by ``_check_field_bare_pattern`` without its field's type. A
        top-level bare name goes through ``_check_top_level_bare_constructor``.
        The authoritative recheck judges every pattern against the inferred
        signature.
        """
        if isinstance(pattern, WildcardPattern):
            return
        # An earlier branch body may have solved the scrutinee variable.
        subj_type = self._active_inference_engine().zonk(subj_type)
        if isinstance(pattern, LiteralPattern):
            lit_type = self._check_expr(pattern.literal, expected=None)
            self._when_operands_solved(
                (subj_type,),
                _bare_head,
                lambda: self._judge_literal_pattern(
                    pattern, lit_type, subj_type, candidate_provenance
                ),
                lambda _: None,
            )
            return
        if isinstance(pattern, AsPattern):
            self._bind_pattern_types(
                pattern.pattern,
                subj_type,
                owner,
                field_name=field_name,
                field_names=field_names,
                candidate_provenance=candidate_provenance,
            )
            self._bind_pattern_name(pattern.node_id, subj_type, candidate_provenance)
            return
        if isinstance(pattern, VarPattern):
            if field_name is None:
                self._check_top_level_bare_constructor(pattern, subj_type)
            else:
                self._check_field_bare_pattern(
                    pattern, subj_type, field_name, field_names, candidate_provenance
                )
            return
        self._when_operands_solved(
            (subj_type,),
            _bare_head,
            lambda: self._bind_known_constructor_pattern(pattern, subj_type, candidate_provenance),
            lambda _: self._bind_unknown_constructor_pattern(pattern, candidate_provenance),
        )

    def _judge_literal_pattern(
        self,
        pattern: LiteralPattern,
        lit_type: Type,
        subj_type: Type,
        candidate_provenance: set[int] | None,
    ) -> None:
        """Require a literal pattern's type to be comparable with its scrutinee."""
        subj_type = self._known_operand_type(subj_type)
        if not comparable_shape(lit_type, subj_type, self._env.type_table):
            raise AglTypeError(
                f"Literal pattern of type '{lit_type!r}' is incompatible with "
                f"scrutinee of type '{subj_type!r}'.",
                span=pattern.span,
            )
        self._require_builtin_trait(
            BuiltinTrait.EQ,
            (lit_type, subj_type),
            node_id=pattern.node_id,
            span=pattern.span,
            subject="A literal pattern",
            provenance=frozenset(candidate_provenance or ()),
        )

    def _bind_known_constructor_pattern(
        self,
        pattern: ConstructorPattern,
        subj_type: Type,
        candidate_provenance: set[int] | None,
    ) -> None:
        """Resolve a constructor pattern against its scrutinee's owner type and bind its fields."""
        subj_type = self._known_operand_type(subj_type)

        owner_type, fields, noun, constructor_ref = self._resolve_nominal_pattern_constructor(
            pattern, subj_type
        )
        self._record_pattern_constructor_ref(pattern.node_id, constructor_ref, owner_type)
        field_kinds = self._env.type_table.field_kinds(owner_type)
        binding = bind_pattern_args(
            field_kinds,
            pattern.positional,
            pattern.named,
            call_span=pattern.span,
            context_desc=lambda: f"pattern for {noun} '{owner_type!r}'",
        )
        bound_pairs: list[tuple[str, Pattern]] = []
        constructor_field_names = frozenset(fields)
        for (name, _), bound_pattern in zip(field_kinds, binding):
            if bound_pattern is not None:
                bound_pairs.append((name, bound_pattern))
                self._bind_pattern_types(
                    bound_pattern,
                    fields[name],
                    pattern,
                    field_name=name,
                    field_names=constructor_field_names,
                    candidate_provenance=(
                        candidate_provenance
                        if self._constructor_field_depends_on_owner_type(owner_type, name)
                        else set()
                    ),
                )
        self._record_constructor_pattern_binding(pattern.node_id, tuple(bound_pairs))

    def _bind_pattern_name(
        self, node_id: int, typ: Type, candidate_provenance: set[int] | None
    ) -> None:
        """Bind a pattern binder at *node_id* to *typ* and classify it as a binder."""
        self._env.set_binding_type(node_id, typ)
        if self._candidate is None and contains_inference_var(typ):
            self._active_region().binding_types[node_id] = typ
        self._set_inferred_return_binding_provenance(node_id, candidate_provenance or set())
        self._record_pattern_classification(node_id, None)

    def _bind_unknown_constructor_pattern(
        self, pattern: ConstructorPattern, candidate_provenance: set[int] | None
    ) -> None:
        """Bind the subpatterns of a constructor pattern whose owner type is unknown.

        Each subpattern matches a fresh unknown field type. A positional bare
        name that names a field of any record candidate is that field's binder;
        its slot is otherwise unknown (``""``), so the name is a visible nullary
        constructor if there is one, else a binder.
        """
        engine = self._active_inference_engine()
        candidate_fields = {
            field
            for candidate in self._pattern_constructor_candidates(pattern)
            if isinstance(
                owner_type := constructed_template(self._env, candidate).template, RecordType
            )
            for field in self._env.type_table.record_fields(owner_type)
        }
        subpatterns = [
            (sub.name if isinstance(sub, VarPattern) and sub.name in candidate_fields else "", sub)
            for sub in pattern.positional
        ]
        subpatterns += [(named.name, named.pattern) for named in pattern.named]
        for name, sub in subpatterns:
            self._bind_pattern_types(
                sub,
                engine.fresh(),
                pattern,
                field_name=name,
                candidate_provenance=candidate_provenance,
            )

    def _resolve_nominal_pattern_constructor(
        self, pattern: ConstructorPattern, subj_type: Type
    ) -> tuple[RecordType, Mapping[str, Type], str, ConstructorRef]:
        """Resolve one applied pattern to its exact record or enum constructor shape.

        The string says what the pattern names: a ``member`` or a ``constructor``.

        Scope supplies the source-spelling candidates. Their source type templates
        are matched against the concrete scrutinee, so aliases still
        select the underlying nominal handle while module, name, and instantiated
        arguments retain exact identity.
        """
        owner_type: RecordType
        fields: Mapping[str, Type]
        noun: str
        constructor_ref: ConstructorRef | None
        if isinstance(subj_type, EnumType):
            constructor_ref, owner_type = self._select_enum_member(
                pattern.node_id,
                pattern.qualifier,
                pattern.name,
                subj_type,
                self._pattern_constructor_candidates(pattern),
                pattern.span,
                subject="Constructor pattern",
            )
            fields = self._env.type_table.record_fields(owner_type)
            noun = "member"
        elif isinstance(subj_type, RecordType):
            constructor_ref = self._record_constructor_pattern_ref(pattern, subj_type)
            if pattern.qualifier is not None:
                local_owner, type_params = self._local_qualified_owner(
                    pattern.qualifier, pattern.span
                )
                # A record merely nested beneath a type's path is no member:
                # its own constructor, below, decides it.
                if isinstance(local_owner, EnumType):
                    if not self._env.type_table.record_matches_enum_member(
                        local_owner, type_params, pattern.name, subj_type
                    ):
                        named = self._env.owner_inline_member(local_owner, pattern.name)
                        self._require_selected_member(pattern.name, named, subj_type, pattern.span)
                # A constructor scope resolved for this record already names it,
                # at the type arguments a record's own spelling fixes.
                elif constructor_ref is None or (
                    local_owner is not None
                    and not type_params
                    and not convertible(with_aliases(local_owner, ()), with_aliases(subj_type, ()))
                ):
                    raise _pattern_outside_owner(
                        pattern.name, subj_type, pattern.span, reader=self._reader()
                    )
            owner_type = subj_type
            fields = self._env.type_table.record_fields(owner_type)
            noun = "constructor"
        else:
            raise _unmatchable_scrutinee(pattern.name, subj_type, pattern.span)
        if constructor_ref is None:
            raise _pattern_outside_owner(
                pattern.name, owner_type, pattern.span, reader=self._reader()
            )
        return owner_type, fields, noun, constructor_ref

    def _pattern_constructor_candidates(
        self, pattern: ConstructorPattern | VarPattern
    ) -> tuple[ConstructorRef, ...]:
        """Return the scope-published constructor candidates of this pattern's spelling."""
        return self._resolved.pattern_constructor_candidates.get(pattern.node_id, ())

    def _enum_member_candidate(
        self,
        variant: str,
        span: SourceSpan,
        enum_type: EnumType,
        candidates: tuple[ConstructorRef, ...],
        *,
        subject: str,
    ) -> tuple[ConstructorRef, RecordType] | None:
        """Select the unique member of *enum_type* that *candidates* construct.

        Candidates match any member-record declaration of the concrete enum,
        so distinct members of one enum remain ambiguous when they share a
        spelling. The selected member accompanies the candidate.
        """
        members = {
            candidate: member
            for candidate in candidates
            if (member := self._enum_member_for_constructor_candidate(enum_type, candidate))
            is not None
        }
        selected = self._unique_constructor_candidate(
            variant,
            span,
            enum_type,
            {candidate: member.decl_id for candidate, member in members.items()},
            subject=subject,
        )
        return None if selected is None else (selected, members[selected])

    def _select_enum_member(
        self,
        node_id: int,
        qualifier: QualifierChain | None,
        variant: str,
        enum_type: EnumType,
        candidates: tuple[ConstructorRef, ...],
        span: SourceSpan,
        *,
        subject: str,
    ) -> tuple[ConstructorRef, RecordType]:
        """Select the member of *enum_type* a pattern or ``is`` spelling names.

        The enum directs selection only among the scope-published *candidates*
        visible where *variant* is written; a spelling none of them fits names
        no member, even one of that terminal name.
        """
        selected = self._enum_member_candidate(
            variant, span, enum_type, candidates, subject=subject
        )
        if selected is None:
            raise self._unselected_member_error(qualifier, variant, enum_type, candidates, span)
        constructor, member = selected
        self._validate_enum_constructor_qualification(
            qualifier=qualifier,
            variant=variant,
            constructor=constructor,
            member=member,
            span=span,
        )
        return selected

    def _record_constructor_pattern_ref(
        self, pattern: ConstructorPattern | VarPattern, record_type: RecordType
    ) -> ConstructorRef | None:
        """Select the unique scope-published constructor for this exact record.

        A candidate matches when the record it constructs, through any alias,
        matches *record_type*.
        """
        matching = {
            candidate: record_type.decl_id
            for candidate in self._pattern_constructor_candidates(pattern)
            if self._template_constructs_record(
                constructed_template(self._env, candidate), record_type
            )
        }
        return self._unique_constructor_candidate(
            pattern.name,
            pattern.span,
            record_type,
            matching,
            subject="Constructor pattern",
        )

    def _template_constructs_record(self, template: TypeTemplate, record_type: RecordType) -> bool:
        """Whether *template* constructs *record_type*'s declaration at arguments it converts to."""
        if not (
            isinstance(template.template, RecordType)
            and template.template.decl_id == record_type.decl_id
        ):
            return False
        owner = with_aliases(template.template, ())
        target = with_aliases(record_type, ())
        match = match_nominal_owner_template(replace(template, template=owner), target)
        return match is not None and convertible(substitute(owner, dict(match.bindings)), target)

    def _enum_member_for_constructor_candidate(
        self, enum_type: EnumType, candidate: ConstructorRef
    ) -> RecordType | None:
        """Return the member of *enum_type* that *candidate* constructs, through any alias."""
        template = constructed_template(self._env, candidate)
        constructed = template.template
        if not isinstance(constructed, RecordType):
            return None
        member = self._env.type_table.enum_member_by_decl(enum_type, constructed.decl_id)
        return (
            member
            if member is not None and self._template_constructs_record(template, member)
            else None
        )

    def _validate_enum_constructor_qualification(
        self,
        *,
        qualifier: QualifierChain | None,
        variant: str,
        constructor: ConstructorRef,
        member: RecordType,
        span: SourceSpan,
    ) -> None:
        """Validate an explicit enum owner and its applied member spelling."""
        selected = self._applied_member(
            qualifier, constructor.member or constructor.owner_name, span
        )
        if selected is not None:
            self._require_selected_member(variant, selected, member, span)

    def _applied_member(
        self, qualifier: QualifierChain | None, name: str, span: SourceSpan
    ) -> RecordType | None:
        """Return the member *name* that *qualifier*'s applied owner selects, if it applies one."""
        selected = applied_owner_member(
            self._env, qualifier, name, type_vars=self._current_type_vars, span=span
        )
        return selected if isinstance(selected, RecordType) else None

    def _require_selected_member(
        self, variant: str, selected: RecordType, member: RecordType, span: SourceSpan
    ) -> None:
        """Require the applied owner's *selected* member to be the matched *member*, its type
        arguments convertible."""
        if convertible(selected, member):
            return
        if selected.decl_id == member.decl_id:
            raise _type_argument_mismatch(variant, selected, member, span)
        raise _pattern_outside_owner(variant, member, span, reader=self._reader())

    def _constructor_outside_enum(
        self,
        variant: str,
        enum_type: EnumType,
        constructors: tuple[ConstructorRef, ...],
        span: SourceSpan,
    ) -> AglTypeError:
        """Return why visible *constructors* spelled *variant* construct no *enum_type* member.

        A constructor of one of its members at other type arguments is a type
        argument mismatch; anything else does not belong to the enum.
        """
        for constructor in constructors:
            constructed = constructed_template(self._env, constructor).template
            if isinstance(constructed, RecordType):
                member = self._env.type_table.enum_member_by_decl(enum_type, constructed.decl_id)
                if member is not None:
                    return _type_argument_mismatch(variant, constructed, member, span)
        reader = self._reader()
        members = [
            _spell_declared(member, reader)
            for member in self._env.type_table.enum_members(enum_type)
        ]
        return AglTypeError(
            f"Constructor '{variant}' is not a member of enum "
            f"'{_spell_declared(enum_type, reader)}'."
            f"{name_hint(variant, members, 'known members')}",
            span=span,
        )

    def _unselected_member_error(
        self,
        qualifier: QualifierChain | None,
        variant: str,
        enum_type: EnumType,
        candidates: tuple[ConstructorRef, ...],
        span: SourceSpan,
    ) -> AglTypeError:
        """Return why no published *candidates* spelled *variant* select a member of *enum_type*.

        Scope selects every member a qualified spelling can name, so one none
        of *candidates* fits names no member: a bare spelling's and a scope's
        or module's candidates are all it can select, and an owner's failure is
        reported against it. Scope rejects a bare spelling with no candidate and
        a scope spelling naming no member of the scope.
        """
        if qualifier is not None:
            owner, _type_params = self._local_qualified_owner(qualifier, span)
            if isinstance(owner, EnumType):
                return _enum_owner_mismatch(
                    render_qualifier_path(qualifier),
                    owner,
                    enum_type,
                    span,
                    reader=self._reader(),
                )
        return self._constructor_outside_enum(variant, enum_type, candidates, span)

    @staticmethod
    def _unique_constructor_candidate(
        name: str,
        span: SourceSpan,
        owner_type: RecordType | EnumType | ExceptionType,
        candidates: Mapping[ConstructorRef, int],
        *,
        subject: str,
    ) -> ConstructorRef | None:
        """Return the first owner-matched candidate unless they construct distinct declarations.

        *candidates* map to the declaration each constructs: those constructing
        one, at arguments *owner_type* fixes, are one.
        """
        if len(set(candidates.values())) > 1:
            raise AglTypeError(
                f"{subject} '{name}' is ambiguous for '{owner_type!r}'.",
                span=span,
            )
        return next(iter(candidates), None)

    def _candidate_for_field_type(
        self, pattern: VarPattern, field_type: Type
    ) -> tuple[ConstructorRef, RecordType] | None:
        """Return the unique candidate spelling that constructs this field's type, with its record.

        An enum field selects among its members; a record field has its own constructor only.
        """
        if isinstance(field_type, EnumType):
            return self._enum_member_candidate(
                pattern.name,
                pattern.span,
                field_type,
                self._pattern_constructor_candidates(pattern),
                subject="Constructor pattern",
            )
        if isinstance(field_type, RecordType):
            candidate = self._record_constructor_pattern_ref(pattern, field_type)
            return None if candidate is None else (candidate, field_type)
        return None

    def _check_top_level_bare_constructor(self, pattern: VarPattern, subj_type: Type) -> None:
        """Finalize a top-level bare pattern as a nullary constructor.

        A candidate pass leaves a scrutinee of unknown type to the visible nullary constructor.
        """
        self._when_operands_solved(
            (subj_type,),
            _bare_head,
            lambda: self._judge_top_level_bare_constructor(pattern, subj_type),
            lambda _: self._classify_unknown_bare_constructor(pattern),
        )

    def _classify_unknown_bare_constructor(self, pattern: VarPattern) -> bool:
        """Classify a bare pattern as a visible nullary constructor if it spells one."""
        selected = self._visible_nullary_constructor(pattern)
        if selected is None:
            return False
        self._record_pattern_classification(pattern.node_id, selected)
        return True

    def _judge_top_level_bare_constructor(self, pattern: VarPattern, subj_type: Type) -> None:
        """Finalize a top-level bare pattern against its scrutinee type."""
        subj_type = self._known_operand_type(subj_type)
        if isinstance(subj_type, RecordType):
            candidate = self._record_constructor_pattern_ref(pattern, subj_type)
            if candidate is None:
                raise _pattern_outside_owner(
                    pattern.name, subj_type, pattern.span, reader=self._reader()
                )
            self._require_nullary_bare_constructor(pattern, subj_type)
            self._record_pattern_classification(pattern.node_id, (candidate, subj_type))
            return
        if not isinstance(subj_type, EnumType):
            raise _unmatchable_scrutinee(pattern.name, subj_type, pattern.span)
        candidate, member = self._select_enum_member(
            pattern.node_id,
            None,
            pattern.name,
            subj_type,
            self._pattern_constructor_candidates(pattern),
            pattern.span,
            subject="Constructor pattern",
        )
        self._require_nullary_bare_constructor(pattern, member)
        self._record_pattern_classification(pattern.node_id, (candidate, member))

    def _visible_nullary_constructor(
        self, pattern: VarPattern
    ) -> tuple[ConstructorRef, RecordType] | None:
        """The first visible nullary constructor *pattern*'s spelling names, with its record."""
        nullary = next(
            (c for c in self._pattern_constructor_candidates(pattern) if c.can_match_bare_pattern),
            None,
        )
        if nullary is None:
            return None
        return nullary, cast(RecordType, constructed_template(self._env, nullary).template)

    def _check_field_bare_pattern(
        self,
        pattern: VarPattern,
        field_type: Type,
        field_name: str,
        field_names: frozenset[str],
        candidate_provenance: set[int] | None,
    ) -> None:
        """Check a bare subpattern, deferring constructor ownership in a candidate pass."""

        def judge() -> None:
            self._judge_field_bare_pattern(
                pattern, field_type, field_name, field_names, candidate_provenance
            )

        def defer(_: tuple[Type, ...]) -> None:
            if pattern.name != field_name:
                if self._classify_unknown_bare_constructor(pattern):
                    return
                if not field_name or self._pattern_constructor_candidates(pattern):
                    # Recheck an unknown slot or a possible fieldful constructor once inferred.
                    self._bind_pattern_name(pattern.node_id, field_type, candidate_provenance)
                    return
            judge()

        self._when_operands_solved((field_type,), _bare_head, judge, defer)

    def _judge_field_bare_pattern(
        self,
        pattern: VarPattern,
        field_type: Type,
        field_name: str,
        field_names: frozenset[str],
        candidate_provenance: set[int] | None,
    ) -> None:
        """Finalize a bare subpattern against its field's type."""
        if (
            isinstance(field_type, InferenceVarType)
            and pattern.name != field_name
            and self._pattern_constructor_candidates(pattern)
        ):
            field_type = self._known_operand_type(field_type)
        if pattern.name == field_name:
            # A record has one constructor, so both readings match the same values: it binds.
            # An enum member of that name leaves the reading open even when it has fields,
            # where the bare spelling could be a constructor pattern short of its parentheses.
            if (
                isinstance(field_type, EnumType)
                and self._candidate_for_field_type(pattern, field_type) is not None
            ):
                raise AglTypeError(
                    f"'{pattern.name}' is both field '{field_name}' and a constructor of its type. "
                    f"Write '{pattern.name}()' for the constructor or '_ as {pattern.name}' "
                    "for the field binder.",
                    span=pattern.span,
                )
            self._bind_pattern_name(pattern.node_id, field_type, candidate_provenance)
            return
        selected = self._candidate_for_field_type(pattern, field_type)
        if selected is not None:
            candidate, member = selected
            self._require_nullary_bare_constructor(pattern, member)
            self._record_pattern_classification(pattern.node_id, (candidate, member))
            return
        if pattern.name in field_names:
            raise AglTypeError(
                f"'{pattern.name}' names a different field, not matched field '{field_name}'. "
                f"Write '_ as {pattern.name}' to bind '{field_name}' under that name.",
                span=pattern.span,
            )
        raise AglTypeError(
            f"'{pattern.name}' is neither field '{field_name}' nor a constructor of its type. "
            f"Write '_ as {pattern.name}' to bind '{field_name}' under that name.",
            span=pattern.span,
        )

    def _require_nullary_bare_constructor(self, pattern: VarPattern, member: RecordType) -> None:
        """Require a bare constructor spelling to match a fieldless record or enum member."""
        if self._env.type_table.record_fields(member):
            raise AglTypeError(
                f"'{pattern.name}' has fields; write '{pattern.name}(...)' to match it.",
                span=pattern.span,
            )

    def _select_match_site_pattern_slots(self, match_site: CaseBranch) -> None:
        """Publish slots owned by a classified case branch.

        Scope publishes slots outer-to-inner, which lets a nested slot use an
        enclosing slot's already-selected fallback.
        """
        for slot_id in self._resolved.match_site_pattern_slots.get(match_site.node_id, ()):
            self._select_pattern_slot(self._resolved.pattern_slots[slot_id], match_site)

    def _select_pattern_slot(self, slot: PatternSlot, match_site: CaseBranch) -> None:
        """Select and publish one slot's fully dereferenced final meaning."""
        binders = [
            candidate
            for candidate in slot.candidates
            if self._pattern_classifications[candidate.pattern_node_id] is None
        ]
        if len(binders) > 1:
            raise AglTypeError(duplicate_binder_message(slot.name), span=binders[1].span)
        if binders:
            binding = BindingRef(
                name=slot.name,
                mutable=False,
                decl_span=binders[0].span,
                decl_node_id=binders[0].pattern_node_id,
                kind=BinderKind.pattern_binding,
                module_id=self._module_id,
            )
            constructor = None
            self._record_pattern_binding_ref(binders[0].pattern_node_id, binding)
        else:
            binding, constructor = self._select_pattern_slot_fallback(slot)
            ambiguity = self._slot_ambiguity(slot)
            if ambiguity is not None and self._slot_has_references(slot):
                raise ambiguity.error(
                    slot.name,
                    self._slot_reference_span(match_site, slot),
                    reader=self._reader(),
                )
        self._record_side_table_addition("slot_resolution", self._slot_resolution, slot.slot_id)
        self._slot_resolution[slot.slot_id] = binding
        if constructor is not None:
            self._record_side_table_addition(
                "slot_constructor_refs", self._slot_constructor_refs, slot.slot_id
            )
            self._slot_constructor_refs[slot.slot_id] = constructor

    def _select_pattern_slot_fallback(
        self, slot: PatternSlot
    ) -> tuple[BindingRef, ConstructorRef | None]:
        """Select a checked constructor or what *slot*'s name reads outside its pattern.

        Scope decided the reading outside; with none, the pattern's own
        constructors are read. A ``constructor_binding`` paired with ``None``
        means they disagree, the outside reading then being ambiguous
        (:meth:`_slot_ambiguity`).
        """
        alternative = slot.alternative
        if alternative is None:
            constructors = tuple(
                constructor
                for candidate in slot.candidates
                if (constructor := self._pattern_classifications[candidate.pattern_node_id])
                is not None
            )
            constructor = constructors[0]
            binding = BindingRef(
                name=slot.name,
                mutable=False,
                decl_span=slot.candidates[0].span,
                decl_node_id=constructor.owner_decl_node_id,
                kind=BinderKind.constructor_binding,
                module_id=constructor.owner_module_id,
            )
            return binding, constructor if all(
                item == constructor for item in constructors
            ) else None
        if alternative.kind is BinderKind.pattern_slot:
            # A pattern-slot binding always carries its slot id.
            slot_id = cast(int, alternative.slot_id)
            return (
                self._slot_resolution[slot_id],
                self._slot_constructor_refs.get(slot_id),
            )
        return alternative, slot.alternative_constructor

    def _slot_ambiguity(self, slot: PatternSlot) -> Ambiguity | None:
        """The ambiguous reading a reference to unbound *slot* reports, if any.

        Its own name's outside it, or, where that is an enclosing slot no
        pattern binds either, that slot's.
        """
        alternative = slot.alternative
        if alternative is None or alternative.kind is not BinderKind.pattern_slot:
            return slot.outside_ambiguity
        # A pattern-slot binding always carries its slot id.
        enclosing = cast(int, alternative.slot_id)
        if self._slot_resolution[enclosing].kind is not BinderKind.constructor_binding:
            return None
        return self._slot_ambiguity(self._resolved.pattern_slots[enclosing])

    def _slot_has_references(self, slot: PatternSlot) -> bool:
        """Whether a branch-body reference directly resolves to *slot*."""
        return slot.slot_id in self._referenced_slot_ids

    def _slot_reference_span(self, match_site: CaseBranch, slot: PatternSlot) -> SourceSpan:
        """Span of the first branch-body reference that resolves to *slot*.

        The pattern occurrence is unambiguous where it stands, so an ambiguity
        diagnostic belongs at the reference the user has to qualify.
        """
        spans: list[SourceSpan] = []

        def collect(node: object) -> None:
            if spans:
                return
            if isinstance(node, VarRef):
                span = node.span
            elif isinstance(node, AssignStmt):
                span = node.target.span
            else:
                return
            ref = self._resolved.resolution.get(node.node_id)
            if ref is not None and ref.slot_id == slot.slot_id:
                spans.append(span)

        walk(match_site.body, collect)
        return spans[0] if spans else slot.candidates[0].span

    # ------------------------------------------------------------------
    # Branch unification
    # ------------------------------------------------------------------

    def _branch_result(self, actual: Type, expected: Type | None, body: Expr) -> Type:
        """Fold one branch's checked type into the unification input.

        Branches join before constraining an unresolved slot, except when a known
        enum target lets them widen and constrain its type arguments directly.
        """
        if expected is None:
            return actual
        engine = self._active_inference_engine()
        solved = engine.zonk(expected)
        if contains_inference_var(solved):
            if not isinstance(solved, EnumType):
                return actual
            # Solve the enum's arguments without pinning a provisional candidate result.
            with self._frame_direct_candidate_use(exprs=(body,)):
                engine.when_solved(
                    (actual,),
                    lambda value: self._unify_flexible_boundary(value, expected, body.span),
                    lambda: None,
                )
            return solved
        # Where the slot is flexible and the structure agrees, the branch keeps its own type,
        # whatever the slot has collected.
        if contains_inference_var(expected) and expand_aliases(actual) == expand_aliases(solved):
            return actual
        self._assert_assignable_from(actual, solved, body.span, body)
        return solved

    def _branch_evidence(self, actual: Type, expected: Type | None, body: Expr) -> Type:
        """:meth:`_branch_result`, as it flows into the branches' common type."""
        result = self._branch_result(actual, expected, body)
        return self._flowing(body, result) if result is actual else result

    def _flowing(self, expr: Expr, typ: Type) -> Type:
        """The type *expr* flows as: still linked to the variables its own types came from."""
        region = self._inference_region
        raw = typ if region is None else region.node_types.get(expr.node_id, typ)
        # A value widened into its context no longer has the type its own parts give.
        return raw if self._active_inference_engine().positions(raw) == typ else typ

    def _unify_branch_types(
        self,
        branch_types: list[Type],
        span: SourceSpan,
        subject: str,
        *,
        engine: InferenceEngine | None = None,
        node_id: int | None = None,
    ) -> Type:
        """Find the common type of the branches or return values *subject* names.

        *node_id* is absent for a function's own returns.
        """
        return self._common_types(
            branch_types,
            span,
            subject,
            engine=engine,
            node_id=node_id,
            branches=True,
        )

    # ------------------------------------------------------------------
    # Bool condition helper
    # ------------------------------------------------------------------

    def _require_bool_condition(self, cond_type: Type, span: SourceSpan, kw: str) -> None:
        self._when_operands_solved(
            (cond_type,),
            _BOOL_OPERANDS,
            lambda: self._judge_bool_condition(cond_type, span, kw),
            lambda _: None,
        )

    def _judge_bool_condition(self, cond_type: Type, span: SourceSpan, kw: str) -> None:
        known = self._known_operand_type(cond_type)
        if not self._is_type_or_bottom(known, BoolType):
            got = self._describe_failed_operand(known)
            raise AglTypeError(
                f"'{kw}' condition must be bool; got '{got}'.",
                span=span,
            )

    # ------------------------------------------------------------------
    # Assignability helpers
    # ------------------------------------------------------------------

    def _assert_assignable(
        self, value_type: Type, target_type: Type, span: SourceSpan, expr: Expr | None = None
    ) -> None:
        """Reject a value, of *expr* if given, whose type does not fit *target_type*."""
        # Candidate return inference is definition-local: a use-site assignability
        # check (an annotation or a callee's parameter slot) must not pin a
        # still-flexible provisional result. Exact unification would drop a widening
        # such as ``int`` into ``decimal`` and make later evidence conflict, so the
        # authoritative pass validates once the result is concrete.
        self._when_solved(
            [value_type, target_type],
            lambda value, target: self._judge_assignable(value, target, span, expr),
            lambda: None,
        )

    def _judge_assignable(
        self, value_type: Type, target_type: Type, span: SourceSpan, expr: Expr | None
    ) -> None:
        if self._inference_region is not None and (
            contains_inference_var(value_type) or contains_inference_var(target_type)
        ):
            self._unify_flexible_boundary(value_type, target_type, span)
            return
        if is_assignable_in(self._env.type_table, value_type, target_type):
            return
        raise self._type_mismatch(value_type, target_type, span, expr)

    def _type_mismatch(
        self, value_type: Type, target_type: Type, span: SourceSpan, expr: Expr | None = None
    ) -> AglTypeError:
        return AglTypeError(
            f"Type mismatch: expected '{target_type!r}', got '{value_type!r}'."
            f"{self._mismatch_hint(value_type, target_type, expr)}",
            span=span,
        )

    def _mismatch_hint(self, value_type: Type, target_type: Type, expr: Expr | None) -> str:
        """Say how to turn a value, of *expr* if known, into one of *target_type*.

        Empty unless a change certain to give that type is known.
        """
        table = self._env.type_table
        if hint := json_cast_hint(value_type, target_type, table):
            return hint
        if isinstance(target_type, UnitType):
            return " To discard the value, write '… |> ignore'."
        if isinstance(value_type, UnitType):
            return (
                " The value of a block is its last item; end it with the wanted value."
                if isinstance(expr, Block)
                else ""
            )
        if is_standard_option_enum(target_type):
            if is_assignable_in(table, value_type, target_type.type_args[0]):
                some = table.enum_member_names(target_type)["Some"]
                return f" Wrap the value: '{_spell_declared(some, self._reader())}(…)'."
        elif is_standard_option_enum(value_type) and is_assignable_in(
            table, value_type.type_args[0], target_type
        ):
            return " Take the value out of the option with 'case', or 'unwrap-or' and a default."
        if isinstance(value_type, FunctionType) and is_assignable_in(
            table, value_type.result, target_type
        ):
            return " Call it to use its result."
        if isinstance(expr, (StringLit, IntLit, DecimalLit, BoolLit)):
            # Another literal is meant, and a constant position takes no cast.
            return ""
        return self._cast_hint(value_type, target_type)

    def _cast_hint(self, value_type: Type, target_type: Type) -> str:
        """Suggest the cast between two scalar types, or from ``json``; empty if none fits."""
        table = self._env.type_table
        scalars = (TextType, IntType, DecimalType, BoolType)
        if contains_inference_var(target_type) or not (
            isinstance(value_type, scalars)
            and isinstance(target_type, scalars)
            or isinstance(value_type, JsonType)
            and satisfies(target_type, BuiltinTrait.DECODABLE, table, no_builtin_given)
        ):
            return ""
        match cast_classification(value_type, target_type, table):
            case CastKind.TOTAL_RENDER if not isinstance(value_type, JsonType):
                return " Convert it with 'as text'."
            case CastKind.FALLIBLE:
                return (
                    f" Convert it with 'as {target_type!r}', which raises 'CastError' if the "
                    "value does not fit."
                )
            case _:
                return ""

    def _unify_flexible_boundary(
        self, value_type: Type, target_type: Type, span: SourceSpan
    ) -> None:
        """Constrain a boundary whose types are not yet solved, as an argument slot does.

        A failure is a mismatch whatever the unsolved parts become, so it is reported as one.
        """
        engine = self._active_inference_engine()
        wanted, got = engine.zonk(target_type), engine.zonk(value_type)
        try:
            engine.unify(
                value_type,
                target_type,
                engine.origin(
                    span, role=ConstraintRole.VALUE_BOUNDARY, subject="expected type", named=False
                ),
            )
        except InferenceError:
            raise self._type_mismatch(got, wanted, span) from None

    def _reject_unfit_result(self, value_type: Type, target_type: Type, span: SourceSpan) -> None:
        """Report a result no solution of its unsolved parts fits into *target_type* as a mismatch.

        Called when the result's region leaves a type argument unresolved: the shape is what
        to fix then, not the missing argument.
        """
        value_type = self._active_inference_engine().zonk(value_type)
        if not is_assignable_in(self._env.type_table, value_type, target_type):
            self._unify_flexible_boundary(value_type, target_type, span)

    def _resolve_annotation(self, ann: TypeExpr | None) -> Type | None:
        if ann is None:
            return None
        # Annotations inside a generic ``def`` body (e.g. ``let x: T = …``) may
        # reference the def's rigid type variables.
        return self._env.resolve_type_expr(ann, type_vars=self._current_type_vars)

    # ------------------------------------------------------------------
    # Result
    # ------------------------------------------------------------------

    @property
    def env(self) -> TypeEnvironment:
        """The environment of the module being checked."""
        return self._env

    def result(self) -> CheckedModule:
        """The checked module, with its reference summaries."""
        checked = self.initialized_result()
        summaries = compute_references(checked)
        return replace(
            checked,
            declaration_references=summaries.declarations,
            binding_references=summaries.bindings,
            field_default_references=summaries.field_defaults,
        )

    def _built_evidence(
        self,
    ) -> tuple[dict[int, tuple[EvidenceTerm, ...]], dict[int, HostEvidenceTerms]]:
        """Build the module's evidence, rejecting a rendering or reading that has none."""
        try:
            return (
                build_evidence(self, self.final_constraints),
                build_host_evidence(self, self.final_constraints),
            )
        except UnbuiltOccurrence as occurrence:
            node_id = occurrence.node_id
            spans: list[SourceSpan] = []

            def find(node: object) -> None:
                if node_id_of(node) == node_id:
                    spans.append(cast("Program", node).span)

            walk(self._resolved.program, find)
            error = occurrence.error
            if isinstance(error, UnboundedShow):
                raise AglTypeError(_unbounded_show_message(error), span=spans[0]) from occurrence
            report = self._unreadable.get(node_id) or partial(
                self._unmet_error,
                subject="The value",
                givens=NO_GIVENS,
                site=_GoalSite.CALL,
                callee=None,
                node_id=node_id,
                span=spans[0],
            )
            raise report(error.component) from occurrence

    def initialized_result(self) -> CheckedModule:
        """The checked module without summaries, rejecting its initialization cycles."""
        # Region finalization emits warnings out of source order; report them in it.
        warnings = sorted(self._warnings, key=_source_position)
        evidence, host_evidence = self._built_evidence()
        checked = CheckedModule(
            resolved=self._resolved,
            module_id=self._module_id,
            node_types=self._node_types,
            evidence=evidence,
            host_evidence=host_evidence,
            member_evidence_bases=self._member_evidence_bases,
            implied_constraints=self.implied_constraints,
            warnings=tuple(warnings),
            type_env=self._env,
            function_signatures=self._env.all_function_signatures(),
            cast_specs=self._cast_specs,
            argument_bindings=ArgumentBindings(
                function_calls=self._function_call_bindings,
                function_param_types=self._function_call_param_types,
                constructor_calls=self._constructor_call_bindings,
                constructor_patterns=self._constructor_pattern_bindings,
            ),
            pattern_classifications=self._pattern_classifications,
            partial_calls=self._partial_calls,
            slot_resolution=self._slot_resolution,
            slot_constructor_refs=self._slot_constructor_refs,
            selected_constructor_refs=self._selected_constructor_refs,
            pattern_binding_refs=self._pattern_binding_refs,
            pattern_constructor_refs=self._pattern_constructor_refs,
            pattern_constructor_owners=self._pattern_constructor_owners,
            method_selections=self._method_selections,
            explicit_builtin_targets=self._explicit_builtin_targets,
            constructor_signatures=self._constructor_signatures,
            program_config_targets=self._program_config_targets,
        )
        require_acyclic_initialization((initialization_bindings(checked),))
        return checked


# ---------------------------------------------------------------------------
# Checked-output construction
# ---------------------------------------------------------------------------


def prepare_module_headers(
    resolved: ModuleResolution,
    *,
    env: TypeEnvironment,
    module_id: ModuleId,
) -> None:
    """Build a module's type table and pre-register its function and instance headers."""
    _TypeBuilder(
        env,
        module_id=module_id,
        attributes=resolved.attributes,
    ).collect(resolved.program)
    prepare_module_trait_members(env, module_id, resolved)
    header_checker = _Checker(
        env=env,
        resolved=resolved,
        module_id=module_id,
    )
    for item in static_items(resolved.program.body.items):
        if isinstance(item, FuncDef):
            header_checker._preregister_funcdef(item)
    prepare_module_instances(env, module_id, resolved)


@dataclass(frozen=True, slots=True)
class _ModuleBodies:
    """One module's checked bodies, to finalize once its whole import SCC is checked."""

    checker: _Checker

    def finalize(self) -> CheckedModule:
        """Check initialization, summarize references and seal the module."""
        with self.checker.env.module_spelling():
            checked = self.checker.result()
            seal_checked_module(checked)
            return checked

    def check_initialization(self) -> None:
        """Report :meth:`finalize`'s user-facing error, publishing nothing."""
        with self.checker.env.module_spelling():
            self.checker.initialized_result()


def _complete_import_scc(
    bodies: Sequence[_ModuleBodies], constraints: dict[int, tuple[ImpliedEv, ...]]
) -> None:
    """Complete what an import SCC's bodies record only jointly, before any is finalized.

    *constraints* holds the hidden entries of every already final function, and gains the
    SCC's.
    """
    checkers = [module_bodies.checker for module_bodies in bodies]
    for checker in checkers:
        constraints.update(checker.member_needs)
    complete_implied(checkers, constraints)
    for checker in checkers:
        checker.require_constant_field_defaults()
        checker.final_constraints = constraints
    for checker in checkers:
        checker.implied_constraints = {
            decl: constraints[decl]
            for decl in (*checker.need_nodes, *checker.member_needs)
            if decl in constraints
        }
        checker.env.implied_constraints.update(checker.implied_constraints)


def _finalize_import_scc(
    pending: Iterable[_ModuleBodies], constraints: dict[int, tuple[ImpliedEv, ...]]
) -> list[CheckedModule]:
    """Finalize an import SCC's modules, drawing all of *pending*'s bodies first.

    *pending* checks each module's bodies as it is drawn, in dependency order.
    A failing body does not preempt an earlier module's initialization error.
    *constraints* is as for :func:`_complete_import_scc`.
    """
    bodies: list[_ModuleBodies] = []
    try:
        for module_bodies in pending:
            bodies.append(module_bodies)
    except (AglError, RecursionError):
        for module_bodies in bodies:
            module_bodies.check_initialization()
        raise
    _complete_import_scc(bodies, constraints)
    return [module_bodies.finalize() for module_bodies in bodies]


def _check_module_bodies(
    resolved: ModuleResolution,
    *,
    env: TypeEnvironment,
    module_id: ModuleId,
    candidate_records: Mapping[int, FunctionSignatureRecord],
    declaration_spans: Mapping[DeclarationKey, SourceSpan],
) -> _ModuleBodies:
    """Check a module's bodies using an environment with its headers prepared.

    ``_Checker`` owns expression-region close/finalize validation, so no
    provisional inference state outlives this call. Diagnostics spell types as
    the module writes them.
    """
    with env.module_spelling():
        checker = _Checker(
            env=env,
            resolved=resolved,
            module_id=module_id,
            candidate_records=candidate_records,
            declaration_spans=declaration_spans,
        )
        checker.check_body(resolved.program)
        return _ModuleBodies(checker)
