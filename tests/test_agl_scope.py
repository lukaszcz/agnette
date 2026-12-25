"""Tests for the AgL scope/name-resolution pass.

All tests drive real AgL source through the inline, file or REPL entry pipelines.

Tests assert on user-visible behavior: ``AglScopeError`` diagnostics and
observable side-table behavior via the public ``ModuleResolution`` API.  They
deliberately do *not* pin internal implementation details.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglTypeError, HiddenMemberError
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.repl import ReplSession
from agnette.agl.scope import BuiltinKind, ModuleResolution
from agnette.agl.scope.symbols import (
    AglScopeError,
    AmbiguousConstructorError,
    AmbiguousQualificationError,
    BinderKind,
    BindingRef,
    ConstructorRef,
    DeclaredOrigin,
    DuplicateDeclarationError,
    FinallyExitError,
    NoVisibleConstructorError,
    ReceiverOwner,
    ScopeNode,
    UnknownMemberError,
    UnknownQualifierError,
    dedupe_constructor_candidates,
)
from agnette.agl.semantics.values import IntValue
from agnette.agl.syntax.nodes import (
    AsPattern,
    AssignStmt,
    Call,
    Case,
    ConstructorPattern,
    FieldAccess,
    FuncDef,
    InterpSegment,
    IsTest,
    LetDecl,
    ScopeRegion,
    Template,
    VarRef,
)
from agnette.agl.syntax.visitor import walk
from tests.agl._scope_helpers import find_varref
from tests.agl.module_graph import (
    resolve_entry,
    resolve_inline_entry,
)
from tests.agl.qualifier_support import span_text

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def parse_and_resolve(
    source: str,
    *,
    origin_path: Path | None = None,
    parent_scope: ScopeNode | None = None,
    default_stdlib: bool = True,
) -> ModuleResolution:
    """Resolve test-only inline source as ``agm exec -c`` does."""
    return resolve_inline_entry(
        source,
        origin_path=origin_path,
        parent_scope=parent_scope,
        default_stdlib=default_stdlib,
    )


def parse_and_resolve_file(source: str, *, default_stdlib: bool = True) -> ModuleResolution:
    """Resolve static test source without applying the command entry transform."""
    return resolve_entry(source, default_stdlib=default_stdlib)


def parse_and_resolve_repl(
    source: str, *, parent_scope: ScopeNode | None = None
) -> ModuleResolution:
    """Resolve a test-only REPL entry, whose root admits incremental statements."""
    return resolve_entry(
        source,
        parent_scope=parent_scope or ScopeNode(node_id=-1, parent=None, scope_path=()),
    )


def reject_scope(source: str, *, default_stdlib: bool = True) -> AglScopeError:
    """Assert that *source* fails scope resolution and return the error."""
    with pytest.raises(AglScopeError) as exc_info:
        parse_and_resolve(source, default_stdlib=default_stdlib)
    return exc_info.value


def diag(err: AglScopeError) -> tuple[int, str]:
    """Return (line, message) from an AglScopeError."""
    d = err.to_diagnostic()
    return d.line, d.message


def quoted_names(message: str) -> list[str]:
    """Return the single-quoted names a diagnostic mentions, in order."""
    return re.findall(r"'([^']+)'", message)


def _ref(r: ModuleResolution, name: str, occurrence: int = -1) -> BindingRef:
    """Return the BindingRef for the VarRef named *name* (at *occurrence*) in *r.program*."""
    vr = find_varref(r.program, name, occurrence)
    return r.resolution[vr.node_id]


def _root_type_names(r: ModuleResolution) -> frozenset[str]:
    """Return the bare names of *r*'s root-level type declarations.

    Root paths in ``declared_type_paths`` are exactly the single-segment ones.
    """
    return frozenset(path[0] for path in r.declared_type_paths if len(path) == 1)


def rejection(source: str, *, default_stdlib: bool = True) -> tuple[type[AglScopeError], str]:
    """The class of the error rejecting *source* and the source text its span covers."""
    err = reject_scope(source, default_stdlib=default_stdlib)
    assert err.span is not None
    return type(err), span_text(source, err.span)


# ---------------------------------------------------------------------------
# Scope regions
# ---------------------------------------------------------------------------


class TestScopeRegions:
    def test_regions_and_shorthand_collect_members_in_one_scope(self) -> None:
        resolved = parse_and_resolve(
            "scope Point\n"
            "  def distance() -> int = 0\n"
            "end Point\n"
            "\n"
            "def Point::length() -> int = 0\n"
            "()"
        )

        members = {
            name
            for (module_id, path, name) in resolved.declarations
            if module_id == ENTRY_ID and path == ("Point",)
        }
        assert members == {"distance", "length"}

    def test_repeated_regions_extend_the_same_scope(self) -> None:
        resolved = parse_and_resolve(
            "scope Point\n  def x() -> int = 0\nend Point\n"
            "\n"
            "scope Point\n  def y() -> int = 0\nend Point\n\n()"
        )

        assert {
            name for (_module_id, path, name) in resolved.declarations if path == ("Point",)
        } == {"x", "y"}

    def test_type_scope_merges_with_a_region_and_collects_variants(self) -> None:
        resolved = parse_and_resolve(
            "scope Result\n  def describe() -> int = 0\nend Result\n\nenum Result = ok | error\n()"
        )

        assert (ENTRY_ID, (), "Result") in resolved.declarations
        assert (ENTRY_ID, ("Result",), "describe") in resolved.declarations
        assert (ENTRY_ID, ("Result",), "ok") in resolved.declarations
        assert (ENTRY_ID, ("Result",), "error") in resolved.declarations

    def test_type_then_region_merges_into_the_type_scope(self) -> None:
        resolved = parse_and_resolve(
            "enum Result = ok | error\n"
            "\n"
            "scope Result\n"
            "  def describe() -> int = 0\n"
            "end Result\n"
            "\n"
            "()"
        )

        assert set(resolved.scope_nodes[("Result",)].members) == {"ok", "error", "describe"}

    def test_nested_type_establishes_a_nested_scope(self) -> None:
        resolved = parse_and_resolve("scope A\n  enum T = value\nend A\n\n()")

        assert (ENTRY_ID, ("A",), "T") in resolved.declarations
        assert (ENTRY_ID, ("A", "T"), "value") in resolved.declarations

    def test_scoped_enum_variant_yields_to_an_enclosing_scope_member(self) -> None:
        resolved = parse_and_resolve(
            "enum A::Choice = picked\ndef A::picked() -> int = 0\nA::picked()"
        )
        ref = _ref(resolved, "picked")
        assert (ref.kind, ref.scope_path) == (BinderKind.function_binding, ("A",))

    def test_inline_members_establish_nested_type_scopes(self) -> None:
        resolved = parse_and_resolve("enum Tree = Leaf | Node(value: int)\n()")

        assert ("Tree", "Leaf") in resolved.declared_type_paths
        assert ("Tree", "Node") in resolved.declared_type_paths

    def test_scoped_members_resolve_from_their_exact_path(self) -> None:
        resolved = parse_and_resolve("def A::f() -> int = 0\nA::f()")
        assert _ref(resolved, "f").decl_node_id == (
            resolved.declarations[(ENTRY_ID, ("A",), "f")].decl_node_id
        )

    @pytest.mark.parametrize(
        ("source", "name", "line"),
        (
            (
                "scope Point\n  def distance() -> int = 0\nend Point\n"
                "\n"
                "def Point::distance() -> int = 1",
                "distance",
                5,
            ),
            ("scope Point\nend Point\n\ndef Point() -> int = 0", "Point", 4),
            ("record Point\ndef Point() -> int = 0", "Point", 2),
            ("enum Point = one | one", "one", 1),
        ),
    )
    def test_same_path_declaration_collisions_are_rejected(
        self, source: str, name: str, line: int
    ) -> None:
        err = reject_scope(source)

        reported_line, message = diag(err)
        assert name in message
        # The complaint locates the later declaration, not the first one.
        assert reported_line == line

    def test_enum_member_spelling_can_be_claimed_in_its_enclosing_scope(self) -> None:
        resolved = parse_and_resolve("enum Point = origin\ndef origin() -> int = 0\norigin()")
        ref = _ref(resolved, "origin")
        assert (ref.kind, ref.scope_path) == (BinderKind.function_binding, ())


# ---------------------------------------------------------------------------
# Scoped `let`/`var` bindings — members, not lexical bindings
# ---------------------------------------------------------------------------


class TestScopedBindings:
    """A `let`/`var` with a scope path is a member of that path, not a local binding.

    Region form (``scope A / let x = 1 / end A``) and root shorthand
    (``let A::x = 1``) declare the same member and share every rule below.
    """

    def test_bare_visible_inside_its_own_region(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n  let x = 1\n  def read() -> int = x\nend A\n\nA::read()"
        )
        assert _ref(resolved, "x").kind is BinderKind.let_binding
        assert _ref(resolved, "x").scope_path == ("A",)

    def test_bare_visible_from_a_nested_region_via_the_outward_walk(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n"
            "  let x = 1\n"
            "\n"
            "  scope B\n"
            "    def read() -> int = x\n"
            "  end B\n"
            "end A\n"
            "\n"
            "A::B::read()"
        )
        assert _ref(resolved, "x").kind is BinderKind.let_binding

    def test_double_colon_anchors_at_the_module_root_from_inside_a_region(self) -> None:
        resolved = parse_and_resolve_file(
            "let x: int = 1\n\nscope A\n  let x = 2\n  def read() -> int = ::x\nend A"
        )
        assert _ref(resolved, "x").scope_path == ()

    def test_exact_path_reference_from_outside_the_region(self) -> None:
        resolved = parse_and_resolve("scope A\n  let x = 1\nend A\n\nlet y = A::x\ny")
        assert _ref(resolved, "x").scope_path == ("A",)
        assert _ref(resolved, "x").kind is BinderKind.let_binding

    def test_shorthand_rhs_sees_an_earlier_regions_member_bare(self) -> None:
        """A root shorthand's RHS resolves in its own scope path's layer."""
        resolved = parse_and_resolve_file(
            "scope A\n  let base = 1\nend A\n\nvar A::next = base + 1"
        )
        assert set(resolved.scope_nodes[("A",)].members) == {"base", "next"}
        assert _ref(resolved, "base").scope_path == ("A",)

    def test_region_sees_an_earlier_shorthands_member_bare(self) -> None:
        resolved = parse_and_resolve_file(
            "let A::base = 1\n\nscope A\n  def read() -> int = base\nend A"
        )
        assert set(resolved.scope_nodes[("A",)].members) == {"base", "read"}

    def test_repeated_region_blocks_extend_the_same_scope(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n  let x = 1\nend A\n\nscope A\n  let y = x\nend A\n\n()"
        )
        assert set(resolved.scope_nodes[("A",)].members) == {"x", "y"}

    @pytest.mark.parametrize(
        ("source", "name"),
        (
            ("scope A\n  def f() -> int = 0\n  let f = 1\nend A\n\n()", "f"),
            ("scope A\n  let x = 1\n  let x = 2\nend A\n\n()", "x"),
            ("scope A\n  record R\n  let R = 1\nend A\n\n()", "R"),
            ("scope A\n  var x = 1\n  var x = 2\nend A\n\n()", "x"),
        ),
        ids=("binding-vs-def", "binding-vs-binding", "binding-vs-type", "binding-vs-binding-var"),
    )
    def test_binding_duplicate_at_the_same_path_is_rejected(self, source: str, name: str) -> None:
        err = reject_scope(source)
        line, message = diag(err)
        assert name in message
        # The complaint locates the second declaration, on the third line.
        assert line == 3

    @pytest.mark.parametrize(
        "source",
        (
            "scope A\n  let B = 1\n\n  scope B\n    def q() -> int = 2\n  end B\nend A\n\n()",
            "scope A\n\n  scope B\n    def q() -> int = 2\n  end B\n\n  let B = 1\nend A\n\n()",
            "scope A\n"
            "  def B() -> int = 1\n"
            "\n"
            "  scope B\n"
            "    def q() -> int = 2\n"
            "  end B\n"
            "end A\n"
            "\n"
            "()",
            "scope A\n"
            "\n"
            "  scope B\n"
            "    def q() -> int = 2\n"
            "  end B\n"
            "\n"
            "  def B() -> int = 1\n"
            "end A\n"
            "\n"
            "()",
            "let A::B = 1\n\nscope A\n\n  scope B\n    def q() -> int = 2\n  end B\nend A\n\n()",
            "scope A\n\n  scope B\n    def q() -> int = 2\n  end B\nend A\n\nlet A::B = 1\n()",
        ),
        ids=(
            "region-let-before-nested-scope",
            "region-nested-scope-before-let",
            "region-def-before-nested-scope",
            "region-nested-scope-before-def",
            "shorthand-let-before-nested-scope",
            "nested-scope-before-shorthand-let",
        ),
    )
    def test_binding_collides_with_a_nested_scope_layer(self, source: str) -> None:
        """A member cannot claim a name already owned by a nested scope layer, in either order."""
        with pytest.raises(AglScopeError) as exc_info:
            parse_and_resolve_file(source.removesuffix("\n()"))
        message = exc_info.value.to_diagnostic().message
        assert "B" in message

    def test_earlier_block_cannot_see_a_later_blocks_binding(self) -> None:
        with pytest.raises(AglScopeError):
            parse_and_resolve(
                "scope A\n  def f() -> int = A::y\nend A\n\nscope A\n  let y = 1\nend A\n\nA::f()"
            )

    def test_reverse_order_of_repeated_blocks_succeeds(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n  let y = 1\nend A\n\nscope A\n  def f() -> int = A::y\nend A\n\nA::f()"
        )
        assert set(resolved.scope_nodes[("A",)].members) == {"y", "f"}

    def test_reference_textually_before_a_shorthand_binding_is_rejected(self) -> None:
        with pytest.raises(AglScopeError):
            parse_and_resolve("def f() -> int = A::x\nlet A::x = 1\nf()")

    @pytest.mark.parametrize("keyword", ("let", "var"))
    def test_binder_path_in_a_nested_block_is_rejected(self, keyword: str) -> None:
        with pytest.raises(AglScopeError):
            parse_and_resolve(f"if true =>\n  {keyword} A::x = 1\n  x\n| else =>\n  0\n")

    def test_multi_segment_scoped_let_and_var(self) -> None:
        resolved = parse_and_resolve_file("let A::B::x = 1\nvar A::B::y = 2")
        assert set(resolved.scope_nodes[("A", "B")].members) == {"x", "y"}


class TestScopedBindingUsePrecedence:
    """A local ``use`` — glob, selected-tail, or ``hiding`` — resolves live.

    A local ``use`` records its target scope path together with its full
    selection (mode, items, renames) and resolves it against the scope tree
    at every later bare reference, never through a snapshot taken when the
    ``use`` itself is walked. A declaration (``def``/type) is fully collected
    in the pre-pass, so every ``use`` sees it regardless of order; a scoped
    binder is registered only when the walk reaches it, so a reference
    textually walked *after* the binder's own registration still reaches it
    even though the ``use`` came first -- textual precedence still governs a
    reference walked *before* the binder, with no dedicated check, for every
    selection form alike.
    """

    def test_use_before_the_binding_does_not_see_it(self) -> None:
        """The reference is walked before the binder registers inside the earlier
        ``scope B`` block, so even the live scope-use re-check finds nothing."""
        with pytest.raises(AglScopeError):
            parse_and_resolve(
                "scope B\n  use A::*\n  def get() -> int = x\nend B\n"
                "\n"
                "scope A\n  let x = 1\nend A\n\nB::get()"
            )

    def test_use_after_the_binding_sees_it(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n"
            "  let x = 1\n"
            "end A\n"
            "\n"
            "scope B\n"
            "  use A::*\n"
            "  def get() -> int = x\n"
            "end B\n"
            "\n"
            "B::get()"
        )
        assert _ref(resolved, "x").scope_path == ("A",)

    def test_use_before_a_declaration_still_sees_it(self) -> None:
        """Declarations stay order-independent even when a scope use precedes their block."""
        resolved = parse_and_resolve(
            "scope B\n  use A::*\n  def get() -> int = f()\nend B\n"
            "\n"
            "scope A\n  def f() -> int = 0\nend A\n"
            "\n"
            "B::get()"
        )
        assert _ref(resolved, "f").scope_path == ("A",)

    def test_use_before_the_binding_sees_a_later_reference(self) -> None:
        """Header placement forces ``use A::*`` before ``scope A`` at the module
        root, so its own member snapshot cannot yet hold ``x``; the bare
        reference below is walked after ``scope A`` registers it, so the live
        re-check reaches it instead of falling through to an error."""
        resolved = parse_and_resolve("use A::*\n\nscope A\n  var x = 1\nend A\n\nx := x + 1\nx")
        assert _ref(resolved, "x").scope_path == ("A",)
        assert _ref(resolved, "x").kind is BinderKind.var_binding

    def test_selected_use_before_the_binding_sees_a_later_reference(self) -> None:
        """A selected ``use A::{x}`` reaches a binder declared after it too.

        Before the uniform mechanism, only the glob form was recorded for
        live lookup, so a selected tail failed at the ``use`` site for a
        member its equivalent glob form already reaches.
        """
        resolved = parse_and_resolve("use A::{x}\n\nscope A\n  var x = 1\nend A\n\nx := x + 1\nx")
        assert _ref(resolved, "x").scope_path == ("A",)
        assert _ref(resolved, "x").kind is BinderKind.var_binding

    def test_hiding_use_before_the_binding_sees_the_non_hidden_later_reference(self) -> None:
        """A filtered ``hiding`` use reaches::* its non-hidden member too, live."""
        resolved = parse_and_resolve(
            "use A::* hiding y\n\nscope A\n  var x = 1\n  var y = 2\nend A\n\nx := x + 1\nx"
        )
        assert _ref(resolved, "x").scope_path == ("A",)
        assert _ref(resolved, "x").kind is BinderKind.var_binding

    def test_hiding_use_still_hides_a_member_declared_after_it(self) -> None:
        """The hidden member stays unreachable bare even though it is
        registered after the ``use``, live, exactly as the exposed sibling
        member is reached live."""
        with pytest.raises(HiddenMemberError):
            parse_and_resolve("use A::* hiding y\n\nscope A\n  var x = 1\n  var y = 2\nend A\n\ny")

    def test_hiding_rejects_a_member_missing_after_the_scope_is_complete(self) -> None:
        with pytest.raises(AglScopeError):
            parse_and_resolve("use A::* hiding missing\n\nscope A\n  let x = 1\nend A\n\n()")

    def test_selected_use_before_the_binding_does_not_see_a_reference_before_it(self) -> None:
        """Textual precedence holds for selected tails too: a reference walked
        before the binder registers still fails, even though the ``use``
        textually precedes both."""
        with pytest.raises(AglScopeError):
            parse_and_resolve(
                "scope B\n  use A::{x}\n  def get() -> int = x\nend B\n"
                "\n"
                "scope A\n  let x = 1\nend A\n\nB::get()"
            )

    def test_hiding_use_before_the_binding_does_not_see_a_reference_before_it(self) -> None:
        """Textual precedence holds for ``hiding`` too."""
        with pytest.raises(AglScopeError):
            parse_and_resolve(
                "scope B\n  use A::* hiding y\n  def get() -> int = x\nend B\n"
                "\n"
                "scope A\n  let x = 1\n  let y = 2\nend A\n\nB::get()"
            )

    def test_scope_use_sees_a_member_added_in_a_later_reopening(self) -> None:
        """``use A::*`` is recorded while region A is still empty (region B's
        first block); region A only gains ``x`` afterward, and a reference
        reaches it only once region B is reopened later still. The live scope-use
        re-check must answer correctly at that later point, not from
        whatever region A looked like when the ``use`` itself was walked."""
        resolved = parse_and_resolve(
            "scope B\n  use A::*\nend B\n"
            "\n"
            "scope A\n  var x = 1\nend A\n"
            "\n"
            "scope B\n  def get() -> int = x\nend B\n"
            "\n"
            "B::get()"
        )
        assert _ref(resolved, "x").scope_path == ("A",)

    def test_scope_use_sees_a_member_registered_after_an_earlier_reference_resolved(self) -> None:
        """The target region gains a second member *between* two bare
        references that both go through the same ``use``: the first
        reference resolves against the region as it stands then, and the
        second must still reach the member registered after it."""
        resolved = parse_and_resolve(
            "scope A\n  var x = 1\nend A\n"
            "\n"
            "scope B\n  use A::*\n  def first() -> int = x\nend B\n"
            "\n"
            "scope A\n  var y = 2\nend A\n"
            "\n"
            "scope B\n  def second() -> int = y\nend B\n"
            "\n"
            "B::first() + B::second()"
        )
        assert _ref(resolved, "x").scope_path == ("A",)
        assert _ref(resolved, "y").scope_path == ("A",)

    def test_selected_tail_and_hiding_of_the_same_items_are_exact_complements(self) -> None:
        """``use A::{x, y}`` and ``use A::* hiding x, y`` select complementary
        members of the same three-member scope: the selected tail reaches
        ``x``/``y`` bare and leaves ``z`` unreachable, while ``hiding``
        reaches ``z`` bare and leaves ``x``/``y`` unreachable. Both selection
        forms share one implementation, so this pins the two branches against
        each other for an identical item set."""
        resolved_using = parse_and_resolve(
            "use A::{x, y}\n\nscope A\n  var x = 1\n  var y = 2\n  var z = 3\nend A\n"
            "\n"
            "x := x + 1\ny := y + 1\nx + y"
        )
        assert _ref(resolved_using, "x").scope_path == ("A",)
        assert _ref(resolved_using, "y").scope_path == ("A",)
        with pytest.raises(AglScopeError):
            parse_and_resolve(
                "use A::{x, y}\n\nscope A\n  var x = 1\n  var y = 2\n  var z = 3\nend A\n\nz"
            )

        resolved_hiding = parse_and_resolve(
            "use A::* hiding x, y\n\nscope A\n  var x = 1\n  var y = 2\n  var z = 3\nend A\n\nz"
        )
        assert _ref(resolved_hiding, "z").scope_path == ("A",)
        with pytest.raises(HiddenMemberError):
            parse_and_resolve(
                "use A::* hiding x, y\n\nscope A\n  var x = 1\n  var y = 2\n  var z = 3\nend A\n\nx"
            )

    def test_hiding_use_reaches_the_non_hidden_member_before_the_hidden_one_is_registered(
        self,
    ) -> None:
        """A ``use … hiding`` exclusion set does not depend on whether the
        excluded item currently matches anything in the target: the
        non-hidden member resolves correctly through a live reference walked
        while the hidden member has not yet been registered."""
        resolved = parse_and_resolve(
            "scope B\n  use A::* hiding y\nend B\n"
            "\n"
            "scope A\n  var x = 1\nend A\n"
            "\n"
            "scope B\n  def mid() -> int = x\nend B\n"
            "\n"
            "scope A\n  var y = 2\nend A\n"
            "\n"
            "B::mid()"
        )
        assert _ref(resolved, "x").scope_path == ("A",)


class TestScopedConstructorCandidateUnion:
    """A bare constructor pattern's candidates union every same-named constructor in scope.

    A scope's own directly-declared constructor, every child enum's variant
    sharing its name, and each enclosing scope layer's are all candidates.
    """

    def _pattern(self, resolved: ModuleResolution) -> ConstructorPattern:
        region = resolved.program.body.items[0]
        func = next(item for item in region.items if isinstance(item, FuncDef))
        case = func.body.items[0]
        assert isinstance(case, Case)
        pattern = case.branches[0].pattern
        assert isinstance(pattern, ConstructorPattern)
        return pattern

    def test_two_enums_sharing_a_variant_name_in_one_scope_union_deterministically(
        self,
    ) -> None:
        resolved = parse_and_resolve(
            "scope S\n"
            "  enum A\n"
            "    | V(x: int)\n"
            "  enum B\n"
            "    | V(y: text)\n"
            "  def f(a: A) -> int =\n"
            "    case a of\n"
            "    | V(x) => x\n"
            "end S\n"
            "\n"
            "S::f(S::A::V(x = 1))\n"
        )
        pattern = self._pattern(resolved)
        candidates = resolved.pattern_constructor_candidates[pattern.node_id]
        owners = {candidate.owner_path for candidate in candidates}
        assert owners == {("S", "A"), ("S", "B")}

    def test_scope_own_constructor_and_child_enum_variant_both_stay_candidates(self) -> None:
        """A scope's own record and a child enum's variant sharing a name both survive."""
        resolved = parse_and_resolve(
            "scope Config\n"
            "  record V\n"
            "    n: int\n"
            "  enum E\n"
            "    | V(m: int)\n"
            "  def pick(x: V) -> int =\n"
            "    case x of\n"
            "    | V(n) => n\n"
            "end Config\n"
            "\n"
            "Config::pick(Config::V(n = 1))\n"
        )
        pattern = self._pattern(resolved)
        candidates = resolved.pattern_constructor_candidates[pattern.node_id]
        owners = {(candidate.owner_path, candidate.owner_name) for candidate in candidates}
        assert owners == {(("Config",), "V"), (("Config", "E"), "V")}

    def test_outward_walk_collects_every_scope_layer(self) -> None:
        """A nested scope's own same-named record and an ancestor's are both candidates."""
        resolved = parse_and_resolve(
            "scope A\n"
            "  record Item\n"
            "    label: text\n"
            "\n"
            "  scope B\n"
            "    record Item\n"
            "      value: int\n"
            "    def pick(i: Item) -> int =\n"
            "      case i of\n"
            "      | Item(value) => value\n"
            "  end B\n"
            "end A\n"
            "\n"
            "A::B::pick(A::B::Item(value = 5))\n"
        )
        region_a = resolved.program.body.items[0]
        region_b = next(item for item in region_a.items if isinstance(item, ScopeRegion))
        func = next(item for item in region_b.items if isinstance(item, FuncDef))
        case = func.body.items[0]
        assert isinstance(case, Case)
        pattern = case.branches[0].pattern
        assert isinstance(pattern, ConstructorPattern)
        candidates = resolved.pattern_constructor_candidates[pattern.node_id]
        owners = {candidate.owner_path for candidate in candidates}
        assert owners == {("A",), ("A", "B")}


class TestMissingLocalScopeMember:
    """A plain scope lacking the member fails alike in value, pattern and ``is`` position."""

    @pytest.mark.parametrize(
        "use",
        (
            "Paint::Missing",
            "c is Paint::Missing",
            "case c of\n  | Paint::Missing => 1\n  | _ => 2",
        ),
        ids=("value", "is", "pattern"),
    )
    def test_is_a_scope_error_in_every_position(self, use: str) -> None:
        error = reject_scope(
            "scope Paint\n  enum Col = Red | Blue\nend Paint\n\n"
            f"let c: Paint::Col = Paint::Col::Red\n{use}\n"
        )

        assert type(error) is UnknownMemberError


class TestConstructorCandidateDeduplication:
    """``dedupe_constructor_candidates`` keeps each distinct candidate once."""

    def test_keeps_first_occurrence_of_each_distinct_candidate_across_interleaving(
        self,
    ) -> None:
        """A repeated candidate does not resurface after a differing same-id candidate.

        Both candidates below share ``owner_decl_node_id`` but disagree on their
        canonical metadata, so they are genuinely distinct declarations. The
        first candidate then recurs later in the sequence; only its first
        occurrence should survive, regardless of what was seen in between.
        """
        first = ConstructorRef(owner_name="A", owner_decl_node_id=1, type_params=())
        second = ConstructorRef(owner_name="B", owner_decl_node_id=1, type_params=())
        deduped = dedupe_constructor_candidates((first, second, first))
        assert deduped == (first, second)


class TestScopedAssignment:
    """Qualified assignment to a scoped member.

    ``A::count := e`` consults the same per-path member namespace a qualified
    read consults, so a scoped ``var`` is assignable through its path while a
    scoped ``let`` -- or a ``def``, a type, or an agent sharing its path --
    reuses the immutable-binder diagnostic.
    """

    def _assign_ref(self, resolved: ModuleResolution) -> BindingRef:
        assign = next(item for item in resolved.program.body.items if isinstance(item, AssignStmt))
        return resolved.resolution[assign.node_id]

    def test_qualified_assign_to_scoped_var_at_root(self) -> None:
        resolved = parse_and_resolve("scope A\n  var count = 0\nend A\n\nA::count := 1\nA::count")
        ref = self._assign_ref(resolved)
        assert ref.mutable is True
        assert ref.scope_path == ("A",)
        assert ref.kind is BinderKind.var_binding

    def test_qualified_assign_resolves_use_alias(self) -> None:
        resolved = parse_and_resolve(
            "use A as X\n\nscope A\n  var count = 0\nend A\n\nX::count := 1\nX::count"
        )
        ref = self._assign_ref(resolved)
        assert ref.mutable is True
        assert ref.scope_path == ("A",)
        assert ref.kind is BinderKind.var_binding

    def test_qualified_assign_to_multi_segment_scoped_var(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n"
            "\n"
            "  scope B\n"
            "    var count = 0\n"
            "  end B\n"
            "end A\n"
            "\n"
            "A::B::count := 1\n"
            "A::B::count"
        )
        ref = self._assign_ref(resolved)
        assert ref.scope_path == ("A", "B")

    def test_bare_assign_inside_own_region_resolves(self) -> None:
        resolved = parse_and_resolve(
            "scope A\n"
            "  var count = 0\n"
            "  def bump() -> unit =\n"
            "    count := count + 1\n"
            "    ()\n"
            "end A\n"
            "\n"
            "A::bump()"
        )
        assign = next(
            item for item in resolved.program.body.items[0].items if isinstance(item, FuncDef)
        ).body.items[0]
        assert isinstance(assign, AssignStmt)
        ref = resolved.resolution[assign.node_id]
        assert ref.scope_path == ("A",)
        assert ref.mutable is True

    def test_qualified_assign_to_unknown_member_is_a_focused_error(self) -> None:
        err = reject_scope("scope A\n  var count = 0\nend A\n\nA::missing := 2\n()")
        _, msg = diag(err)
        assert "missing" in msg
        assert "A" in msg


class TestScopeUseEnumOwners:
    """A local ``use`` must expose its enum type to `is` tests and `case`."""

    def test_is_test_resolves_enum_owner_contributed_by_a_scope_use(self) -> None:
        r = parse_and_resolve(
            "use A::*\n"
            "\n"
            "scope A\n"
            "  enum Status\n"
            "    | Good\n"
            "    | Bad\n"
            "end A\n"
            "\n"
            "let s = Status::Good\n"
            "s is Status::Good\n"
        )
        found: list[IsTest] = []
        walk(r.program, lambda node: found.append(node) if isinstance(node, IsTest) else None)
        assert len(found) == 1
        cref = r.constructor_refs[found[0].node_id]
        assert (cref.owner_path, cref.owner_name) == (("A", "Status"), "Good")

    def test_case_pattern_resolves_enum_owner_contributed_by_a_scope_use(self) -> None:
        r = parse_and_resolve(
            "use A::*\n"
            "\n"
            "scope A\n"
            "  enum Status\n"
            "    | Good\n"
            "    | Bad\n"
            "end A\n"
            "\n"
            "let s = Status::Good\n"
            "case s of\n"
            "  | Status::Good => 1\n"
            "  | Status::Bad => 2\n"
        )
        case_node = r.program.body.items[-1]
        assert isinstance(case_node, Case)
        good_pattern = case_node.branches[0].pattern
        assert isinstance(good_pattern, ConstructorPattern)
        cref = r.constructor_refs[good_pattern.node_id]
        assert (cref.owner_path, cref.owner_name) == (("A", "Status"), "Good")


# ---------------------------------------------------------------------------
# Basic acceptance
# ---------------------------------------------------------------------------


class TestAcceptance:
    def test_simple_let(self) -> None:
        r = parse_and_resolve('let x = "hello"\nx')
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_let_and_print(self) -> None:
        r = parse_and_resolve('let x = "hello"\nprint x')
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_var_and_assign(self) -> None:
        r = parse_and_resolve("var n: int = 0\nn := 1\nn")
        ref = _ref(r, "n")
        assert ref.kind == BinderKind.var_binding
        assert ref.mutable

    def test_let_referencing_a_typed_let_binding(self) -> None:
        r = parse_and_resolve('let spec: text = "x"\nlet x = spec\nx')
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_let_with_interpolation(self) -> None:
        r = parse_and_resolve('let name: text = "x"\nlet greeting = "Hello %{name}"\ngreeting')
        assert _ref(r, "greeting").kind == BinderKind.let_binding

    def test_simple_let_captured_by_function_still_resolves(self) -> None:
        resolved = parse_and_resolve_repl("let value = 1\ndef capture() = value\ncapture()")

        captured = find_varref(resolved.program, "value")
        assert resolved.resolution[captured.node_id].kind is BinderKind.let_binding

    def test_unit_lit(self) -> None:
        r = parse_and_resolve("()")
        assert r.resolution == {}

    def test_type_alias_at_root(self) -> None:
        r = parse_and_resolve("type MyText = text\n()")
        assert ("MyText",) in r.declared_type_paths

    def test_record_def_at_root(self) -> None:
        r = parse_and_resolve("record P\n  n: int\n()")
        lookup_p = r.root_scope.lookup("P")
        assert lookup_p is not None
        assert lookup_p.kind == BinderKind.constructor_binding

    def test_enum_def_at_root(self) -> None:
        r = parse_and_resolve("enum E\n  | A\n  | B\n()")
        assert "A" in r.constructor_candidates
        assert r.constructor_candidates["A"][0].owner_name == "A"

    def test_raise_expr(self) -> None:
        r = parse_and_resolve("raise 1\n")
        assert r.resolution == {}


# ---------------------------------------------------------------------------
# Block forward-scoping and isolation
# ---------------------------------------------------------------------------


class TestBlockScoping:
    def test_forward_binding_visible_after_let(self) -> None:
        """A name bound by ``let`` is visible to all subsequent items."""
        r = parse_and_resolve("let x = 1\nlet y = x\ny")
        assert _ref(r, "y").kind == BinderKind.let_binding

    def test_binding_not_visible_before_let(self) -> None:
        """A name is NOT visible before its binder in the same block."""
        err = reject_scope("let y = x\nlet x = 1\ny")
        line, msg = diag(err)
        assert line == 1
        assert "x" in msg

    def test_block_local_binding_does_not_escape(self) -> None:
        """A binding inside a nested block is not visible after the block."""
        err = reject_scope("try\n  let inner = 1\n  inner\ncatch _ =>\n  ()\ninner\n")
        line, msg = diag(err)
        assert line == 6
        assert "inner" in msg

    def test_outer_binding_visible_in_nested_block(self) -> None:
        """A binding from an outer scope is visible in nested blocks."""
        r = parse_and_resolve("let outer = 42\nif true =>\n  outer\n| else =>\n  outer\n")
        # Both VarRefs to "outer" (in then-branch and else-branch) resolve to the let_binding.
        assert _ref(r, "outer", occurrence=0).kind == BinderKind.let_binding
        assert _ref(r, "outer", occurrence=1).kind == BinderKind.let_binding

    def test_redeclaration_same_scope_let_let(self) -> None:
        err = reject_scope("let x = 1\nlet x = 2\nx")
        line, msg = diag(err)
        assert line == 2
        assert "x" in msg

    def test_redeclaration_same_scope_let_var(self) -> None:
        err = reject_scope("let twice = 1\nvar twice = 2\ntwice")
        line, msg = diag(err)
        assert line == 2
        assert "twice" in msg

    def test_redeclaration_same_scope_var_var(self) -> None:
        err = reject_scope("var a = 1\nvar a = 2\na")
        line, msg = diag(err)
        assert line == 2
        assert "a" in msg


class TestLetBindings:
    def test_wildcard_let_resolves_its_rhs_without_creating_a_binding(self) -> None:
        resolved = parse_and_resolve("let value = 1\nlet _ = value\n()")
        assert _ref(resolved, "value").kind is BinderKind.let_binding
        assert "_" not in resolved.root_scope.bindings


class TestLetBindingScope:
    def test_simple_let_binding_identity_is_its_declaration_node(self) -> None:
        resolved = parse_and_resolve_file("let value = 1")
        declaration = resolved.program.body.items[0]
        assert isinstance(declaration, LetDecl)
        binding = resolved.root_scope.lookup("value")
        assert binding is not None

        assert binding.decl_node_id == declaration.node_id

    def test_root_let_name_binds_despite_a_visible_constructor(self) -> None:
        resolved = parse_and_resolve("enum Flag\n  | on\nlet on = 1\nlet copied = on\ncopied")
        assert _ref(resolved, "on").kind is BinderKind.let_binding

    def test_let_initializer_cannot_see_its_own_name(self) -> None:
        reject_scope("let value = value\nvalue")

    def test_scoped_wildcard_name_creates_only_its_scope(self) -> None:
        resolved = parse_and_resolve("let A::_ = 1")
        scope = resolved.scope_nodes[("A",)]
        assert "_" not in scope.bindings

    def test_unimported_qualified_constructor_pattern_fails_as_its_value_does(self) -> None:
        reject_scope("let value = 1\ncase value of | missing::packet(_) => 1")


class TestWildcardBinders:
    def test_wildcard_binders_resolve_their_rhs_without_binding_a_name(self) -> None:
        resolved = parse_and_resolve("let value = 1\nlet _ = value\nvar _ = value\n()")
        assert _ref(resolved, "value", occurrence=0).kind is BinderKind.let_binding
        assert "_" not in resolved.root_scope.bindings

    def test_wildcard_binders_are_repeatable(self) -> None:
        parse_and_resolve("let _ = 1\nlet _ = 2\nvar _ = 3\n()")

    def test_wildcard_binder_is_not_readable(self) -> None:
        err = reject_scope("let _ = 1\n_")
        _, msg = diag(err)
        assert "_" in msg

    @pytest.mark.parametrize(
        "source",
        (
            "def f(_: int) -> int = (let _ = 0; _)\nf(1)",
            "for _ in [1] do (let _ = 0; _) done",
            "try () catch _ as _ => (let _ = 0; _)",
        ),
        ids=("parameter", "loop", "catch"),
    )
    def test_wildcard_is_not_readable_through_an_enclosing_binding(self, source: str) -> None:
        err = reject_scope(source)
        _, msg = diag(err)
        assert "_" in msg


# ---------------------------------------------------------------------------
# Assignment errors
# ---------------------------------------------------------------------------


class TestAssignErrors:
    def test_assign_to_undeclared(self) -> None:
        err = reject_scope("ghost := 1")
        line, msg = diag(err)
        assert line == 1
        assert "ghost" in msg

    def test_assign_to_a_qualified_type_names_the_whole_target(self) -> None:
        err = reject_scope("scope S\n  enum G[T]\n    | A(v: T)\nend S\n\nS::G := 1")
        assert "S::G" in quoted_names(diag(err)[1])

    @pytest.mark.parametrize(
        "source",
        (
            "let stable = 1\nstable := 2\nstable",
            "try\n  ()\ncatch _ as err =>\n  err := 1\n",
            "def f(x: int) -> int = x\nf := 1\nf(1)",
        ),
        ids=("let", "catch-binder", "function"),
    )
    def test_unqualified_assign_to_immutable_resolves_and_defers_to_typecheck(
        self, source: str
    ) -> None:
        """Scope resolves the target; only typechecking knows a slot's mutability."""
        resolved = parse_and_resolve(source)
        assert resolved.resolution

    def test_assign_to_pattern_slot_resolves_to_the_slot_binding(self) -> None:
        resolved = parse_and_resolve("let v = 1\ncase v of\n  | _ as n =>\n    n := 2\n")
        assignment = resolved.program.body.items[1].branches[0].body.items[0]
        assert isinstance(assignment, AssignStmt)
        assert resolved.resolution[assignment.node_id].kind is BinderKind.pattern_slot

    def test_assign_to_var_resolves(self) -> None:
        r = parse_and_resolve("var n = 0\nn := 1\nn")
        # Verify the assignment statement is in the resolution table.
        block = r.program.body
        assign_node = block.items[1]
        assert isinstance(assign_node, AssignStmt)
        ref = r.resolution[assign_node.node_id]
        assert ref.name == "n"
        assert ref.mutable is True


# ---------------------------------------------------------------------------
# Undefined name reads
# ---------------------------------------------------------------------------


class TestUndefinedRead:
    def test_undefined_in_assignment(self) -> None:
        err = reject_scope("let x = undeclared\nx")
        line, msg = diag(err)
        assert line == 1
        assert "undeclared" in msg

    def test_undefined_in_interpolation(self) -> None:
        err = reject_scope('let x = "Hi %{ghost}"\nx')
        line, msg = diag(err)
        assert line == 1
        assert "ghost" in msg

    def test_undefined_callee(self) -> None:
        err = reject_scope("no_such_func(1)")
        line, msg = diag(err)
        assert line == 1
        assert "no_such_func" in msg

    def test_raise_undefined_rejected(self) -> None:
        err = reject_scope("raise nope\n")
        assert "nope" in err.to_diagnostic().message

    def test_undefined_dollar_suffixed_call_gets_a_spacing_hint(self) -> None:
        """`exec$ date` lexes as one NAME; the undefined-name error hints `exec $ …`."""
        err = reject_scope("exec$ date")
        line, msg = diag(err)
        assert line == 1
        assert "exec $" in msg

    def test_undefined_name_without_dollar_suffix_gets_no_hint(self) -> None:
        err = reject_scope("no_such_func(1)")
        _, msg = diag(err)
        assert "$ …" not in msg


# ---------------------------------------------------------------------------
# Reserved names: built-in call names cannot be bound
# ---------------------------------------------------------------------------


class TestReservedNames:
    def test_reserve_print_let(self) -> None:
        err = reject_scope('let print = "x"\nprint')
        line, msg = diag(err)
        assert line == 1
        assert "print" in msg

    def test_reserve_render_let(self) -> None:
        err = reject_scope('let render = "x"\nrender')
        line, msg = diag(err)
        assert line == 1
        assert "render" in msg

    def test_reserve_ask_let(self) -> None:
        err = reject_scope('let ask = "not allowed"\nask')
        line, msg = diag(err)
        assert line == 1
        assert "ask" in msg

    def test_reserve_exec_var(self) -> None:
        err = reject_scope('var exec = "not allowed"\nexec')
        line, msg = diag(err)
        assert line == 1
        assert "exec" in msg

    def test_reserve_ask_def(self) -> None:
        err = reject_scope("def ask() -> int = 1\nask()")
        _, msg = diag(err)
        assert "ask" in msg

    def test_reserve_exec_def(self) -> None:
        err = reject_scope("def exec() -> int = 1\nexec()")
        _, msg = diag(err)
        assert "exec" in msg

    def test_reserve_print_def(self) -> None:
        err = reject_scope("def print() -> int = 1\nprint()")
        _, msg = diag(err)
        assert "print" in msg

    def test_reserve_copy_def_in_inline_entry(self) -> None:
        """An inline ``-c`` entry has no module identity of its own, so a
        built-in spelling stays reserved in its bare namespace."""
        err = reject_scope("def copy() -> int = 1\ncopy()")
        _, msg = diag(err)
        assert "copy" in msg

    def test_reserve_print_def_still_rejected_beside_an_unrelated_type(self) -> None:
        err = reject_scope("record Point\n  x: int\ndef print() -> int = 1\n()")
        _, msg = diag(err)
        assert "print" in msg

    @pytest.mark.parametrize(
        "source",
        (
            "record print\nprint",
            "exception exec\nexec",
            "record Box\ntype render = Box\nrender",
        ),
    )
    def test_reserved_constructor_rejected_in_inline_entry(self, source: str) -> None:
        err = reject_scope(source)
        line, _ = diag(err)
        assert line in (1, 2)

    def test_reserved_enum_member_stays_qualified_and_bare_means_the_builtin(self) -> None:
        resolved = parse_and_resolve(
            'enum Mode\n  | exec\n  | Other\nlet m = Mode::exec\nexec "x"\n'
        )
        call = resolved.program.body.items[-1]
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef)
        assert resolved.resolution[call.callee.node_id].is_builtin

    def test_reserved_constructor_in_scope_is_qualified_and_bare_means_the_builtin(self) -> None:
        resolved = parse_and_resolve(
            'scope S\n  record print\n  def f() -> unit = print("x")\nend S\n\nS::f()'
        )
        assert BuiltinKind.PRINT in resolved.builtin_calls.values()

    def test_reserved_type_alias_without_constructor_is_accepted(self) -> None:
        parse_and_resolve("type print = int\n()")

    def test_reserve_ask_param(self) -> None:
        err = reject_scope("def f(ask: int) -> int = 1\nf(1)")
        _, msg = diag(err)
        assert "ask" in msg

    def test_reserve_exec_param(self) -> None:
        err = reject_scope("def f(exec: int) -> int = 1\nf(1)")
        _, msg = diag(err)
        assert "exec" in msg

    def test_reserve_print_param(self) -> None:
        err = reject_scope("def f(print: int) -> int = 1\nf(1)")
        _, msg = diag(err)
        assert "print" in msg

    def test_reserve_ask_catch_binder(self) -> None:
        err = reject_scope("try\n  ()\ncatch _ as ask =>\n  ()\n")
        _, msg = diag(err)
        assert "ask" in msg

    def test_reserve_exec_catch_binder(self) -> None:
        err = reject_scope("try\n  ()\ncatch _ as exec =>\n  ()\n")
        _, msg = diag(err)
        assert "exec" in msg

    def test_top_level_bare_ask_is_not_a_binder(self) -> None:
        source = "let x = 1\ncase x of\n  | ask => ()"
        assert rejection(source) == (NoVisibleConstructorError, "ask")

    @pytest.mark.parametrize("name", ["ask", "exec", "print"])
    def test_bare_builtin_varref_resolves_as_a_value(self, name: str) -> None:
        resolved = parse_and_resolve(f"let f = {name}")
        declaration = resolved.program.body.items[0]
        assert isinstance(declaration, LetDecl)
        assert isinstance(declaration.value, VarRef)
        assert resolved.resolution[declaration.value.node_id].is_builtin


# ---------------------------------------------------------------------------
# Builtin-var declaration placement
# ---------------------------------------------------------------------------


class TestBuiltinVarPlacement:
    def test_entry_module_declaration_rejected(self) -> None:
        err = reject_scope("builtin var strict-json: bool\n()")
        line, message = diag(err)
        assert "std/config" in message
        assert line == 1

    def test_entry_module_scoped_declaration_still_rejected(self) -> None:
        """The region relaxation lifts only the scope-path clause; the module
        restriction stands, so a scoped ``builtin var`` outside ``std/config``
        is rejected the same way as a root one."""
        err = reject_scope("scope Region\n  builtin var strict-json: bool\nend Region\n\n()")
        line, message = diag(err)
        assert "std/config" in message
        assert line == 2

    def test_scoped_declaration_inside_a_function_body_still_rejected(self) -> None:
        err = reject_scope('def f() -> text =\n  builtin var runner: text\n  "x"\nf()')
        line, message = diag(err)
        assert "runner" in message, "the diagnostic names the misplaced declaration"
        assert line == 2


# ---------------------------------------------------------------------------
# Scoped `builtin` declarations (def/record/enum/exception): member,
# duplicate, and visibility rules, same as every other scoped declaration.
# ---------------------------------------------------------------------------


class TestScopedBuiltinDeclarations:
    def test_builtin_def_bare_visible_inside_its_own_region(self) -> None:
        resolved = parse_and_resolve(
            "scope Host\n  builtin def native() -> int\n"
            "  def read() -> int = native()\nend Host\n\nHost::read()"
        )
        assert _ref(resolved, "native").kind is BinderKind.function_binding
        assert _ref(resolved, "native").scope_path == ("Host",)

    def test_builtin_def_exact_path_reference_from_outside(self) -> None:
        resolved = parse_and_resolve(
            "scope Host\n  builtin def native() -> int\nend Host\n\nHost::native()"
        )
        ref = resolved.resolution[
            next(
                item.callee.node_id
                for item in (resolved.program.body.items[1],)
                if isinstance(item, Call)
            )
        ]
        assert ref.scope_path == ("Host",)

    def test_builtin_def_visible_after_use(self) -> None:
        resolved = parse_and_resolve(
            "use Host::*\n\nscope Host\n  builtin def native() -> int\nend Host\n\nnative()"
        )
        call = resolved.program.body.items[2]
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef)
        assert resolved.resolution[call.callee.node_id].scope_path == ("Host",)

    @pytest.mark.parametrize(
        ("source", "name"),
        (
            (
                "scope A\n  builtin def print[T](@arg-pos value: T) -> unit\n"
                "  builtin def print[T](@arg-pos value: T) -> unit\nend A\n\n()",
                "print",
            ),
            (
                "scope A\n"
                "  builtin\n"
                "  record ShellResult\n"
                "    x: int\n"
                "  let ShellResult = 1\n"
                "end A\n"
                "\n"
                "()",
                "ShellResult",
            ),
            (
                "scope A\n  builtin\n  record ShellResult\n    x: int\n"
                "  builtin\n  record ShellResult\n    y: int\nend A\n\n()",
                "ShellResult",
            ),
            (
                "scope A\n  builtin\n  enum SessionTransport =\n    | Cli\n"
                "  builtin\n  enum SessionTransport =\n    | Cli\nend A\n\n()",
                "SessionTransport",
            ),
            (
                "scope A\n  builtin exception RangeError extends Exception\n"
                "  builtin exception RangeError extends Exception\nend A\n\n()",
                "RangeError",
            ),
        ),
        ids=(
            "def-vs-def",
            "record-vs-let",
            "record-vs-record",
            "enum-vs-enum",
            "exception-vs-exception",
        ),
    )
    def test_duplicate_at_the_same_path_is_rejected(self, source: str, name: str) -> None:
        err = reject_scope(source)
        message = err.to_diagnostic().message
        assert name in message


class TestScopedBuiltinUsedAsValue:
    """Scoped runtime builtins remain ordinary values through every route."""

    @pytest.mark.parametrize("reference", ["H::render", "H::render::[json]"])
    def test_qualified_reference_resolves_as_a_value(self, reference: str) -> None:
        resolved = parse_and_resolve_file(
            "scope H\n"
            "  builtin def render[T](@arg-pos value: T) -> text\n"
            "end H\n"
            "\n"
            f"let f: json -> text = {reference}\n"
        )
        assert resolved.resolution

    def test_bare_reference_inside_its_own_region_resolves_as_a_value(self) -> None:
        resolved = parse_and_resolve_file(
            "scope H\n"
            "  builtin def render[T](@arg-pos value: T) -> text\n"
            "  let f: json -> text = render\n"
            "end H\n"
        )
        assert resolved.resolution

    def test_qualified_call_to_a_scoped_builtin_def_is_unaffected(self) -> None:
        """Direct calls retain their ordinary builtin classification."""
        resolved = parse_and_resolve(
            "scope H\n  builtin def render[T](@arg-pos value: T) -> text\nend H\n\n"
            'print(H::render("1"))'
        )
        call_item = resolved.program.body.items[1]
        assert isinstance(call_item, Call)


class TestQualifiedMembersSharingBuiltinNames:
    """A qualified member may share a bare builtin name without shadowing it."""

    def test_qualified_scope_member_named_after_a_builtin_is_accepted(self) -> None:
        resolved = parse_and_resolve(
            "scope Codec\n  def render(value: int) -> int = value\nend Codec\n\nCodec::render(1)"
        )

        qualified = find_varref(resolved.program, "render")
        assert qualified.qualifier is not None
        assert [segment.name for segment in qualified.qualifier.segments] == ["Codec"]
        assert qualified.qualifier.member == "render"
        # The qualified route reaches the scope's own declaration rather than
        # the builtin that shares the name.
        binding = _ref(resolved, "render")
        assert binding.scope_path == ("Codec",)
        assert binding.is_builtin is False

    def test_opened_member_does_not_intercept_the_bare_builtin(self) -> None:
        resolved = parse_and_resolve(
            "use Codec::*\n\nscope Codec\n  def render(value: int) -> int = value\nend Codec\n"
            "\n"
            "let value = render(1)\nCodec::render(1)"
        )

        bare = find_varref(resolved.program, "render", occurrence=0)
        assert bare.qualifier is None
        assert BuiltinKind.RENDER in resolved.builtin_calls.values()


# ---------------------------------------------------------------------------
# Built-in call classification (builtin_calls side table)
# ---------------------------------------------------------------------------


class TestBuiltinCallClassification:
    def test_print_call_classified(self) -> None:
        r = parse_and_resolve("let x = 1\nprint x")
        # find the Call node in the block
        call_item = r.program.body.items[1]
        assert isinstance(call_item, Call)
        assert r.builtin_calls[call_item.node_id] == BuiltinKind.PRINT

    def test_render_call_classified(self) -> None:
        r = parse_and_resolve("let x = render 1\nx")
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        assert r.builtin_calls[let_node.value.node_id] == BuiltinKind.RENDER

    def test_exec_call_classified(self) -> None:
        r = parse_and_resolve('let x = exec "ls"\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        assert r.builtin_calls[let_node.value.node_id] == BuiltinKind.EXEC

    def test_ask_call_classified(self) -> None:
        r = parse_and_resolve('let x = ask "Q"\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        assert r.builtin_calls[let_node.value.node_id] == BuiltinKind.ASK

    def test_ask_request_with_type_arg_classified(self) -> None:
        r = parse_and_resolve('let x = ask-request::[text]("Q")\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        assert len(let_node.value.type_args) == 1
        assert r.builtin_calls[let_node.value.node_id] == BuiltinKind.ASK_REQUEST

    def test_ask_request_without_type_arg_classified(self) -> None:
        r = parse_and_resolve('let x = ask-request("Q")\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        assert let_node.value.type_args == ()
        assert r.builtin_calls[let_node.value.node_id] == BuiltinKind.ASK_REQUEST

    def test_ask_request_callee_resolves_to_its_builtin_declaration(self) -> None:
        """A bare ``ask-request`` callee resolves like any other reference —
        to std/prelude's own ``builtin def`` — before the call is classified."""
        r = parse_and_resolve('let x = ask-request("Q")\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        call = let_node.value
        assert isinstance(call, Call)
        callee = call.callee
        assert isinstance(callee, VarRef)
        assert callee.node_id in r.resolution
        assert r.resolution[callee.node_id].kind is BinderKind.function_binding
        assert r.resolution[callee.node_id].name == "ask-request"

    def test_ask_request_resolves_as_value(self) -> None:
        resolved = parse_and_resolve("let x = ask-request\nx")
        declaration = resolved.program.body.items[0]
        assert isinstance(declaration, LetDecl)
        assert isinstance(declaration.value, VarRef)
        assert resolved.resolution[declaration.value.node_id].is_builtin

    @pytest.mark.parametrize(
        "source",
        (
            "let query = Agent::ask\nquery",
            "import std/agent::{Agent::ask as query}\nlet value = query\nvalue",
        ),
        ids=("qualified", "import-alias"),
    )
    def test_qualified_builtin_method_resolves_as_a_value(self, source: str) -> None:
        resolved = parse_and_resolve(source)
        declaration = next(
            item for item in resolved.program.body.items if isinstance(item, LetDecl)
        )
        assert isinstance(declaration.value, VarRef)
        ref = resolved.resolution[declaration.value.node_id]
        assert ref.is_builtin
        assert ref.is_method

    def test_user_def_call_not_classified(self) -> None:
        """A user-defined function call does NOT appear in builtin_calls."""
        r = parse_and_resolve("def f(x: int) -> int = x\nlet y = f(1)\ny")
        let_node = r.program.body.items[1]
        assert isinstance(let_node, LetDecl)
        assert isinstance(let_node.value, Call)
        # User call: not in builtin_calls
        assert let_node.value.node_id not in r.builtin_calls

    @pytest.mark.parametrize(
        ("method_name", "builtin_call", "builtin_kind"),
        (
            ("resource", 'resource("asset")', BuiltinKind.RESOURCE),
            ("resource-dir", "resource-dir()", BuiltinKind.RESOURCE_DIR),
        ),
    )
    def test_builtin_provenance_distinguishes_qualified_user_method(
        self, method_name: str, builtin_call: str, builtin_kind: BuiltinKind
    ) -> None:
        r = parse_and_resolve(
            "record P\n"
            f"def P::{method_name}(self) -> P = self\n"
            f"let builtin-value = {builtin_call}\n"
            f"let user-value = P::{method_name}(P())\n"
            "user-value"
        )
        method = r.program.body.items[1]
        builtin_let = r.program.body.items[2]
        user_let = r.program.body.items[3]
        assert isinstance(method, FuncDef)
        assert isinstance(builtin_let, LetDecl)
        assert isinstance(builtin_let.value, Call)
        assert isinstance(builtin_let.value.callee, VarRef)
        builtin_ref = r.resolution[builtin_let.value.callee.node_id]
        assert builtin_ref.is_builtin
        assert r.builtin_calls[builtin_let.value.node_id] is builtin_kind
        assert isinstance(user_let, LetDecl)
        assert isinstance(user_let.value, Call)
        assert isinstance(user_let.value.callee, VarRef)
        method_ref = r.resolution[user_let.value.callee.node_id]
        assert method_ref.decl_node_id == method.node_id
        assert method_ref.scope_path == ("P",)
        assert not method_ref.is_builtin
        assert user_let.value.node_id not in r.builtin_calls

    def test_lambda_call_not_classified(self) -> None:
        """Calling a lambda-bound name is not in builtin_calls."""
        r = parse_and_resolve("let f = fn(x: int) => x\nlet y = f(1)\ny")
        let_y = r.program.body.items[1]
        assert isinstance(let_y, LetDecl)
        assert isinstance(let_y.value, Call)
        assert let_y.value.node_id not in r.builtin_calls
        # The lambda binding was resolved
        call = let_y.value
        assert isinstance(call.callee, VarRef)
        assert call.callee.node_id in r.resolution
        assert r.resolution[call.callee.node_id].name == "f"

    def test_print_call_callee_resolves_to_its_builtin_declaration(self) -> None:
        """The callee VarRef of a built-in call resolves like any other
        reference — to std/prelude's own ``builtin def print`` — before the call
        is classified in ``builtin_calls``."""
        r = parse_and_resolve("let x = 1\nprint x")
        call_item = r.program.body.items[1]
        assert isinstance(call_item, Call)
        callee = call_item.callee
        assert isinstance(callee, VarRef)
        assert callee.node_id in r.resolution
        assert r.resolution[callee.node_id].kind is BinderKind.function_binding
        assert r.resolution[callee.node_id].name == "print"

    def test_print_positional_arg_resolved(self) -> None:
        """The argument to print IS resolved."""
        r = parse_and_resolve("let x = 1\nprint x")
        call_item = r.program.body.items[1]
        assert isinstance(call_item, Call)
        arg = call_item.args[0]
        assert isinstance(arg, VarRef)
        assert arg.node_id in r.resolution
        assert r.resolution[arg.node_id].name == "x"

    def test_scoped_builtin_def_bare_call_inside_its_region_classified(self) -> None:
        """A scoped ``builtin def print`` called bare, from within its own
        region, still dispatches to the host implementation."""
        r = parse_and_resolve(
            "scope Host\n  builtin def print[T](@arg-pos value: T) -> unit\n"
            "  def announce() -> unit = print(1)\nend Host\n\nHost::announce()"
        )
        region = r.program.body.items[0]
        assert isinstance(region, ScopeRegion)
        announce = next(
            item for item in region.items if isinstance(item, FuncDef) and item.name == "announce"
        )
        assert isinstance(announce.body, Call)
        assert r.builtin_calls[announce.body.node_id] == BuiltinKind.PRINT

    def test_scoped_builtin_def_qualified_call_classified(self) -> None:
        """A scoped ``builtin def print`` called through its full path still
        dispatches to the host implementation."""
        r = parse_and_resolve(
            "scope Host\n  builtin def print[T](@arg-pos value: T) -> unit\nend Host\n\n"
            "Host::print(1)"
        )
        call_item = r.program.body.items[1]
        assert isinstance(call_item, Call)
        assert r.builtin_calls[call_item.node_id] == BuiltinKind.PRINT

    def test_qualified_call_to_an_undeclared_reserved_name_is_a_scope_error(self) -> None:
        """Regression: a qualified call ending in a reserved name must resolve
        the qualifier for real, not fall through to host dispatch just
        because the tail name happens to be reserved."""
        with pytest.raises(AglScopeError):
            parse_and_resolve("scope Host\nend Host\n\nHost::print(1)")

    def test_two_scoped_builtin_defs_at_different_paths_both_classified(self) -> None:
        """Same-named builtin defs at different paths do not collide, and each
        still dispatches to the host implementation via its own path."""
        r = parse_and_resolve(
            "scope A\n  builtin def print[T](@arg-pos value: T) -> unit\nend A\n"
            "\n"
            "scope B\n  builtin def print[T](@arg-pos value: T) -> unit\nend B\n"
            "\n"
            "A::print(1)\nB::print(2)"
        )
        a_call, b_call = r.program.body.items[2], r.program.body.items[3]
        assert isinstance(a_call, Call)
        assert isinstance(b_call, Call)
        assert r.builtin_calls[a_call.node_id] == BuiltinKind.PRINT
        assert r.builtin_calls[b_call.node_id] == BuiltinKind.PRINT


class TestParseTryParseNonReservedClassification:
    """``parse``/``try-parse`` are classified only once resolved as a builtin
    def, never reserved in bare position — so a module's own ``parse`` (e.g.
    ``std/json``'s) is never hijacked."""

    def test_bare_parse_inside_a_module_declaring_its_own_resolves_locally(self) -> None:
        r = parse_and_resolve('def parse(value: text) -> text = value\nlet x = parse("hi")\nx')
        own_def = r.program.body.items[0]
        assert isinstance(own_def, FuncDef)
        let_node = r.program.body.items[1]
        assert isinstance(let_node, LetDecl)
        call = let_node.value
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef)
        ref = r.resolution[call.callee.node_id]
        assert ref.decl_node_id == own_def.node_id
        assert not ref.is_builtin
        assert call.node_id not in r.builtin_calls

    def test_use_std_json_bare_parse_is_ambiguous_with_prelude_not_silently_hijacked(
        self,
    ) -> None:
        """``use std/json::*`` puts json's own ``parse`` in bare scope alongside
        the prelude's ``std/value::parse``: a real ambiguity naming both, proof
        that json's declaration is genuinely visible rather than shadowed by a
        reserved bare-name override (which would resolve silently to
        ``std/value::parse`` with no ambiguity at all)."""
        err = reject_scope('import std/json\nuse std/json::*\nlet x = parse("{}")\nx')
        assert type(err) is AmbiguousQualificationError
        message = str(err)
        assert "std/json::parse" in message
        assert "std/value::parse" in message

    def test_qualified_json_parse_is_not_classified_as_value_parse(self) -> None:
        r = parse_and_resolve('import std/json\nlet x = json::parse("{}")\nx')
        let_node = next(item for item in r.program.body.items if isinstance(item, LetDecl))
        call = let_node.value
        assert isinstance(call, Call)
        assert call.node_id not in r.builtin_calls

    def test_qualified_value_parse_is_classified_as_parse(self) -> None:
        r = parse_and_resolve('import std/value\nlet x = value::parse::[int]("1")\nx')
        let_node = next(item for item in r.program.body.items if isinstance(item, LetDecl))
        call = let_node.value
        assert isinstance(call, Call)
        assert r.builtin_calls[call.node_id] == BuiltinKind.PARSE

    def test_bare_parse_with_no_local_declaration_resolves_to_std_value_parse(self) -> None:
        r = parse_and_resolve('let x = parse::[int]("1")\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        call = let_node.value
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef)
        assert r.resolution[call.callee.node_id].is_builtin
        assert r.builtin_calls[call.node_id] == BuiltinKind.PARSE

    def test_bare_try_parse_with_no_local_declaration_resolves_to_std_value_try_parse(
        self,
    ) -> None:
        r = parse_and_resolve('let x = try-parse::[int]("1")\nx')
        let_node = r.program.body.items[0]
        assert isinstance(let_node, LetDecl)
        call = let_node.value
        assert isinstance(call, Call)
        assert r.builtin_calls[call.node_id] == BuiltinKind.TRY_PARSE


# ---------------------------------------------------------------------------
# Uniform Call: named args resolved
# ---------------------------------------------------------------------------


class TestPlaceholderCallResolution:
    def test_positional_placeholder_args_resolve_without_diagnostics(self) -> None:
        r = parse_and_resolve("def f(x: int, y: int) -> int = x\nlet h = f(?1, ?2)\nh")
        assert _ref(r, "f").kind == BinderKind.function_binding
        assert _ref(r, "h").kind == BinderKind.let_binding

    def test_named_placeholder_args_resolve_without_diagnostics(self) -> None:
        r = parse_and_resolve("def f(x: int, y: int) -> int = x\nlet h = f(x = ?, y = ?)\nh")
        assert _ref(r, "f").kind == BinderKind.function_binding
        assert _ref(r, "h").kind == BinderKind.let_binding

    def test_nested_placeholder_calls_resolve_without_diagnostics(self) -> None:
        r = parse_and_resolve(
            "def f(x: int, y: int) -> int = x\ndef g(x: int) -> int = x\nlet h = f(g(?), ?)\nh"
        )
        assert _ref(r, "f").kind == BinderKind.function_binding
        assert _ref(r, "g").kind == BinderKind.function_binding
        assert _ref(r, "h").kind == BinderKind.let_binding

    def test_non_placeholder_args_still_resolve(self) -> None:
        r = parse_and_resolve("def f(x: int, y: int) -> int = x\nlet x = 1\nlet h = f(?, x)\nh")
        assert _ref(r, "f").kind == BinderKind.function_binding
        assert _ref(r, "x", occurrence=1).kind == BinderKind.let_binding


class TestCallResolution:
    def test_user_call_positional_args_resolved(self) -> None:
        r = parse_and_resolve(
            "def add(a: int, b: int) -> int = a\nlet x = 1\nlet y = 2\nlet z = add(x, y)\nz"
        )
        let_z = r.program.body.items[3]
        assert isinstance(let_z, LetDecl)
        call = let_z.value
        assert isinstance(call, Call)
        for arg in call.args:
            assert isinstance(arg, VarRef)
            assert arg.node_id in r.resolution


# ---------------------------------------------------------------------------
# Top-level def: mutual recursion + forward references
# ---------------------------------------------------------------------------


class TestFuncDefMutualRecursion:
    def test_def_at_root_accepted(self) -> None:
        r = parse_and_resolve("def f(n: int) -> int = n\nf(1)")
        assert _ref(r, "f").kind == BinderKind.function_binding

    def test_def_self_recursion(self) -> None:
        r = parse_and_resolve(
            "def fact(n: int) -> int = if n <= 1 => 1 | else => n * fact(n - 1)\nfact(5)"
        )
        assert _ref(r, "fact").kind == BinderKind.function_binding

    def test_def_mutual_recursion(self) -> None:
        """Two top-level defs can reference each other."""
        r = parse_and_resolve(
            "def even(n: int) -> bool = if n == 0 => true | else => odd(n - 1)\n"
            "def odd(n: int) -> bool = if n == 0 => false | else => even(n - 1)\n"
            "even(4)"
        )
        assert _ref(r, "even").kind == BinderKind.function_binding
        assert _ref(r, "odd").kind == BinderKind.function_binding

    def test_def_forward_reference(self) -> None:
        """A def can call another def declared AFTER it (pre-pass collects all)."""
        r = parse_and_resolve(
            "def caller(n: int) -> int = callee(n)\ndef callee(n: int) -> int = n\ncaller(1)"
        )
        assert _ref(r, "caller").kind == BinderKind.function_binding

    def test_def_body_sees_param(self) -> None:
        """Param names are in scope inside the body."""
        r = parse_and_resolve("def f(x: int) -> int = x\nf(1)")
        assert _ref(r, "x").kind == BinderKind.param_binding

    def test_def_params_not_visible_outside(self) -> None:
        """Param names are not visible outside the function body."""
        err = reject_scope("def f(x: int) -> int = x\nx\nf(1)")
        _, msg = diag(err)
        assert "x" in msg

    def test_def_nested_in_block_rejected(self) -> None:
        """A def nested inside a block (e.g. if branch) is rejected."""
        source = "if true =>\n  def f(x: int) -> int = x\n| else =>\n  ()\n"
        assert rejection(source) == (AglScopeError, "def f(x: int) -> int = x")

    def test_def_directly_in_function_body_rejected(self) -> None:
        source = "def outer() -> int =\n  def helper() -> int = 1\n  helper()\nouter()"
        assert rejection(source) == (AglScopeError, "def helper() -> int = 1")

    def test_def_duplicate_name_rejected(self) -> None:
        err = reject_scope("def f(x: int) -> int = x\ndef f(y: int) -> int = y\nf(1)")
        _, msg = diag(err)
        assert "f" in msg

    def test_def_name_in_resolution_table(self) -> None:
        """The function name VarRef in a call is resolved to the function binding."""
        r = parse_and_resolve("def f(x: int) -> int = x\nlet y = f(1)\ny")
        let_y = r.program.body.items[1]
        assert isinstance(let_y, LetDecl)
        call = let_y.value
        assert isinstance(call, Call)
        callee = call.callee
        assert isinstance(callee, VarRef)
        assert callee.node_id in r.resolution
        ref = r.resolution[callee.node_id]
        assert ref.name == "f"
        assert ref.kind == BinderKind.function_binding

    def test_def_param_default_resolved_in_enclosing_scope(self) -> None:
        """Defaults can still read unshadowed bindings from the definition scope."""
        r = parse_and_resolve_repl("let base = 10\ndef f(x: int = base) -> int = x\nf()")
        assert _ref(r, "base").kind == BinderKind.let_binding

    def test_def_param_default_sees_earlier_parameter(self) -> None:
        r = parse_and_resolve("def f(x: int = 7, y: int = x) -> int = y\nf()")
        assert _ref(r, "x").kind == BinderKind.param_binding

    @pytest.mark.parametrize(
        "source",
        [
            "def f(x: int = x) -> int = x\nf()",
            "def f(x: int = y, y: int = 7) -> int = x\nf()",
        ],
    )
    def test_def_default_cannot_see_own_or_later_parameter(self, source: str) -> None:
        reject_scope(source)

    def test_return_allowed_in_def_body(self) -> None:
        parse_and_resolve("def f(x: int) -> int =\n  return x\nf(1)")

    def test_return_rejected_in_def_parameter_default(self) -> None:
        assert rejection("def f(x: int = (return 1)) -> int = x\nf()") == (
            AglScopeError,
            "return 1",
        )

    def test_def_param_duplicate_rejected(self) -> None:
        err = reject_scope("def f(x: int, x: int) -> int = x\nf(1, 2)")
        _, msg = diag(err)
        assert "x" in msg


# ---------------------------------------------------------------------------
# Lambda scoping: non-self-recursive
# ---------------------------------------------------------------------------


class TestMethodReceiverClassification:
    @pytest.mark.parametrize(
        ("declaration", "owner"),
        (
            ("record RecordOwner", "RecordOwner"),
            ("enum EnumOwner = value", "EnumOwner"),
            ("exception ExceptionOwner", "ExceptionOwner"),
        ),
    )
    def test_receiver_in_each_nominal_type_scope_is_a_method(
        self, declaration: str, owner: str
    ) -> None:
        resolved = parse_and_resolve(f"{declaration}\ndef {owner}::identity(self) -> int = 1\n()")

        assert resolved.method_declarations == {
            (ENTRY_ID, (owner,), "identity"): ReceiverOwner(ENTRY_ID, (owner,)),
        }

    def test_receiver_in_a_trait_scope_is_a_derived_method(self) -> None:
        resolved = parse_and_resolve(
            'trait Show[A]\n  def show(x: A) -> text\ndef Show::shout(self) -> text = ""\n()'
        )

        assert resolved.method_declarations == {
            (ENTRY_ID, ("Show",), "shout"): ReceiverOwner(ENTRY_ID, ("Show",), trait=True),
        }

    def test_a_derived_method_names_self_but_an_ordinary_function_does_not(self) -> None:
        trait = "trait Show[A]\n  def show(x: A) -> text\n"

        parse_and_resolve(trait + "def Show::copy(self) -> Self = self\n()")
        with pytest.raises(AglTypeError) as raised:
            parse_and_resolve(trait + "def Show::copy(x: int) -> Self = x\n()")
        assert raised.value.span is not None
        assert span_text(trait + "def Show::copy(x: int) -> Self = x", raised.value.span) == "Self"

    def test_a_derived_method_constraint_may_mention_self(self) -> None:
        resolved = parse_and_resolve(
            "trait Show[A]\n  def show(x: A) -> text\n"
            "trait Other[A]\n  def other(x: A) -> text\n"
            'def Show::both{Other[Self]}(self) -> text = ""\n()'
        )

        assert (ENTRY_ID, ("Show",), "both") in resolved.method_declarations

    def test_self_without_a_type_scope_is_still_an_error(self) -> None:
        reject_scope("def f(self) -> int = 1\n()")

    def test_inline_member_type_scope_allows_methods(self) -> None:
        resolved = parse_and_resolve(
            "enum Tree = Leaf | Node(value: int)\ndef Tree::Node::identity(self) -> int = 1\n()"
        )

        assert resolved.method_declarations == {
            (ENTRY_ID, ("Tree", "Node"), "identity"): ReceiverOwner(ENTRY_ID, ("Tree", "Node")),
        }

    def test_method_named_after_a_builtin_call_is_exempt_from_the_reserved_name_rule(
        self,
    ) -> None:
        resolved = parse_and_resolve(
            "record Point\n  x: int\ndef Point::print(self) -> int = self.x\n()"
        )

        assert resolved.method_declarations == {
            (ENTRY_ID, ("Point",), "print"): ReceiverOwner(ENTRY_ID, ("Point",)),
        }

    def test_shorthand_and_region_methods_have_identical_classification(self) -> None:
        resolved = parse_and_resolve(
            "record Point\n"
            "def Point::shorthand(self) -> int = 1\n"
            "\n"
            "scope Point\n"
            "  def region(self) -> int = 2\n"
            "end Point\n"
            "\n"
            "()"
        )

        assert resolved.method_declarations == {
            (ENTRY_ID, ("Point",), "shorthand"): ReceiverOwner(ENTRY_ID, ("Point",)),
            (ENTRY_ID, ("Point",), "region"): ReceiverOwner(ENTRY_ID, ("Point",)),
        }

    @pytest.mark.parametrize(
        "source",
        (
            "builtin def Point::builtin-host(self) -> int",
            "extern def Point::extern_host(self) -> int",
        ),
        ids=("builtin", "extern"),
    )
    def test_bodyless_method_forms_are_classified(self, source: str, tmp_path: Path) -> None:
        # `extern def` is only accepted for an entry with a real backing file that
        # has a companion `.py` sibling; `builtin def` needs no such file, so only
        # the extern case needs a real tmp_path origin.
        origin_path = tmp_path / "program.agl"
        if "extern" in source:
            origin_path.with_suffix(".py").write_text("")
        resolved = parse_and_resolve(f"record Point\n{source}\n()", origin_path=origin_path)
        name = "builtin-host" if "builtin" in source else "extern_host"

        assert resolved.method_declarations == {
            (ENTRY_ID, ("Point",), name): ReceiverOwner(ENTRY_ID, ("Point",)),
        }

    @pytest.mark.parametrize(
        ("source", "later"),
        (
            ("type Count = int -> int\ndef Count::value(self) -> int = 1", "Count"),
            (
                "def Count::value(self) -> int = 1\ntype Count = int -> int",
                "type Count = int -> int",
            ),
            ("record Target\ntype Alias = Target\ndef Alias::value(self) -> int = 1", "Alias"),
            (
                "def Alias::value(self) -> int = 1\ntype Alias = Target\nrecord Target",
                "type Alias = Target",
            ),
            (
                "record Target\ntype Via = Target\ntype Alias = Via\n"
                "def Alias::value(self) -> int = 1",
                "Alias",
            ),
        ),
        ids=("structural-above", "structural-below", "above", "below", "chain"),
    )
    def test_a_method_beneath_an_own_alias_is_rejected_where_the_pair_completes(
        self, source: str, later: str
    ) -> None:
        err = reject_scope(source)

        assert type(err) is AglScopeError
        assert err.span is not None
        start = source.rindex(later)
        assert (err.span.start_offset, err.span.end_offset) == (start, start + len(later))

    def test_receiver_is_bound_in_method_body_and_nested_lambda(self) -> None:
        resolved = parse_and_resolve(
            "record Point\n"
            "def Point::identity(self) -> Point =\n"
            "  let delayed = fn() => self\n"
            "  delayed()\n"
            "()"
        )

        assert _ref(resolved, "self").kind is BinderKind.param_binding

    def test_unannotated_receiver_outside_a_type_scope_has_dedicated_diagnostic(self) -> None:
        err = reject_scope("def helper(self) -> int = 1")

        _, message = diag(err)
        assert "self" in message

    @pytest.mark.parametrize(
        "receiver",
        ("self", "self: Point"),
        ids=("bare", "annotated"),
    )
    def test_receiver_with_a_default_is_rejected(self, receiver: str) -> None:
        source = (
            f"record Point\n  x: int\ndef Point::bad({receiver} = Point(x = 1)) -> Point = self"
        )

        assert rejection(source) == (AglScopeError, f"{receiver} = Point(x = 1)")

    def test_annotated_self_outside_a_type_scope_is_an_ordinary_parameter(self) -> None:
        resolved = parse_and_resolve("def helper(self: int) -> int = self\nhelper(1)")

        assert resolved.method_declarations == {}
        assert _ref(resolved, "self").kind is BinderKind.param_binding

    def test_unannotated_self_in_a_lambda_is_an_ordinary_parameter(self) -> None:
        resolved = parse_and_resolve("let helper: int -> int = fn(self) -> int => self")

        assert _ref(resolved, "self").kind is BinderKind.param_binding


class TestLambdaScoping:
    def test_lambda_param_visible_in_body(self) -> None:
        r = parse_and_resolve("let f = fn(x: int) => x\nf(1)")
        assert _ref(r, "x").kind == BinderKind.param_binding

    def test_lambda_non_recursive(self) -> None:
        """Lambda body does NOT see the let-binding (f is not in scope in its RHS)."""
        err = reject_scope("let f = fn(x: int) => f(x)\nf(1)")
        _, msg = diag(err)
        assert "f" in msg

    def test_lambda_param_not_visible_outside(self) -> None:
        err = reject_scope("let f = fn(x: int) => x\nx\nf(1)")
        _, msg = diag(err)
        assert "x" in msg

    def test_lambda_captures_outer(self) -> None:
        """Lambda body can reference outer-scope bindings."""
        r = parse_and_resolve("let base = 10\nlet f = fn(x: int) => x + base\nf(1)")
        assert _ref(r, "base").kind == BinderKind.let_binding

    def test_lambda_param_reserved_rejected(self) -> None:
        err = reject_scope("let f = fn(print: int) => print\nf(1)")
        _, msg = diag(err)
        assert "print" in msg

    def test_lambda_call_is_not_builtin(self) -> None:
        """Calling a lambda via a variable does not produce a builtin_calls entry."""
        r = parse_and_resolve("let f = fn(x: int) => x\nlet y = f(1)\ny")
        let_y = r.program.body.items[1]
        assert isinstance(let_y, LetDecl)
        call = let_y.value
        assert isinstance(call, Call)
        assert call.node_id not in r.builtin_calls

    def test_return_allowed_in_lambda_body(self) -> None:
        parse_and_resolve("let f = fn(x: int) => return x\nf(1)")

    def test_return_rejected_at_top_level(self) -> None:
        with pytest.raises(AglScopeError) as exc_info:
            parse_and_resolve_repl("return 1")
        assert exc_info.value.span is not None
        assert span_text("return 1", exc_info.value.span) == "return 1"


# ---------------------------------------------------------------------------
# Do body/until scoping
# ---------------------------------------------------------------------------


class TestDoScoping:
    def test_do_body_binding_visible_in_until(self) -> None:
        """A binding defined in the do body is visible in the until condition."""
        r = parse_and_resolve("var n = 0\ndo[2]\n  let probe = n\n  n := probe\nuntil n >= 1\nn")
        ref = _ref(r, "n")
        assert ref.kind == BinderKind.var_binding
        assert ref.mutable

    def test_do_body_binding_not_visible_after_loop(self) -> None:
        """A binding from the do body is not visible after the loop."""
        err = reject_scope("do[2]\n  let inner = 1\nuntil true\ninner\n")
        line, msg = diag(err)
        assert line == 4
        assert "inner" in msg

    def test_do_inline_body_resolved(self) -> None:
        """Inline (non-block) do body is also resolved."""
        r = parse_and_resolve("var n = 0\ndo[2] n := 1 until n >= 1\nn")
        ref = _ref(r, "n")
        assert ref.kind == BinderKind.var_binding
        assert ref.mutable


# ---------------------------------------------------------------------------
# If expression scoping
# ---------------------------------------------------------------------------


class TestIfScoping:
    def test_if_condition_resolved(self) -> None:
        r = parse_and_resolve("let x = true\nif x => 1 | else => 2\n")
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_if_branch_body_local(self) -> None:
        r = parse_and_resolve("let x = 1\nif true =>\n  let y = x\n  y\n| else =>\n  x\n")
        assert _ref(r, "y").kind == BinderKind.let_binding

    def test_if_inner_not_visible_outside(self) -> None:
        err = reject_scope("if true =>\n  let inner = 1\n| else =>\n  ()\ninner\n")
        line, msg = diag(err)
        assert line == 5
        assert "inner" in msg

    def test_if_no_else_accepted(self) -> None:
        r = parse_and_resolve("let x = 1\nif x == 1 => print 1\n")
        assert _ref(r, "x").kind == BinderKind.let_binding


# ---------------------------------------------------------------------------
# Case expression scoping
# ---------------------------------------------------------------------------


class TestCaseScoping:
    def test_case_var_pattern_visible_in_body(self) -> None:
        r = parse_and_resolve("let x = 1\ncase x of\n  | _ as n => n\n")
        assert _ref(r, "n").kind == BinderKind.pattern_slot

    def test_case_pattern_not_visible_outside(self) -> None:
        err = reject_scope("let x = 1\ncase x of\n  | _ as n => n\nn\n")
        line, msg = diag(err)
        assert line == 4
        assert "n" in msg

    def test_case_wildcard_pattern(self) -> None:
        r = parse_and_resolve("let x = 1\ncase x of\n  | _ => 0\n")
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_case_constructor_pattern_with_field(self) -> None:
        resolved = parse_and_resolve(
            "record Fail\n  issues: int\nlet x = Fail(issues = 1)\n"
            "case x of | Fail(issues = issues) => issues"
        )
        issues_ref = find_varref(resolved.program, "issues")
        assert resolved.resolution[issues_ref.node_id].kind == BinderKind.pattern_slot


class TestIsTestScoping:
    def test_is_test_resolved(self) -> None:
        resolved = parse_and_resolve("enum Status\n  | Pass\nlet x: Status = Pass\nx is Pass")
        x_ref = find_varref(resolved.program, "x")
        assert resolved.resolution[x_ref.node_id].kind == BinderKind.let_binding


# ---------------------------------------------------------------------------
# Try/catch scoping
# ---------------------------------------------------------------------------


class TestTryScoping:
    def test_try_body_resolved(self) -> None:
        r = parse_and_resolve("try\n  let x = 1\n  x\ncatch _ =>\n  0\n")
        assert _ref(r, "x").kind == BinderKind.let_binding

    def test_catch_binder_visible_in_catch_body(self) -> None:
        r = parse_and_resolve("try\n  1\ncatch _ as err =>\n  err\n")
        assert _ref(r, "err").kind == BinderKind.catch_binder

    def test_catch_binder_not_visible_outside(self) -> None:
        err = reject_scope("try\n  1\ncatch _ as err =>\n  err\nerr\n")
        line, msg = diag(err)
        assert line == 5
        assert "err" in msg


# ---------------------------------------------------------------------------
# parent_scope seam (incremental REPL sessions)
# ---------------------------------------------------------------------------


class TestParentScopeSeam:
    def test_default_none_is_standalone(self) -> None:
        err = reject_scope("print x")
        assert "not defined" in diag(err)[1]

    def test_reference_resolves_into_parent(self) -> None:
        """A VarRef to a parent-scope binding resolves through the parent."""
        session = parse_and_resolve_repl("let x = 1\nx")
        entry = resolve_entry("print x", parent_scope=session.root_scope)
        # The print's arg VarRef resolved to the session's let binding.
        call_item = entry.program.body.items[0]
        assert isinstance(call_item, Call)
        arg = call_item.args[0]
        assert isinstance(arg, VarRef)
        ref = entry.resolution[arg.node_id]
        assert ref.name == "x"

    def test_redeclaring_parent_name_shadows_without_error(self) -> None:
        """Redeclaring a parent-visible name shadows without error."""
        session = parse_and_resolve("let x = 1\nx")
        entry = resolve_entry("let x = 2\nx", parent_scope=session.root_scope)
        let_stmt = entry.program.body.items[0]
        assert isinstance(let_stmt, LetDecl)
        assert "x" in entry.root_scope.bindings
        assert entry.root_scope.bindings["x"].decl_node_id == let_stmt.node_id

    def test_assign_to_parent_mutable_resolves(self) -> None:
        """``:=`` of a parent var binding resolves through the parent."""
        session = parse_and_resolve_repl("var n: int = 0\nn")
        entry = resolve_entry("n := 1", parent_scope=session.root_scope)
        assign_stmt = entry.program.body.items[0]
        assert isinstance(assign_stmt, AssignStmt)
        ref = entry.resolution[assign_stmt.node_id]
        assert ref.name == "n"
        assert ref.mutable is True

    def test_assign_to_parent_immutable_resolves_as_immutable(self) -> None:
        """``:=`` of a parent let binding resolves; typechecking rejects it."""
        session = parse_and_resolve_repl("let k = 1\nk")
        entry = resolve_entry("k := 2", parent_scope=session.root_scope)
        assign_stmt = entry.program.body.items[0]
        assert isinstance(assign_stmt, AssignStmt)
        ref = entry.resolution[assign_stmt.node_id]
        assert ref.name == "k"
        assert ref.mutable is False

    def test_ambient_nullary_variant_matches_beside_a_same_named_binder(
        self, tmp_path: Path
    ) -> None:
        """A prior entry's nullary variant still matches as a bare pattern, not a second binder."""
        session = ReplSession(cwd=tmp_path, default_stdlib=False)
        assert not session.open()
        assert session.eval_entry("enum Flag\n  | mark").ok

        result = session.eval_entry(
            "enum Packet\n"
            "  | packet(left: Flag, right: Flag)\n"
            "let item = packet(mark, mark)\n"
            "case item of | packet(mark, _ as mark) => 7"
        )

        assert result.value == IntValue(7)

    @pytest.mark.parametrize(
        ("candidate_source", "declaration", "name", "type_name", "value"),
        (
            pytest.param(
                "local",
                "enum Mark\n  | mark(value: int)",
                "mark",
                "Mark",
                "mark(1)",
                id="local-payload-variant",
            ),
            pytest.param(
                "local",
                "record Mark\n  value: int",
                "Mark",
                "Mark",
                "Mark(value = 1)",
                id="local-record",
            ),
            pytest.param(
                "prelude",
                "",
                "AgentCommand",
                "Agent",
                'AgentCommand(command = "x")',
                id="prelude-payload-variant",
            ),
            pytest.param(
                "prelude",
                "",
                "ShellResult",
                "ShellResult",
                "ShellResult",
                id="prelude-record",
            ),
            pytest.param(
                "ambient",
                "enum Mark\n  | mark(value: int)",
                "mark",
                "Mark",
                "mark(1)",
                id="ambient-payload-variant",
            ),
            pytest.param(
                "ambient",
                "record Mark\n  value: int",
                "Mark",
                "Mark",
                "Mark(value = 1)",
                id="ambient-record",
            ),
        ),
    )
    @pytest.mark.parametrize("bare_first", (True, False), ids=("bare-then-as", "as-then-bare"))
    def test_payload_and_record_candidates_reject_duplicate_pattern_binders_eagerly(
        self,
        candidate_source: str,
        declaration: str,
        name: str,
        type_name: str,
        value: str,
        bare_first: bool,
    ) -> None:
        """Only bare nullary enum variants defer this duplicate diagnosis."""
        patterns = f"{name}, _ as {name}" if bare_first else f"_ as {name}, {name}"
        entry_source = (
            f"enum Packet\n  | packet(left: {type_name}, right: {type_name})\n"
            f"let item = packet({value}, {value})\n"
            f"case item of | packet({patterns}) => {name}"
        )

        with pytest.raises(AglScopeError):
            if candidate_source == "ambient":
                prior = parse_and_resolve_repl(f"{declaration}\n{value}")
                resolve_entry(
                    entry_source,
                    parent_scope=prior.root_scope,
                    retained_type_owners=prior.type_owners,
                )
            else:
                parse_and_resolve(f"{declaration}\n{entry_source}")

    def test_retained_type_owners_resolve_prior_entry_ctor(self) -> None:
        """Constructor from a prior REPL entry resolves via its retained type owners."""
        # Simulate a prior entry that declared enum Review | Pass | Fail.
        prior = parse_and_resolve_repl("enum Review\n  | Pass\n  | Fail\nPass()")
        # New entry references Pass() with a parent scope that has the constructor binding.
        entry = resolve_entry(
            "Pass()",
            parent_scope=prior.root_scope,
            retained_type_owners=prior.type_owners,
        )
        call_node = entry.program.body.items[0]
        assert isinstance(call_node, Call)
        assert isinstance(call_node.callee, VarRef)
        assert call_node.callee.node_id in entry.constructor_refs

    def test_type_name_shadowed_by_param_resolves_as_field_access(self) -> None:
        """When a type name is shadowed by a function parameter, a field
        access on it resolves as an ordinary value field access (not qualified
        constructor access)."""
        # 'Box' is a type name AND a parameter name inside f.
        # Inside f, Box.x is a regular field access on the parameter, not a
        # qualified constructor reference.
        source = "record Box\n  x: int\ndef f(Box: Box) -> int = Box.x\nf(Box(x = 1))"
        entry = parse_and_resolve(source)
        fn_node = entry.program.body.items[1]
        assert isinstance(fn_node, FuncDef)
        fa_node = fn_node.body
        assert isinstance(fa_node, FieldAccess)
        # Field access on a parameter creates no constructor reference.
        assert fa_node.node_id not in entry.constructor_refs

    def test_retained_type_owners_resolve_qualified_prior_entry_ctor(self) -> None:
        """Qualified constructor from a prior REPL entry resolves via its retained type owners."""
        prior = parse_and_resolve_repl("enum Review\n  | Pass\n  | Fail\nPass()")
        entry = resolve_entry(
            "Review::Pass()",
            parent_scope=prior.root_scope,
            retained_type_owners=prior.type_owners,
            retained_scope_nodes=prior.scope_nodes,
        )
        call_node = entry.program.body.items[0]
        assert isinstance(call_node, Call)
        assert isinstance(call_node.callee, VarRef)
        assert call_node.callee.node_id in entry.constructor_refs


# ---------------------------------------------------------------------------
# Resolution side table: VarRef and AssignStmt
# ---------------------------------------------------------------------------


class TestResolutionSideTable:
    def test_varref_resolves_to_let(self) -> None:
        r = parse_and_resolve("let x = 1\nx")
        varref_item = r.program.body.items[1]
        assert isinstance(varref_item, VarRef)
        ref = r.resolution[varref_item.node_id]
        assert ref.name == "x"
        assert not ref.mutable

    def test_assign_resolves_to_var(self) -> None:
        r = parse_and_resolve("var n = 0\nn := 1\nn")
        assign_item = r.program.body.items[1]
        assert isinstance(assign_item, AssignStmt)
        ref = r.resolution[assign_item.node_id]
        assert ref.name == "n"
        assert ref.mutable

    def test_interp_varref_resolved(self) -> None:
        r = parse_and_resolve('let name: text = "x"\nlet q = "Hello %{name}"\nq')
        let_q = r.program.body.items[1]
        assert isinstance(let_q, LetDecl)
        tmpl = let_q.value
        assert isinstance(tmpl, Template)
        interp = next(s for s in tmpl.segments if isinstance(s, InterpSegment))
        assert isinstance(interp.expr, VarRef)
        ref = r.resolution[interp.expr.node_id]
        assert ref.name == "name"

    def test_function_binding_is_immutable(self) -> None:
        r = parse_and_resolve("def f(x: int) -> int = x\nlet y = f(1)\ny")
        call_callee = r.program.body.items[1]
        assert isinstance(call_callee, LetDecl)
        call = call_callee.value
        assert isinstance(call, Call)
        callee_ref = call.callee
        assert isinstance(callee_ref, VarRef)
        ref = r.resolution[callee_ref.node_id]
        assert ref.kind == BinderKind.function_binding
        assert not ref.mutable


# ---------------------------------------------------------------------------
# Expression operands, patterns and declaration placement
# ---------------------------------------------------------------------------


class TestExpressionScoping:
    def test_operands_resolve_to_their_bindings(self) -> None:
        r = parse_and_resolve(
            'let x = 1\nlet y = 2\nlet b = true\n[x + y, -x, x.f]\n{"a": y}\nnot b'
        )
        operands = (("x", 0), ("y", 0), ("x", 1), ("x", 2), ("y", 1), ("b", 0))
        assert {_ref(r, name, n).kind for name, n in operands} == {BinderKind.let_binding}

    def test_constructor_named_arguments_resolve(self) -> None:
        r = parse_and_resolve("record P\n  n: int\nlet n = 5\nP(n = n)")
        assert _ref(r, "n").kind is BinderKind.let_binding
        assert _ref(r, "P").kind is BinderKind.constructor_binding

    def test_pattern_binder_shadows_an_outer_let(self) -> None:
        r = parse_and_resolve("let v = 99\nlet x = 1\ncase x of | _ as v => v")
        assert _ref(r, "v").kind is BinderKind.pattern_slot

    def test_block_value_bindings_stay_inside_the_block(self) -> None:
        r = parse_and_resolve("let result =\n  let x = 1\n  x\nresult")
        assert (_ref(r, "x").kind, _ref(r, "result").kind) == (BinderKind.let_binding,) * 2
        assert rejection("let result =\n  let x = 1\n  x\nx") == (AglScopeError, "x")

    def test_as_pattern_binds_even_when_name_is_a_constructor(self) -> None:
        resolved = parse_and_resolve(
            "enum E\n  | A\nlet value = A()\ncase value of | A() as A => A"
        )
        program = resolved.program
        branch = program.body.items[-1].branches[0]
        assert isinstance(branch.pattern, AsPattern)
        bound_ref = find_varref(program, "A", -1)
        binding = resolved.resolution[bound_ref.node_id]
        assert binding.kind is BinderKind.pattern_slot
        assert binding.decl_node_id == branch.pattern.node_id

    def test_as_pattern_duplicate_with_inner_field_binder_is_rejected_in_scope(self) -> None:
        reject_scope(
            "enum E\n  | A(value: int)\nlet value = A(1)\n"
            "case value of | A(value = value as captured) as captured => captured | _ => 0"
        )

    def test_as_pattern_duplicate_chain_binder_is_rejected_in_scope(self) -> None:
        reject_scope("case 0 of | _ as captured as captured => captured")

    def test_duplicate_pattern_var_rejected(self) -> None:
        err = reject_scope(
            "record Pair\n  a: int\n  b: int\nlet x = Pair(a = 1, b = 2)\n"
            "case x of | Pair(a = dup, b = dup) => ()"
        )
        assert "dup" in err.to_diagnostic().message

    # --- Type declarations outside root rejected ---

    @pytest.mark.parametrize(
        ("source", "declaration"),
        (
            ("if true =>\n  record R\n    n: int\n| else =>\n  ()\n", "record R\n    n: int"),
            ("do[2]\n  enum E\n    | A\nuntil true\n", "enum E\n    | A"),
            ("try\n  type T = text\ncatch _ =>\n  ()\n", "type T = text"),
            (
                "if true =>\n  program def nested() = ()\n| else =>\n  ()\n",
                "program def nested() = ()",
            ),
            ("if true =>\n  infixl |> at 12\n| else =>\n  ()\n", "infixl |> at 12"),
            ("if true =>\n  import foo\n  ()\n()\n", "import foo"),
            ("if true =>\n  export foo\n  ()\n()\n", "export foo"),
        ),
        ids=("record", "enum", "type", "program", "infix", "import", "export"),
    )
    def test_root_declaration_in_a_nested_block_is_rejected(
        self, source: str, declaration: str
    ) -> None:
        assert rejection(source) == (AglScopeError, declaration)

    def test_multiple_program_definitions_are_allowed(self) -> None:
        parse_and_resolve("program def first() = ()\nprogram def second() = ()\n")

    def test_function_parameters_are_visible_only_in_the_body(self) -> None:
        r = parse_and_resolve("def g(x: int) -> int = x\ng(1)")
        assert _ref(r, "x").kind is BinderKind.param_binding
        assert _ref(r, "g").kind is BinderKind.function_binding
        assert rejection("def g(p: int) -> int = p\np") == (AglScopeError, "p")


# ---------------------------------------------------------------------------
# Root-level function declarations become function-kind root bindings
# ---------------------------------------------------------------------------


class TestDeclaredFunctions:
    def test_declared_functions_populated(self) -> None:
        r = parse_and_resolve("def f(x: int) -> int = x\ndef g(x: int) -> int = x\nf(1)")
        assert r.root_scope.bindings["f"].kind is BinderKind.function_binding
        assert r.root_scope.bindings["g"].kind is BinderKind.function_binding

    def test_declared_functions_empty_when_no_defs(self) -> None:
        r = parse_and_resolve_file("let x = 1")
        assert not any(
            ref.kind is BinderKind.function_binding for ref in r.root_scope.bindings.values()
        )


class TestLambdaDuplicateParam:
    def test_lambda_duplicate_param_rejected(self) -> None:
        source = "let f = fn(x: int, x: int) => x\nf(1, 2)"
        assert rejection(source) == (DuplicateDeclarationError, "x: int")


# ---------------------------------------------------------------------------
# Constructor value bindings (generics:  / scope pass)
# ---------------------------------------------------------------------------


class TestConstructorBindings:
    """Tests for constructor value bindings (case-neutral constructor names)."""

    # --- Record constructor resolves as value binding ---

    def test_record_constructor_resolves_as_value(self) -> None:
        """A record constructor (record name) resolves as a constructor_binding."""
        r = parse_and_resolve("record Box\n  value: int\nlet b = Box(value = 1)\nb\n")
        # The callee VarRef("Box") should be in constructor_refs
        # and the constructor candidate is for 'Box'
        assert "Box" in r.constructor_candidates
        candidates = r.constructor_candidates["Box"]
        assert len(candidates) == 1
        assert candidates[0].owner_name == "Box"
        assert candidates[0].owner_path == ()

    def test_record_constructor_lowercase_resolves(self) -> None:
        """Lowercase record names work identically (no capitalization rule)."""
        r = parse_and_resolve("record box\n  value: int\nlet b = box(value = 1)\nb\n")
        assert "box" in r.constructor_candidates
        assert r.constructor_candidates["box"][0].owner_name == "box"

    def test_enum_variant_resolves_as_value(self) -> None:
        """Enum variants resolve as constructor_bindings."""
        r = parse_and_resolve("enum Option\n  | none\n  | some\nnone\n")
        assert "none" in r.constructor_candidates
        assert "some" in r.constructor_candidates

    def test_nullary_variant_bare_ref_resolves(self) -> None:
        """A bare VarRef to a nullary enum variant resolves as a constructor."""
        r = parse_and_resolve("enum Option\n  | none\n  | some\nlet x = none\nx\n")
        # The VarRef("none") in the let should be in constructor_refs
        let_decl = r.program.body.items[1]
        assert isinstance(let_decl, LetDecl)
        vref = let_decl.value
        assert isinstance(vref, VarRef)
        assert vref.node_id in r.constructor_refs
        cref = r.constructor_refs[vref.node_id]
        assert (cref.owner_path, cref.owner_name) == (("Option",), "none")

    def test_payload_variant_callee_resolves(self) -> None:
        """A payload variant used as a call callee resolves as a constructor."""
        r = parse_and_resolve("enum Option\n  | none\n  | some\nlet x = some()\nx\n")
        let_decl = r.program.body.items[1]
        assert isinstance(let_decl, LetDecl)
        call = let_decl.value
        assert isinstance(call, Call)
        callee = call.callee
        assert isinstance(callee, VarRef)
        assert callee.node_id in r.constructor_refs
        assert r.constructor_refs[callee.node_id].owner_name == "some"

    def test_record_constructor_callee_resolves(self) -> None:
        """A record constructor used as a call callee resolves."""
        r = parse_and_resolve("record Box\n  value: int\nlet b = Box(value = 1)\nb\n")
        let_decl = r.program.body.items[1]
        assert isinstance(let_decl, LetDecl)
        call = let_decl.value
        assert isinstance(call, Call)
        callee = call.callee
        assert isinstance(callee, VarRef)
        assert callee.node_id in r.constructor_refs
        cref = r.constructor_refs[callee.node_id]
        assert (cref.owner_path, cref.owner_name) == ((), "Box")

    # --- Generic type_params on constructors ---

    def test_generic_record_constructor_has_type_params(self) -> None:
        """A generic record constructor carries its type_params in the ConstructorRef."""
        r = parse_and_resolve("record Box[T]\n  value: int\nlet b = Box(value = 1)\nb\n")
        assert r.constructor_candidates["Box"][0].type_params == ("T",)

    def test_generic_member_captures_only_referenced_type_params(self) -> None:
        r = parse_and_resolve("enum Option[T]\n  | none\n  | some(value: T)\nnone\n")
        assert r.constructor_candidates["none"][0].type_params == ()
        assert r.constructor_candidates["some"][0].type_params == ("T",)

    # --- Overload sets and ambiguity ---

    def test_unique_variant_resolves_unambiguously(self) -> None:
        """A unique variant name (one enum) resolves to a single constructor_ref."""
        r = parse_and_resolve("enum A\n  | foo\n  | bar\nenum B\n  | baz\nfoo\n")
        last_item = r.program.body.items[2]
        assert isinstance(last_item, VarRef)
        assert last_item.node_id in r.constructor_refs

    def test_overload_set_built_from_two_enums(self) -> None:
        """Two enums sharing a variant name form an overload set.

        The overload set exists even if we don't actually USE 'some'.
        """
        r = parse_and_resolve("enum A\n  | some\n  | none\nenum B\n  | some\n  | other\n()")
        owners = {c.owner_path for c in r.constructor_candidates["some"]}
        assert (len(r.constructor_candidates["some"]), owners) == (2, {("A",), ("B",)})

    def test_local_enum_member_shadows_an_automatic_prelude_constructor(self) -> None:
        resolved = parse_and_resolve(
            "enum Result\n  | Ok(value: int)\n  | Err(error: text)\nOk(value = 1)"
        )

        result = resolved.program.body.items[-1]
        assert isinstance(result, Call)
        assert resolved.constructor_refs[result.callee.node_id].owner_path == ("Result",)

    def test_ambiguous_bare_varref_raises(self) -> None:
        """Unqualified use of an ambiguous variant name raises an ambiguity error."""
        err = reject_scope("enum A\n  | some\nenum B\n  | some\nsome\n")
        msg = err.to_diagnostic().message
        assert "some" in msg
        # Both owners should be mentioned
        assert "A" in msg
        assert "B" in msg

    def test_ambiguous_call_raises(self) -> None:
        """Calling an ambiguous constructor name also raises ambiguity."""
        err = reject_scope("enum A\n  | some\nenum B\n  | some\nsome()\n")
        msg = err.to_diagnostic().message
        assert "A" in msg
        assert "B" in msg

    def test_ambiguous_mentions_qualification(self) -> None:
        """Ambiguity error carries both declared origins and a concrete repair spelling."""
        err = reject_scope("enum Option\n  | some\nenum Other\n  | some\nsome\n")
        assert isinstance(err, AmbiguousConstructorError)
        assert set(err.origins) == {
            DeclaredOrigin((ENTRY_ID, ("Option", "some"))),
            DeclaredOrigin((ENTRY_ID, ("Other", "some"))),
        }
        assert err.repair == "Option::some"

    # ---  regression: payload / type-args / context do NOT disambiguate ---

    def test_ambiguous_payload_variant_still_raises(self) -> None:
        """A payload does NOT disambiguate two enums sharing the same variant name.

         guarantees ambiguity is raised by the scope pass regardless of whether
        a matching payload is supplied.  Both candidate enums must be named in the
        error message.
        """
        err = reject_scope(
            "enum Option[T]\n"
            "  | none\n"
            "  | some(value: T)\n"
            "enum Other[T]\n"
            "  | nope\n"
            "  | some(value: T)\n"
            "some(value = 1)\n"
        )
        msg = err.to_diagnostic().message
        assert "Option" in msg
        assert "Other" in msg

    def test_ambiguous_explicit_type_args_still_raises(self) -> None:
        """Explicit type arguments do NOT disambiguate two enums sharing a variant name.

         guarantees that ``some::[int](value = 1)`` is still ambiguous when both
        ``Option`` and ``Other`` declare a ``some`` variant.  Both candidate enums
        must be named in the error message.
        """
        err = reject_scope(
            "enum Option[T]\n"
            "  | none\n"
            "  | some(value: T)\n"
            "enum Other[T]\n"
            "  | nope\n"
            "  | some(value: T)\n"
            "some::[int](value = 1)\n"
        )
        msg = err.to_diagnostic().message
        assert "Option" in msg
        assert "Other" in msg

    def test_ambiguous_contextual_type_still_raises(self) -> None:
        """A contextual expected type does NOT disambiguate an ambiguous variant.

         guarantees that ``let x: Option[int] = some(value = 1)`` is still
        ambiguous when both ``Option`` and ``Other`` declare a ``some`` variant.
        Both candidate enums must be named in the error message.
        """
        err = reject_scope(
            "enum Option[T]\n"
            "  | none\n"
            "  | some(value: T)\n"
            "enum Other[T]\n"
            "  | nope\n"
            "  | some(value: T)\n"
            "let x: Option[int] = some(value = 1)\n"
            "x\n"
        )
        msg = err.to_diagnostic().message
        assert "Option" in msg
        assert "Other" in msg

    def test_qualified_payload_variant_resolves_without_error(self) -> None:
        """Qualification is the only valid disambiguation for shared variant names.

        ``Option::some(value = 1)`` resolves without error even when ``Other``
        also declares a ``some`` variant.
        """
        r = parse_and_resolve(
            "enum Option[T]\n"
            "  | none\n"
            "  | some(value: T)\n"
            "enum Other[T]\n"
            "  | nope\n"
            "  | some(value: T)\n"
            "Option::some(value = 1)\n"
        )
        call_node = r.program.body.items[2]
        assert isinstance(call_node, Call)
        assert isinstance(call_node.callee, VarRef)
        ref = r.constructor_refs[call_node.callee.node_id]
        assert (ref.owner_path, ref.owner_name) == (("Option",), "some")

    # --- Qualified constructor access ---

    def test_qualified_constructor_recorded(self) -> None:
        """Qualified access Owner::member records the shared constructor reference."""
        r = parse_and_resolve("enum Option\n  | none\n  | some\nlet x = Option::some\nx\n")
        let_decl = r.program.body.items[1]
        assert isinstance(let_decl, LetDecl)
        fa = let_decl.value
        assert isinstance(fa, VarRef)
        ref = r.constructor_refs[fa.node_id]
        assert (ref.owner_path, ref.owner_name) == (("Option",), "some")

    def test_qualified_access_does_not_raise_undefined_for_owner(self) -> None:
        "Option::some does NOT raise 'Option is not defined'."
        r = parse_and_resolve("enum Option\n  | none\n  | some\nOption::some\n")
        last = r.program.body.items[1]
        assert isinstance(last, VarRef)
        ref = r.constructor_refs[last.node_id]
        assert (ref.owner_path, ref.owner_name) == (("Option",), "some")

    def test_qualified_access_none_variant(self) -> None:
        "Option::none records the shared constructor reference."
        r = parse_and_resolve("enum Option\n  | none\n  | some\nOption::none\n")
        last = r.program.body.items[1]
        assert isinstance(last, VarRef)
        ref = r.constructor_refs[last.node_id]
        assert (ref.owner_path, ref.owner_name) == (("Option",), "none")

    @pytest.mark.parametrize(
        ("source", "repair"),
        [
            pytest.param("record Box\n  value: int\nBox.value\n", None, id="field"),
            pytest.param("enum Box\n  | value\nBox.value\n", "Box::value", id="member"),
        ],
    )
    def test_dot_access_with_type_name_is_rejected(self, source: str, repair: str | None) -> None:
        """Only a member the type has is offered as the '::' repair; a field is none."""
        line, message = diag(reject_scope(source))
        names = quoted_names(message)
        assert names[0] == "Box", "the offending object is named first"
        assert names[1:] == ([] if repair is None else [repair])
        assert line == 3

    # --- Collision rules (non-constructor vs constructor) ---

    def test_ordinary_bindings_can_share_constructor_spellings(self) -> None:
        """Value lookup remains ordinary while pattern lookup retains constructors."""
        resolved = parse_and_resolve(
            "enum Option\n  | some\ndef some(x: int) -> int = x\nlet value = some(1)\n"
            "case Option::some of | some => value"
        )
        assert _ref(resolved, "some", occurrence=0).kind == BinderKind.function_binding
        case = resolved.program.body.items[-1]
        assert case.branches[0].pattern.node_id in resolved.pattern_constructor_candidates

    def test_constructor_can_share_existing_def_spelling(self) -> None:
        resolved = parse_and_resolve(
            "def some(x: int) -> int = x\nenum Option\n  | some\nsome(1)\n"
        )
        assert _ref(resolved, "some").kind == BinderKind.function_binding

    def test_let_shadows_constructor_in_if_branch_no_error(self) -> None:
        """In a branch, a 'let' name can shadow a constructor from the outer scope.

        The shadowing VarRef resolves to the let binding (not the constructor),
        while a VarRef in another branch resolves to the constructor.
        """
        r = parse_and_resolve(
            "enum Option\n  | some\nif true =>\n  let some = 42\n  some\n| else =>\n  some\n"
        )
        inner = find_varref(r.program, "some", occurrence=0)
        outer = find_varref(r.program, "some", occurrence=1)
        # The then-branch "some" resolves to the let_binding (shadowing)
        assert r.resolution[inner.node_id].kind == BinderKind.let_binding
        # The else-branch "some" resolves to the constructor_binding (not shadowed)
        assert r.resolution[outer.node_id].kind == BinderKind.constructor_binding

    def test_root_value_binding_does_not_hide_constructor_patterns(self) -> None:
        resolved = parse_and_resolve(
            "enum Option\n  | some\nlet some = 1\nlet value: Option = Option::some\n"
            "case value of | some => 0"
        )
        case = resolved.program.body.items[-1]
        assert case.branches[0].pattern.node_id in resolved.pattern_constructor_candidates

    # --- Case-neutral: lowercase and uppercase behave identically ---

    def test_lowercase_constructor_resolves_same_as_uppercase(self) -> None:
        "Lowercase 'option::none' and uppercase 'Option::None' behave identically."
        r_lower = parse_and_resolve("enum option\n  | none\n  | some\noption::none\n")
        r_upper = parse_and_resolve("enum Option\n  | None\n  | Some\nOption::None\n")
        # Both have one constructor-chain result.
        assert len(r_lower.constructor_refs) == 1
        assert len(r_upper.constructor_refs) == 1

    def test_no_capitalization_rule_for_constructor_lookup(self) -> None:
        """Neither lowercase nor uppercase variants require capitalization to resolve."""
        r = parse_and_resolve(
            "enum option\n  | none\n  | someVal\nlet a = none\nlet b = someVal\na\n"
        )
        assert "none" in r.constructor_candidates
        assert "someVal" in r.constructor_candidates

    # --- Type parameter duplicate validation ---

    def test_duplicate_type_param_in_def_raises(self) -> None:
        """Duplicate type parameter in a def declaration raises AglScopeError."""
        err = reject_scope("def id[T, T](x: int) -> int = x\nid(1)\n")
        msg = err.to_diagnostic().message
        assert "'T'" in msg

    def test_duplicate_type_param_in_record_raises(self) -> None:
        """Duplicate type parameter in a record declaration raises AglScopeError."""
        err = reject_scope("record Box[T, T]\n  value: int\n()\n")
        msg = err.to_diagnostic().message
        assert "'T'" in msg

    def test_duplicate_type_param_in_enum_raises(self) -> None:
        """Duplicate type parameter in an enum declaration raises AglScopeError."""
        err = reject_scope("enum Option[T, T]\n  | none\n()\n")
        msg = err.to_diagnostic().message
        assert "'T'" in msg

    def test_duplicate_type_param_in_type_alias_raises(self) -> None:
        """Duplicate type parameter in a type alias raises AglScopeError."""
        err = reject_scope("type Pair[A, A] = int\n()\n")
        msg = err.to_diagnostic().message
        assert "'A'" in msg

    def test_duplicate_record_name_raises(self) -> None:
        err = reject_scope("record P\n  n: int\nrecord P\n  t: text\n()")
        msg = err.to_diagnostic().message
        assert "P" in msg

    def test_duplicate_enum_name_raises(self) -> None:
        err = reject_scope("enum Status\n  | ok\nenum Status\n  | fail\n()")
        msg = err.to_diagnostic().message
        assert "Status" in msg

    def test_duplicate_type_alias_name_raises(self) -> None:
        err = reject_scope("type Thing = int\ntype Thing = text\n()")
        msg = err.to_diagnostic().message
        assert "Thing" in msg

    def test_type_declaration_kinds_share_type_namespace(self) -> None:
        err = reject_scope("record Id\n  value: int\ntype Id = text\n()")
        msg = err.to_diagnostic().message
        assert "Id" in msg

    def test_unique_type_params_accepted(self) -> None:
        """Unique type parameters in a def are accepted."""
        r = parse_and_resolve("def id[T](x: int) -> int = x\nid(1)\n")
        assert _ref(r, "id").kind == BinderKind.function_binding

    def test_method_receiver_wildcard_type_params_may_repeat(self) -> None:
        """A method's receiver-prefix '_' type parameters resolve, including repeats."""
        r = parse_and_resolve(
            "record Pair[A, B]\n"
            "  first: A\n"
            "  second: B\n"
            "def Pair::describe[_, _](self) -> int = 1\n"
            "()\n"
        )
        assert [key for key in r.method_declarations if key[2] == "describe"]

    def test_non_method_wildcard_type_param_rejected(self) -> None:
        """A '_' type parameter on a function without a 'self' receiver is rejected."""
        err = reject_scope("def ignored[_, _](x: int) -> int = 1\nignored(1)\n")
        msg = err.to_diagnostic().message
        assert "ignored" in msg, "the diagnostic names the declaration carrying the '_' slot"

    def test_multiple_type_params_unique_accepted(self) -> None:
        """Multiple unique type params in a record are accepted."""
        r = parse_and_resolve("record Pair[A, B]\n  value: int\n()\n")
        lookup_pair = r.root_scope.lookup("Pair")
        assert lookup_pair is not None
        assert lookup_pair.kind == BinderKind.constructor_binding

    # --- root-level type declarations populate declared_type_paths ---

    def test_declared_type_names_includes_record(self) -> None:
        r = parse_and_resolve("record Foo\n  n: int\n()")
        assert "Foo" in _root_type_names(r)

    def test_declared_type_names_includes_enum(self) -> None:
        r = parse_and_resolve("enum Color\n  | red\n  | blue\n()")
        assert "Color" in _root_type_names(r)

    def test_declared_type_names_includes_alias(self) -> None:
        r = parse_and_resolve("type MyInt = int\n()")
        assert "MyInt" in _root_type_names(r)

    def test_alias_with_unresolvable_unqualified_target_is_rejected(self) -> None:
        """An unqualified target naming no declaration and no built-in type is unknown.

        Scope decides it where the alias is declared, used or not.
        """
        source = "type Local = Undeclared\n()\n"
        with pytest.raises(AglTypeError) as raised:
            parse_and_resolve(source)
        error = raised.value
        assert type(error) is AglTypeError
        assert error.span is not None
        assert source[error.span.start_offset : error.span.end_offset] == "Undeclared"

    def test_alias_with_unresolvable_qualified_target_is_rejected(self) -> None:
        """Unlike a bare name, a qualified target names a definite route.

        A standalone module has no import environment, so ``pal`` never
        names an import: unlike an unqualified target (which scope cannot
        distinguish from a forward reference), scope decides this
        definitively and rejects it, rather than presuming it constructible.
        """
        with pytest.raises(UnknownQualifierError):
            parse_and_resolve("type Local = pal::Something\n()\n")

    def test_declared_type_names_excludes_variants(self) -> None:
        """Enum variant names are NOT root-level type names (they are values)."""
        r = parse_and_resolve("enum Color\n  | red\n  | blue\n()")
        assert "red" not in _root_type_names(r)
        assert "blue" not in _root_type_names(r)

    def test_record_and_variant_names_are_constructor_candidates(self) -> None:
        r = parse_and_resolve("record Point\n  value: int\nenum Status\n  | ok\n  | err\nok")
        assert r.root_scope.bindings["Point"].kind is BinderKind.constructor_binding
        assert [c.owner_path for c in r.constructor_candidates["Point"]] == [()]
        assert [c.owner_path for c in r.constructor_candidates["ok"]] == [("Status",)]
        assert r.constructor_refs[find_varref(r.program, "ok").node_id].owner_name == "ok"

    def test_qualified_variant_reference_records_its_constructor(self) -> None:
        r = parse_and_resolve("enum Color\n  | red\n  | blue\nColor::red")
        ref = r.program.body.items[1]
        assert isinstance(ref, VarRef)
        constructor = r.constructor_refs[ref.node_id]
        assert (constructor.owner_path, constructor.owner_name) == (("Color",), "red")

    def test_ordinary_field_access_is_no_constructor_reference(self) -> None:
        r = parse_and_resolve("let x = 1\nx.something")
        access = r.program.body.items[1]
        assert isinstance(access, FieldAccess)
        assert access.node_id not in r.constructor_refs


# ---------------------------------------------------------------------------
# Cast scope tests
# ---------------------------------------------------------------------------


class TestCastScope:
    def test_cast_subexpr_resolves(self) -> None:
        """cast sub-expression resolves names normally."""
        r = parse_and_resolve("let x = 1\nlet y = x as int")
        assert _ref(r, "x").kind is BinderKind.let_binding

    def test_cast_undefined_var_is_scope_error(self) -> None:
        """undefined var inside a cast is a scope error."""
        err = reject_scope("undefinedVar as int")
        assert "undefinedVar" in err.to_diagnostic().message

    def test_copy_and_shallow_copy_resolve_as_builtins(self) -> None:
        """copy(x)/shallow-copy(x) resolve as builtins, not undefined names."""
        r = parse_and_resolve("let x = [1]\nlet _ = copy(x)\nshallow-copy(x)")
        assert BuiltinKind.COPY in r.builtin_calls.values()
        assert BuiltinKind.SHALLOW_COPY in r.builtin_calls.values()

    def test_copy_resolves_as_value(self) -> None:
        resolved = parse_and_resolve("let f = copy\nf")
        declaration = resolved.program.body.items[0]
        assert isinstance(declaration, LetDecl)
        assert isinstance(declaration.value, VarRef)
        assert resolved.resolution[declaration.value.node_id].is_builtin


class TestScopedNominalAliases:
    """A scoped nominal alias follows the same constructibility rule as a root one."""

    def test_scoped_alias_of_an_enum_publishes_no_constructor(self) -> None:
        source = (
            "scope A\n"
            "  enum Color\n"
            "    | Red\n"
            "  type Alias = Color\n"
            "end A\n"
            "\n"
            "let c: A::Alias = A::Color::Red\n"
            "c\n"
        )

        resolution = parse_and_resolve(source)

        assert not any(
            candidate.owner_name == "Alias"
            for candidates in resolution.constructor_candidates.values()
            for candidate in candidates
        )

    def test_scoped_alias_of_a_record_stays_constructible(self) -> None:
        source = (
            "scope A\n"
            "  record Point\n"
            "    x: int\n"
            "  type Alias = Point\n"
            "end A\n"
            "\n"
            "let p: A::Alias = A::Alias(x = 1)\n"
            "p.x\n"
        )

        resolved = parse_and_resolve(source)

        # The construction resolves to the alias declared inside scope ``A``.
        [constructed] = resolved.constructor_refs.values()
        assert constructed.owner_name == "Alias"
        assert constructed.owner_path == ("A",)


# ---------------------------------------------------------------------------
# Finally bodies
# ---------------------------------------------------------------------------

_FINALLY_REJECTED = [
    "def f() -> int =\n  try 1 finally => return 1\n",
    "for x in [1] do\n  try 1 finally => break\ndone\n",
    "for x in [1] do\n  try 1 finally => continue\ndone\n",
    "def f() -> int =\n  try 1 catch _ => 2 finally => return 3\n",
    "for x in [1] do\n  try 1 catch _ => 2 finally => continue\ndone\n",
    "def f() -> int =\n  try 1 catch _ => (try 2 finally => return 3)\n",
    "def f() -> int =\n  try 1 finally => (for x in [1] do return 2 done)\n  1\n",
    "try 1 finally => return 1\n",
    "for x in [1] do\n  try 1 catch _ => (try 2 finally => break)\ndone\n",
]

_FINALLY_ACCEPTED = [
    "try 1 finally => (for x in [1] do break done)",
    "try 1 finally => (for x in [1] do continue done)",
    "try 1 finally => (let g = fn() => (return 1); ())",
    "for x in [1] do\n  try 1 finally => (let g = fn() => (return 1); ())\ndone\n",
    "for x in [1] do\n  try 1 finally => (for y in [2] do break done)\ndone\n",
]


class TestFinallyScope:
    @pytest.mark.parametrize("source", _FINALLY_REJECTED)
    def test_exit_leaving_a_finally_body_is_rejected(self, source: str) -> None:
        with pytest.raises(FinallyExitError):
            parse_and_resolve(source)

    @pytest.mark.parametrize("source", _FINALLY_ACCEPTED)
    def test_exit_with_its_target_inside_the_finally_body_is_accepted(self, source: str) -> None:
        parse_and_resolve(source)

    def test_exit_outside_any_target_keeps_its_own_diagnostic(self) -> None:
        err = reject_scope("try 1 finally => 2\nbreak\n")
        assert not isinstance(err, FinallyExitError)

    def test_bare_raise_in_a_finally_body_needs_an_enclosing_handler(self) -> None:
        err = reject_scope("try 1 finally => raise\n")
        assert not isinstance(err, FinallyExitError)
        parse_and_resolve("try 1 catch _ =>\n  try 2 finally => raise\n")
        for source in (
            "try 1 catch _ => 2 finally => raise\n",
            "try 1 catch _ =>\n  let g = fn() => (try 2 finally => raise)\n  ()\n",
        ):
            assert not isinstance(reject_scope(source), FinallyExitError)

    def test_finally_body_sees_the_enclosing_scope_only(self) -> None:
        parse_and_resolve("let outer = 1\ntry 1 finally => outer\n")
        parse_and_resolve("try 1\ncatch _ =>\n  let inner = 2\n  inner\nfinally => ()\n")
        for source in (
            "try\n  let inner = 1\n  inner\nfinally => inner\n",
            "try 1 catch _ as err => 2 finally => err\n",
            "try 1\ncatch _ =>\n  let inner = 2\n  inner\nfinally => inner\n",
        ):
            with pytest.raises(AglScopeError):
                parse_and_resolve(source)
