"""Unit tests for the REPL renderer and meta-command dispatcher.

These are pure-data modules (no terminal), so they are tested directly:

- :func:`agnette.agl.repl.render.render_entry_result` for each entry kind, warnings,
  pre-execution diagnostics, and runtime-error rendering;
- :func:`agnette.agl.repl.meta.dispatch_meta` for ``:help`` / ``:quit`` / ``:exit`` /
  unknown commands.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

import pytest

from agnette.agl.diagnostics import (
    AglError,
    Diagnostic,
    HiddenMemberError,
    RelatedDiagnostic,
    format_diagnostic_location,
)
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.matchcompile.diagnostics import NonExhaustiveMatchError
from agnette.agl.parser import AglSyntaxError
from agnette.agl.program_host import RunError
from agnette.agl.repl import meta as meta_mod
from agnette.agl.repl import render as render_mod
from agnette.agl.repl.entry import EntryKind, EntryResult
from agnette.agl.repl.info_sections import SECTION_RE
from agnette.agl.repl.session import ReplSession, SessionOpenError
from agnette.agl.runtime.request import AgentRequest, AgentResponse
from agnette.agl.scope.symbols import (
    AglScopeError,
    AmbiguousConstructorError,
    AmbiguousQualificationError,
    UnknownMemberError,
    UnknownQualifierError,
)
from agnette.agl.semantics.types import IntType, TextType, Type
from agnette.agl.semantics.values import IntValue, TextValue, Value
from agnette.agl.warning_policy import WarningPolicy
from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._agl_helpers import eval_ok, repl_session, repl_session_with_root

# A descriptor view with no nominal/function entries: enough for every test
# value here, none of which is a record/enum/exception or closure.
_EMPTY_DESCRIPTORS = ValueDescriptors(nominals={}, functions={}, exception_field_encodes={})


class _CountingAgent:
    """Fake ``AgentFn`` returning scripted replies and counting invocations."""

    def __init__(self, *replies: str) -> None:
        self._replies = list(replies) or ["ok"]
        self._next = 0
        self.calls = 0

    def __call__(self, request: AgentRequest) -> AgentResponse:
        del request
        self.calls += 1
        reply = self._replies[min(self._next, len(self._replies) - 1)]
        self._next += 1
        return AgentResponse(content=reply)


def _result(
    *,
    kind: EntryKind = "statement",
    name: str | None = None,
    value: Value | None = None,
    value_type: Type | None = None,
    diagnostics: list[Diagnostic] | None = None,
    warnings: list[Diagnostic] | None = None,
    error: RunError | None = None,
    ok: bool = True,
    installed: tuple[str, ...] = (),
    quote_strings: bool = True,
    descriptors: ValueDescriptors | None = None,
) -> EntryResult:
    """Build an ``EntryResult`` with sensible defaults for one test axis.

    *descriptors* defaults to an empty view whenever *value* is set (matching
    the invariant ``render_entry_result`` relies on: descriptors are present
    whenever a value is), and to ``None`` otherwise.
    """
    return EntryResult(
        kind=kind,
        name=name,
        value=value,
        value_type=value_type,
        value_type_display=None if value_type is None else repr(value_type),
        diagnostics=diagnostics if diagnostics is not None else [],
        warnings=warnings if warnings is not None else [],
        error=error,
        ok=ok,
        installed=installed,
        quote_strings=quote_strings,
        descriptors=descriptors
        if descriptors is not None
        else (_EMPTY_DESCRIPTORS if value is not None else None),
    )


# ---------------------------------------------------------------------------
# render_entry_result
# ---------------------------------------------------------------------------


class TestRenderEntryResult:
    def test_expression_echo(self) -> None:
        result = _result(
            kind="expression", value=IntValue(Decimal(3)), value_type=IntType(), ok=True
        )
        assert render_mod.render_entry_result(result, echo=True) == "3"

    def test_expression_echo_quotes_text(self) -> None:
        # Strings are shown quoted in the REPL echo (interpolation is unaffected).
        result = _result(kind="expression", value=TextValue("aaa"), value_type=TextType(), ok=True)
        assert render_mod.render_entry_result(result, echo=True) == '"aaa"'

    def test_standalone_ask_echo_does_not_quote_text(self) -> None:
        result = _result(
            kind="expression",
            value=TextValue("aaa"),
            value_type=TextType(),
            ok=True,
            quote_strings=False,
        )
        assert render_mod.render_entry_result(result, echo=True) == "aaa"

    # The REPL binding echo is user-visible output with a stable format; these exact-string
    # assertions intentionally pin that contract (cf. the no-exact-error-message rule, which
    # applies to diagnostics, not user-facing REPL output).
    def test_binding_echo_quotes_text(self) -> None:
        result = _result(
            kind="binding",
            name="g",
            value=TextValue("hi"),
            value_type=TextType(),
            ok=True,
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == 'g : text = "hi"'

    def test_binding_echo(self) -> None:
        result = _result(
            kind="binding",
            name="x",
            value=IntValue(Decimal(5)),
            value_type=IntType(),
            ok=True,
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "x : int = 5"

    def test_expression_echo_pretty_prints_structured_values(self) -> None:
        from agnette.agl.ir.ids import NominalId
        from agnette.agl.ir.program import NominalDescriptor, NominalKind
        from agnette.agl.modules.ids import ENTRY_ID
        from agnette.agl.semantics.values import ArrayValue, IntValue, RecordValue

        nominal = NominalId(1)
        value = RecordValue(
            nominal=nominal,
            fields={"items": ArrayValue([IntValue(1), IntValue(2)])},
        )
        descriptors = ValueDescriptors(
            nominals={
                nominal: NominalDescriptor(
                    nominal=nominal,
                    module_id=ENTRY_ID,
                    scope_path=(),
                    declared_name="Box",
                    kind=NominalKind.RECORD,
                    fields=("items",),
                    field_json_names=("items",),
                )
            },
            functions={},
            exception_field_encodes={},
        )
        result = _result(
            kind="expression",
            value=value,
            value_type=TextType(),
            descriptors=descriptors,
            ok=True,
        )

        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "Box(\n  items = [\n    1,\n    2\n  ]\n)"

    def test_declaration_echo(self) -> None:
        result = _result(kind="declaration", name="R", ok=True)
        assert render_mod.render_entry_result(result, echo=True) == "R declared"

    def test_statement_echo_is_none(self) -> None:
        result = _result(kind="statement", ok=True)
        assert render_mod.render_entry_result(result, echo=True) is None

    def test_unit_expression_echo_is_none_by_default(self) -> None:
        from agnette.agl.semantics.types import UnitType
        from agnette.agl.semantics.values import UNIT_VALUE

        result = _result(
            kind="expression",
            value=UNIT_VALUE,
            value_type=UnitType(),
            ok=True,
        )
        assert render_mod.render_entry_result(result, echo=True) is None

    def test_unit_binding_echo_is_none_by_default(self) -> None:
        from agnette.agl.semantics.types import UnitType
        from agnette.agl.semantics.values import UNIT_VALUE

        result = _result(
            kind="binding",
            name="x",
            value=UNIT_VALUE,
            value_type=UnitType(),
            ok=True,
        )
        assert render_mod.render_entry_result(result, echo=True) is None

    def test_unit_expression_echoes_when_echo_unit_on(self) -> None:
        from agnette.agl.semantics.types import UnitType
        from agnette.agl.semantics.values import UNIT_VALUE

        result = _result(kind="expression", value=UNIT_VALUE, value_type=UnitType(), ok=True)
        assert render_mod.render_entry_result(result, echo=True, echo_unit=True) == "()"

    def test_unit_binding_echoes_when_echo_unit_on(self) -> None:
        from agnette.agl.semantics.types import UnitType
        from agnette.agl.semantics.values import UNIT_VALUE

        result = _result(kind="binding", name="x", value=UNIT_VALUE, value_type=UnitType(), ok=True)
        rendered = render_mod.render_entry_result(result, echo=True, echo_unit=True)
        assert rendered == "x : unit = ()"

    def test_unit_entry_still_suppressed_when_echo_is_off(self) -> None:
        from agnette.agl.semantics.types import UnitType
        from agnette.agl.semantics.values import UNIT_VALUE

        result = _result(kind="expression", value=UNIT_VALUE, value_type=UnitType(), ok=True)
        assert render_mod.render_entry_result(result, echo=False, echo_unit=True) is None

    def test_echo_off_suppresses_success(self) -> None:
        result = _result(kind="expression", value=TextValue("hi"), value_type=TextType(), ok=True)
        assert render_mod.render_entry_result(result, echo=False) is None

    # Caller-supplied sentinel prose pins formatting, not production diagnostics.
    def test_warnings_are_always_rendered(self) -> None:
        result = _result(
            kind="statement",
            ok=True,
            warnings=[
                Diagnostic(
                    message="watch out",
                    line=2,
                    column=5,
                    end_line=2,
                    end_column=10,
                    severity="warning",
                )
            ],
        )
        rendered = render_mod.render_entry_result(result, echo=False)
        assert rendered == "2:5-9: warning: watch out"

    def test_named_warning_renders_with_its_name(self) -> None:
        result = _result(
            kind="statement",
            ok=True,
            warnings=[
                Diagnostic(message="watch out", line=2, severity="warning", warning_name="a-b")
            ],
        )
        rendered = render_mod.render_entry_result(result, echo=False)
        assert rendered == "2: warning: watch out [a-b]"

    def test_pre_execution_diagnostics(self) -> None:
        result = _result(
            ok=False,
            diagnostics=[Diagnostic(message="boom", line=1, column=4)],
        )
        assert render_mod.render_entry_result(result, echo=True) == "1:4: error: boom"

    def test_pre_execution_related_diagnostics_are_rendered(self) -> None:
        result = _result(
            ok=False,
            diagnostics=[
                Diagnostic(
                    message="boom",
                    line=1,
                    column=4,
                    related=(RelatedDiagnostic(message="earlier", line=2, column=3),),
                )
            ],
        )
        assert render_mod.render_entry_result(result, echo=True) == (
            "1:4: error: boom\n  2:3: note: earlier"
        )

    def test_runtime_failure_reports_partially_installed_names(self) -> None:
        result = _result(
            ok=False,
            diagnostics=[Diagnostic(message="boom", line=1)],
            installed=("before", "Box"),
        )
        assert render_mod.render_entry_result(result, echo=True) == (
            "1: error: boom\nInstalled before failure: before, Box"
        )

    def test_runtime_error_with_location(self) -> None:
        result = _result(
            ok=False,
            error=RunError(
                type_name="MyError",
                fields={"message": "bad"},
                line=4,
                col=7,
            ),
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "AgL exception: MyError: bad: at line 4, col 7"

    def test_runtime_error_line_only(self) -> None:
        result = _result(
            ok=False,
            error=RunError(type_name="MyError", fields={}, line=4, col=None),
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "AgL exception: MyError at line 4"

    def test_runtime_error_no_location(self) -> None:
        result = _result(
            ok=False,
            error=RunError(type_name="MyError", fields={}, line=None, col=None),
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "AgL exception: MyError"

    def test_warning_then_error(self) -> None:
        result = _result(
            ok=False,
            warnings=[Diagnostic(message="w", line=1, column=1, severity="warning")],
            diagnostics=[Diagnostic(message="e", line=2, column=3)],
        )
        rendered = render_mod.render_entry_result(result, echo=True)
        assert rendered == "1:1: warning: w\n2:3: error: e"


# ---------------------------------------------------------------------------
# dispatch_meta
# ---------------------------------------------------------------------------


def _ctx() -> meta_mod.MetaContext:
    return meta_mod.MetaContext(session=repl_session())


def _assert_rejected(outcome: meta_mod.MetaOutcome, ctx: meta_mod.MetaContext) -> None:
    """A malformed command prints a hint and changes no setting, option, or binding."""
    assert outcome.text
    assert outcome.quit is False
    assert outcome.setting_change is None
    assert (ctx.echo, ctx.echo_unit) == (True, False)
    assert ctx.session.bindings() == []


class TestDispatchMeta:
    def test_help_lists_commands(self) -> None:
        outcome = meta_mod.dispatch_meta(":help", _ctx())
        assert outcome.text is not None
        assert ":help" in outcome.text
        assert ":quit" in outcome.text
        assert outcome.quit is False

    def test_quit(self) -> None:
        ctx = _ctx()
        outcome = meta_mod.dispatch_meta(":quit", ctx)
        assert outcome.quit is True

    def test_exit_alias(self) -> None:
        outcome = meta_mod.dispatch_meta(":exit", _ctx())
        assert outcome.quit is True

    def test_unknown_command(self) -> None:
        outcome = meta_mod.dispatch_meta(":nope", _ctx())
        assert outcome.text is not None
        assert ":nope" in outcome.text
        assert ":load" in outcome.text
        assert outcome.quit is False

    def test_params_is_an_unknown_command(self) -> None:
        # The REPL has no entry function, so ":params" is not a meta command.
        outcome = meta_mod.dispatch_meta(":params", _ctx())
        assert outcome.text is not None
        assert ":params" in outcome.text
        assert outcome.quit is False

    def test_argument_is_ignored_for_known_command(self) -> None:
        # Trailing text after the command word is passed to the handler; :help
        # ignores it and still prints the list.
        outcome = meta_mod.dispatch_meta(":help everything", _ctx())
        assert outcome.text is not None
        assert ":quit" in outcome.text

    def test_meta_command_names_includes_aliases(self) -> None:
        names = meta_mod.meta_command_names()
        assert ":help" in names
        assert ":quit" in names
        assert ":exit" in names

    def test_dispatch_tab_separated_command(self) -> None:
        ctx = _ctx()
        assert ctx.session.eval_entry("let x = 2").ok
        outcome = meta_mod.dispatch_meta(":type\tx + 1", ctx)
        assert outcome.text == "int"

    def test_dispatch_tab_command_no_arg(self) -> None:
        # A tab immediately after a known command name with no trailing arg.
        outcome = meta_mod.dispatch_meta(":help\t", _ctx())
        assert outcome.text is not None
        assert ":quit" in outcome.text


# ---------------------------------------------------------------------------
# :set only controls REPL options
# ---------------------------------------------------------------------------


class TestSetOptions:
    @pytest.mark.parametrize(
        "arg",
        ("count=5", "foo", "=5", "foo=", "", "echo", "echo on off", "echo-unit", "echo-unit maybe"),
        ids=(
            "non-option",
            "missing-equals",
            "empty-name",
            "empty-value",
            "no-argument",
            "echo-without-state",
            "echo-with-extra-words",
            "echo-unit-without-state",
            "echo-unit-bad-state",
        ),
    )
    def test_set_non_echo_forms_are_rejected(self, arg: str) -> None:
        ctx = _session_ctx()
        _assert_rejected(meta_mod.dispatch_meta(f":set {arg}".rstrip(), ctx), ctx)


# ---------------------------------------------------------------------------
# render helpers (single-sourced binding/value formatting)
# ---------------------------------------------------------------------------


class TestRenderHelpers:
    def test_format_typed_value(self) -> None:
        line = render_mod.format_typed_value("x", "int", IntValue(Decimal(5)), _EMPTY_DESCRIPTORS)
        assert line == "x : int = 5"

    def test_binding_echo_matches_format_helper(self) -> None:
        # The entry-echo path and the shared helper must produce the same line.
        value = TextValue("hi")
        result = _result(kind="binding", name="g", value=value, value_type=TextType())
        echoed = render_mod.render_entry_result(result, echo=True)
        assert echoed == render_mod.format_typed_value("g", "text", value, _EMPTY_DESCRIPTORS)

    def test_format_typed_value_without_name(self) -> None:
        line = render_mod.format_typed_value(None, "int", IntValue(Decimal(5)), _EMPTY_DESCRIPTORS)
        assert line == ": int = 5"

    def test_unnamed_binding_echo_matches_format_helper(self) -> None:
        # The generic unnamed-value display uses the shared formatter too.
        value = TextValue("hi")
        result = _result(kind="binding", name=None, value=value, value_type=TextType())
        echoed = render_mod.render_entry_result(result, echo=True)
        assert echoed == render_mod.format_typed_value(None, "text", value, _EMPTY_DESCRIPTORS)


# ---------------------------------------------------------------------------
# Full meta-command set
# ---------------------------------------------------------------------------


def _session_ctx(session: ReplSession | None = None) -> meta_mod.MetaContext:
    return meta_mod.MetaContext(session=session if session is not None else repl_session())


class TestReset:
    def test_reset_clears_bindings(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 1")
        assert s.bindings()
        meta_mod.dispatch_meta(":reset", _session_ctx(s))
        assert s.bindings() == []


class TestType:
    def test_type_of_valid_expr(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 5")
        outcome = meta_mod.dispatch_meta(":type x + 1", _session_ctx(s))
        assert outcome.text == "int"

    def test_type_of_record_expr_shows_fields(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("record Point\n  x: int\n  y: text")
        s.eval_entry('let p = Point(x = 1, y = "north")')
        outcome = meta_mod.dispatch_meta(":type p", _session_ctx(s))
        assert outcome.text == "record Point\n  x: int\n  y: text"

    def test_empty_record_type_display_is_bare(self) -> None:
        from agnette.agl.modules.ids import ENTRY_ID
        from agnette.agl.repl.type_display import format_type_for_repl
        from agnette.agl.semantics.type_table import TypeDef, TypeTable
        from agnette.agl.semantics.types import RecordType

        table = TypeTable()
        table.register(TypeDef(kind="record", name="Empty", module_id=ENTRY_ID, decl_node_id=1))
        assert format_type_for_repl(RecordType(name="Empty", decl_id=1), table) == "record Empty"

    def test_no_type_table_falls_back_to_compact_repr(self) -> None:
        from agnette.agl.repl.type_display import format_type_for_repl
        from agnette.agl.semantics.types import RecordType

        typ = RecordType(name="Empty", decl_id=1)
        assert format_type_for_repl(typ, None) == repr(typ)

    def test_type_empty_arg_is_rejected(self) -> None:
        ctx = _session_ctx()
        _assert_rejected(meta_mod.dispatch_meta(":type", ctx), ctx)

    def test_type_rejection_is_rendered_without_changing_the_session(self) -> None:
        session = repl_session(default_stdlib=False)
        rejections: list[tuple[str, type[AglError], str | None]] = [
            ("nope", AglScopeError, "nope"),
            ("case true of | true => 1", NonExhaustiveMatchError, "case true of | true => 1"),
            ("1 +", AglSyntaxError, "+"),
            ("let y = 1", AglError, None),
        ]
        for expression, error, span_text in rejections:
            with pytest.raises(AglError) as raised:
                session.type_of(expression)

            assert type(raised.value) is error
            diagnostic = raised.value.to_diagnostic()
            assert diagnostic.severity == "error"
            span = raised.value.span
            assert (diagnostic.line is None) == (span is None)
            if span_text is None:
                assert span is None
            else:
                assert span is not None
                assert expression[span.start_offset : span.end_offset] == span_text

            outcome = meta_mod.dispatch_meta(f":type {expression}", _session_ctx(session))

            assert outcome.text is not None
            location = format_diagnostic_location(diagnostic, source_name=None)
            head = f"{location}: " if location else ""
            assert outcome.text.startswith(f"{head}{diagnostic.severity}:")
            assert outcome.quit is False
            assert session.bindings() == []


def _section_labels(info: str) -> list[str]:
    """The headings of the code sections of one ``:info`` description."""
    return [m.group(0).removesuffix(":\n") for m in SECTION_RE.finditer(info)]


def _info(session: ReplSession, name: str) -> str:
    """What ``:info`` prints for *name*."""
    outcome = meta_mod.dispatch_meta(f":info {name}", _session_ctx(session))
    assert outcome.text is not None
    return outcome.text


def _session_over(
    root: Path, modules: Mapping[str, str], *, default_stdlib: bool = False
) -> ReplSession:
    """An open session that can import *modules*, written beneath *root*."""
    for module, source in modules.items():
        path = root / f"{module}.agl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    session = repl_session_with_root(root, default_stdlib=default_stdlib)
    session.open()
    return session


class TestInfo:
    def test_info_reports_a_binding_type_value_and_location(self) -> None:
        session = repl_session(default_stdlib=False)
        assert session.eval_entry("var count = 3").ok

        outcome = meta_mod.dispatch_meta(":info count", _session_ctx(session))

        assert outcome.text is not None
        assert outcome.text.startswith("count is a mutable binding.")
        assert "Binding:\n  var count" in outcome.text
        assert "Type:\n  int" in outcome.text
        assert "Value:\n  3" in outcome.text
        assert "<repl>:1:" in outcome.text
        assert outcome.highlight_as_agl is True
        assert outcome.agl_ranges[0] == (0, len("count"))

    def test_info_reports_a_named_instance_type(self, tmp_path: Path) -> None:
        trait = "trait Render[A]\n  def render(x: A) -> text"
        contextual = (
            "instance render-array[A]{r: Render[A]}: Render[array[A]]\n"
            "  def render(x) = r.render(x[0])"
        )
        session = _session_over(tmp_path, {"lib": f"{trait}\n\n{contextual}\n"})
        eval_ok(session, "import lib")
        eval_ok(session, trait)
        eval_ok(session, 'instance render-int: Render[int]\n  def render(x) = "int"')

        for name, head in (
            ("render-int", "Render[int]"),
            ("lib::render-array", "lib::Render[array[A]]"),
        ):
            text = _info(session, name)
            assert text.startswith(f"{name} is an instance.")
            assert f"Type:\n  {head}" in text

    def test_info_describes_a_builtin_type_as_an_entry_reads_it(self) -> None:
        session = repl_session()
        for name in ("int", "text", "decimal", "unit", "json"):
            assert session.eval_entry(name).kind == "type"

            info = session.info_of(name)

            assert info is not None
            assert "builtin type" in info.splitlines()[0]
            assert _section_labels(info) == ["Type"]
            assert f"builtin type {name}" in info

        for name in ("array", "dict"):
            entry = session.eval_entry(name)
            assert entry.failure is not None
            with pytest.raises(AglError) as raised:
                session.info_of(name)
            assert type(raised.value) is type(entry.failure)

        eval_ok(session, "let json = 1")
        binding = session.info_of("json")
        assert binding is not None
        assert binding.startswith("json is a binding.")

    def test_info_shows_a_builtin_type_beside_the_modules_and_scopes_it_names(self) -> None:
        session = repl_session()
        for setup, name, sources, headline in (
            (
                "()",
                "bool",
                ["Type (builtin)", "Scope (std/math)"],
                "bool names a builtin type and a scope.",
            ),
            (
                "import std/json",
                "json",
                ["Type (builtin)", "Module (std/json)"],
                "json names a builtin type and a module.",
            ),
        ):
            eval_ok(session, setup)

            info = session.info_of(name)

            assert info is not None
            assert _section_labels(info) == sources
            assert info.splitlines()[0] == headline

    def test_info_works_after_reset(self) -> None:
        ctx = _session_ctx()
        before = meta_mod.dispatch_meta(":info Some", ctx)
        meta_mod.dispatch_meta(":reset", ctx)

        assert meta_mod.dispatch_meta(":info Some", ctx) == before

    def test_info_shows_a_rejected_library_image_as_diagnostics_until_an_entry_succeeds(
        self, tmp_path: Path
    ) -> None:
        prelude = tmp_path / MODULE_TREE_DIRNAME / "prelude.agl"
        prelude.parent.mkdir()
        good = "def shown() -> int = 1\n"
        prelude.write_text(f"{good}def tabbed() -> int =\n\t1\ndef tabbed2() -> int =\n\t1\n")
        session = ReplSession(
            stdlib_root=tmp_path, warning_policy=WarningPolicy({"tab-indentation": "deny"})
        )
        with pytest.raises(SessionOpenError) as raised:
            session.info_of("shown")
        assert len(raised.value.diagnostics()) == 2

        outcome = meta_mod.dispatch_meta(":info shown", _session_ctx(session))

        assert outcome.text and not outcome.highlight_as_agl
        assert outcome.text.count("tab-indentation") == 2

        prelude.write_text(good)
        eval_ok(session, "let x = 2")
        info = session.info_of("x")
        assert info is not None and info.startswith("x is a binding.")

    def test_info_reports_a_function_signature_and_location(self) -> None:
        session = repl_session()
        for name in ("print", "|>"):
            assert f"\n  def {name}" in _info(session, name)
        eval_ok(session, "import std/fs\nimport std/log")
        eval_ok(session, "def twice(value: int) -> int = value * 2")
        eval_ok(
            session,
            "def pick[T](@arg-pos first: int, second: T, @arg-named third: bool = true) -> T"
            " = second",
        )

        for name, signature in (
            ("twice", "def twice(value: int) -> int"),
            ("pick", "def pick[T](first: int, second: T, third: bool) -> T\n"),
        ):
            text = _info(session, name)
            assert text.startswith(f"{name} is a function.\nSignature:\n  {signature}")
            assert "<repl>:1:" in text
        for name, signature in (
            ("print", "def print[T](value: T)"),
            ("log::print", "def print[T](lvl: std/log::Level, val: T)"),
            ("fs::read", "def read(path: path) -> text"),
            ("|>", "def |>"),
        ):
            text = _info(session, name)
            assert text.startswith(f"{name} is a function.\nSignature:\n")
            assert f"\n  {signature}" in text
        assert "std/log::Level" not in _info(session, "print")

    def test_info_reports_the_scope_verdict_when_nothing_is_selected(self, tmp_path: Path) -> None:
        """``:info`` reads a name exactly as an entry does: a rejection is scope's own."""
        session = _session_over(
            tmp_path,
            {
                "x/twin": "def f() -> int = 1\n",
                "a/x/twin": "def f() -> int = 2\n",
                "alias-a": "type A = int\n",
                "alias-b": "type A = bool\n",
                "record-a": "record P\n  x: int\n",
                "record-b": "record P\n  y: int\n",
                "pkg/hiding": "record Hid\n  x: int\n",
                "lib": "def f() -> int = 1\n",
            },
        )
        eval_ok(
            session,
            "import x/twin\nimport a/x/twin\nimport alias-a::*\nimport alias-b::*\n"
            "import record-a::*\nimport record-b::*\nimport pkg/hiding hiding Hid\nimport lib",
        )
        verdicts: dict[str, type[AglError]] = {
            "x/twin::f": AmbiguousQualificationError,
            "A": AmbiguousQualificationError,
            "P": AmbiguousConstructorError,
            "pkg/hiding::Hid": HiddenMemberError,
            "lib::missing": UnknownMemberError,
            "std/io::print": UnknownQualifierError,
            "missing": AglScopeError,
        }
        for name, error in verdicts.items():
            with pytest.raises(AglError) as raised:
                session.info_of(name)

            assert type(raised.value) is error
            assert raised.value.to_diagnostic().severity == "error"
            span = raised.value.span
            assert span is not None
            assert name[span.start_offset : span.end_offset] == name
            info = meta_mod.dispatch_meta(f":info {name}", _session_ctx(session))
            typed = meta_mod.dispatch_meta(f":type {name}", _session_ctx(session))
            assert info.text == typed.text

    def test_info_reports_generic_types_and_constructors_by_each_visible_spelling(self) -> None:
        session = repl_session()
        none = "Option::None() -> std/option::Option::None"
        for name in ("None", "Option::None"):
            head = f"{name} is a constructor.\nSignature:\n"
            assert _info(session, name).startswith(f"{head}  {none}")
        eval_ok(session, "import std/option")
        eval_ok(session, "use Option::{None as Nothing}")
        eval_ok(session, "enum State = | Ready")

        assert _info(session, "Option").startswith(
            "Option is a generic enum type.\nType:\n  enum Option[T]"
        )
        for name, signature in (
            ("Some", "Option::Some[T](value: T) -> std/option::Option::Some[T]"),
            ("Nothing", none),
            ("Ready", "State::Ready() -> State::Ready"),
        ):
            assert _info(session, name).startswith(
                f"{name} is a constructor.\nSignature:\n  {signature}"
            )

    def test_info_reports_the_redeclared_constructor_it_resolves(self) -> None:
        """A redeclared member's signature comes from the declaration the name now selects."""
        redeclaration = "enum State\n  | Ready(y: text)"
        redeclared = repl_session(default_stdlib=False)
        for entry in (
            "enum State[T]\n  | Ready(x: T)",
            "use State::{Ready as Go}",
            redeclaration,
        ):
            eval_ok(redeclared, entry)
        fresh = repl_session(default_stdlib=False)
        for entry in (redeclaration, "use State::{Ready as Go}"):
            eval_ok(fresh, entry)

        for name in ("Ready", "Go"):
            assert _info(redeclared, name) == _info(fresh, name)

    _ALIAS_DECLARATIONS = (
        "record Point\n  x: int\n\ntype AliasP = Point\n\n"
        "record Box[T]\n  v: T\n\ntype AliasB[T] = Box[T]\n\n"
        "exception Oops\n  code: int\n\ntype AliasE = Oops\n\n"
        "enum Slot[T]\n  | Filled(value: T)\n  | Empty\n\n"
        "type AliasO = Slot[int]\n\ntype AliasG[T] = Slot[T]\n"
    )

    def test_info_describes_an_imported_alias_as_its_declaration(self, tmp_path: Path) -> None:
        """Imported, qualified, and renamed aliases read like the same local declaration."""
        aliases = ("AliasP", "AliasB", "AliasE", "AliasO", "AliasG")
        imported = _session_over(tmp_path, {"lib": self._ALIAS_DECLARATIONS})
        eval_ok(imported, "import lib")
        local = repl_session(default_stdlib=False)
        eval_ok(local, self._ALIAS_DECLARATIONS)
        declared = {alias: _info(local, alias).replace(alias, "N", 1) for alias in aliases}

        renames = ", ".join(f"{alias} as Renamed{alias}" for alias in aliases)
        for use, prefix in (
            ("()", "lib::"),
            (f"use lib::{{{renames}}}", "Renamed"),
            (f"use lib::{{{', '.join(aliases)}}}", ""),
        ):
            eval_ok(imported, use)
            assert {
                alias: _info(imported, f"{prefix}{alias}").replace(f"{prefix}{alias}", "N", 1)
                for alias in aliases
            } == declared, use

    def test_info_describes_a_scoped_declaration_by_its_declared_path(self) -> None:
        """A scoped declaration, qualified or renamed by ``use``, is described at its path."""
        session = repl_session(default_stdlib=False)
        eval_ok(
            session,
            "scope s\n  record P\n    x: int\n\n  type D = P\n\n"
            "  exception Oops\n    code: int\nend s",
        )
        eval_ok(session, "use s::{D as DD, Oops as O}")

        for spelling in ("s::D", "DD"):
            assert session.info_of(spelling) == (
                f"{spelling} is a type alias.\nType:\n  type s::D = P"
            )
        renamed, declared = _info(session, "O"), _info(session, "s::Oops")
        assert renamed.replace("O", "N", 1) == declared.replace("s::Oops", "N", 1)

    def test_info_of_a_type_name_several_imports_contribute_describes_its_value(
        self, tmp_path: Path
    ) -> None:
        """A bare name two imports contribute as types reads as the one value it names."""
        session = _session_over(tmp_path, {"a": "record T\n  x: int\n", "b": "type T = int\n"})
        eval_ok(session, "import a::{T}")
        alone = session.info_of("T")
        eval_ok(session, "import b::{T}")

        assert alone is not None
        assert session.info_of("T") == alone

    def test_info_of_a_declaration_beneath_an_applied_owner_member_reads_as_its_type(
        self,
    ) -> None:
        """Type arguments on an owner never instantiate a declaration nested beneath its member."""
        session = repl_session(default_stdlib=False)
        for entry in (
            "enum Slot[T]\n  | Filled(value: T)\n  | Empty",
            "scope Slot\n\n  scope Filled\n    record X\n      a: int\n  end Filled\nend Slot",
        ):
            assert session.eval_entry(entry).ok

        applied = session.info_of("Slot[int]::Filled::X")
        plain = session.info_of("Slot::Filled::X")

        assert applied is not None
        assert plain is not None
        assert plain.startswith("Slot::Filled::X is a record type.")
        assert applied == plain.replace("Slot::Filled::X", "Slot[int]::Filled::X", 1)

    def test_info_of_an_alias_member_matches_its_applied_owner(self, tmp_path: Path) -> None:
        """A member selected through an alias has the signature of its applied owner's member."""
        session = _session_over(
            tmp_path,
            {"lib": "enum Slot[T]\n  | Filled(value: T)\n  | Empty\n\ntype O = Slot[int]\n"},
        )
        for entry in (
            "import lib",
            "use lib::{O}",
            "enum Src[T]\n  | Mem(v: T)\n  | Nil",
            "type C = Src[int]\ntype Rows[A] = Src[array[A]]",
        ):
            eval_ok(session, entry)

        for spelling, owner in (
            ("C::Mem", "Src[int]::Mem"),
            ("Rows[text]::Mem", "Src[array[text]]::Mem"),
            ("O::Filled", "lib::Slot[int]::Filled"),
            ("lib::O::Filled", "lib::Slot[int]::Filled"),
        ):
            selected, applied = session.info_of(spelling), session.info_of(owner)
            assert selected is not None
            assert applied is not None
            assert selected.replace(spelling, "N") == applied.replace(owner, "N")

    def test_info_does_not_retain_state_a_later_query_could_collide_with(
        self, tmp_path: Path
    ) -> None:
        """A later, identically shaped query resolves its own owner.

        Regression test: ``:info`` resolves an ad-hoc parse seeded at the
        session's current node-id counter without advancing it, so two
        differently owned, identically-shaped queries land their qualifier
        chains on the same ad-hoc node ids. A query used to record its own
        qualifier's resolved identity directly into the retained environment
        under that id, so a later, differently owned query reading the same
        id back got the wrong owner. The two queries below are shaped alike
        (``Owner[T]::Member``) but resolve through different routes -- the
        first through a module's short route, the second through another
        module's full path. The second answer is compared against the same
        query's answer in a fresh session with the same imports, so a stale
        collision would show up as a mismatch.
        """
        modules = {
            "pkg/lib": "enum SlotA[T]\n  | FilledA(value: T)\n  | EmptyA\n",
            "pkg/other": "enum SlotB[T]\n  | FilledB(value: T)\n  | EmptyB\n",
        }
        session, fresh = (_session_over(tmp_path, modules) for _ in range(2))
        for opened in (session, fresh):
            eval_ok(opened, "import pkg/lib\nimport pkg/other")
        query = "pkg/other::SlotB[text]::FilledB"

        assert "FilledA" in _info(session, "lib::SlotA[int]::FilledA")
        assert _info(session, query) == _info(fresh, query)

    def test_info_reports_a_qualified_imported_record_or_alias(self, tmp_path: Path) -> None:
        """A module-qualified name resolves exactly as its unqualified use does."""
        session = _session_over(tmp_path, {"lib": "record Point\n  x: int\n\ntype P = Point\n"})
        eval_ok(session, "import lib")
        eval_ok(session, "use lib::{P, Point}")

        for name in ("P", "Point", "lib::P", "lib::Point"):
            assert session.info_of(name) is not None, name

    def test_an_unimported_module_route_is_reported_as_a_route_by_entry_and_info(self) -> None:
        session = repl_session(default_stdlib=False)
        entry = session.eval_entry("std/fs")
        assert entry.failure is not None

        with pytest.raises(AglSyntaxError) as raised:
            session.info_of("std/fs")

        assert type(raised.value) is type(entry.failure)
        assert "std/fs" in str(raised.value)

    def test_an_exception_is_shown_as_its_declaration(self) -> None:
        session = repl_session(default_stdlib=False)
        root = render_mod.render_entry_result(session.eval_entry("Exception"), echo=True)
        eval_ok(session, "exception Boom\n  msg: text")
        eval_ok(session, "exception Bam extends Boom\n  n: int")

        assert root is not None
        assert "extends" not in root
        assert "message" in root
        assert "exception Boom extends Exception\n    msg: text" in _info(session, "Boom")
        bam = _info(session, "Bam")
        assert "exception Bam extends Boom\n    n: int" in bam
        assert "msg" not in bam
        assert session.type_of('Boom(message = "m", msg = "x")') == (
            "exception Boom extends Exception\n  msg: text"
        )

    def test_info_shows_field_docs_above_their_fields(self) -> None:
        session = repl_session(default_stdlib=False)
        source = (
            'record R\n  @doc("the a")\n  a: int\n'
            '  @doc("""\n    multi\n    line\n  """)\n  b: text\n'
            '\nexception E\n  @doc("the code")\n  code: int\n'
            '\nenum En\n  | @doc("first") A\n'
            '      @doc("x doc")\n      x: int\n      y: int\n  | B\n'
        )
        assert session.eval_entry(source).ok

        record = session.info_of("R")
        exception = session.info_of("E")
        enum = session.info_of("En")

        assert record is not None and exception is not None and enum is not None
        assert '    @doc("the a")\n    a: int' in record
        assert "multi\n" in record and "    b: text" in record
        assert '    @doc("the code")\n    code: int' in exception
        assert (
            '| @doc("first") A\n        @doc("x doc")\n        x: int\n        y: int\n    | B'
            in enum
        )

    def test_an_extending_exception_is_shown_with_a_base_that_resolves(
        self, tmp_path: Path
    ) -> None:
        """The declaration ``:info`` prints evaluates again under another name."""
        for module, base in (("ex", "Boom"), ("other-ex", "Crash")):
            (tmp_path / f"{module}.agl").write_text(f"exception {base}\n  n: int\n")
        session = ReplSession(cwd=tmp_path)
        session.open()

        for name, setup, declaration in (
            ("E", "import ex\ntype Bang = ex::Boom", "exception E extends Bang"),
            ("Bare", "import other-ex::{Crash}", "exception Bare extends Crash"),
            (
                "Scoped",
                "scope sc\n  exception Inner\nend sc\n\ntype Top = sc::Inner",
                "exception Scoped extends Top",
            ),
            ("Mine", "import std/fs::{FsError}", "exception Mine extends FsError\n  code: int"),
        ):
            eval_ok(session, setup)
            eval_ok(session, declaration)
            lines = _info(session, name).splitlines()
            start = next(i for i, line in enumerate(lines) if "extends" in line)
            fields = [line for line in lines[start + 1 :] if line.startswith("      ")]
            shown = "\n".join([lines[start].strip(), *fields])
            eval_ok(session, shown.replace(name, f"Again-{name}", 1))

        eval_ok(session, "scope tc\n  exception Inner\n  exception E extends Inner\nend tc")
        shown = next(line for line in _info(session, "tc::E").splitlines() if "extends" in line)
        assert shown.strip() == "exception tc::E extends Inner"

    def test_info_reports_and_locates_a_type_definition(self) -> None:
        session = repl_session(default_stdlib=False)
        for name, kind, declaration in (
            ("Point", "a record", "record Point\n  x: int\n  y: int"),
            ("E", "an enum", "enum E\n  | A\n  | B"),
            ("Box", "a generic record", "record Box[T]\n  value: T"),
        ):
            eval_ok(session, f"let pad = 0\n{declaration}")

            text = _info(session, name)

            shown = declaration.replace("\n", "\n  ")
            assert text.startswith(f"{name} is {kind} type.\nType:\n  {shown}")
            assert text.endswith("\nLocation: <repl>:2:1")

        eval_ok(session, "type Count = int\ntype Rows[A] = array[A]")
        assert _info(session, "Count") == "Count is a type alias.\nType:\n  type Count = int"
        assert "type Rows[A] = array[A]" in _info(session, "Rows")

    def test_info_rejects_a_spelling_that_is_no_name(self) -> None:
        session = repl_session(default_stdlib=False)

        for spelling in ("Count::", "()"):
            assert session.info_of(spelling) is None, spelling
        for spelling in ("(", "no/such", "/no/such"):
            with pytest.raises(AglSyntaxError):
                session.info_of(spelling)
        for command in (":info", ":info ()"):
            # A plain notice, never a description of a declaration.
            outcome = meta_mod.dispatch_meta(command, _session_ctx(session))
            assert outcome.text is not None
            assert not outcome.highlight_as_agl
        assert "is a" not in _info(session, "lib()")
        assert "is a scope" not in _info(session, "nope::deeper")

    def test_info_reports_the_static_type_of_an_imported_value(self) -> None:
        session = repl_session(default_stdlib=False)
        assert session.eval_entry("import std/config").ok

        outcome = meta_mod.dispatch_meta(":info std/config::strict-json", _session_ctx(session))

        assert outcome.text is not None
        assert outcome.text == "std/config::strict-json is a value.\nType:\n  bool"


class TestInfoDocs:
    """``:info`` shows ``@doc`` prose of declarations and ``@!doc`` prose of modules and regions."""

    def test_documented_declarations_show_their_doc_above_the_code(self) -> None:
        session = repl_session()
        eval_ok(
            session,
            '@doc("Adds.")\ndef add(x: int) -> int = x\n'
            '@doc("Counter.")\nvar count = 1\n'
            '@doc("A point.")\nrecord Point\n  x: int\n'
            '@doc("Whole.")\ntype Whole = int\n'
            '@doc("Ready state.")\nenum State = | Ready\n'
            '@doc("Boom.")\nexception Boom extends Exception\n'
            '@doc("""\n  First "line".\n\n  Second.\n""")\nlet x = 1\n'
            "def plain() -> int = 1",
        )

        for name, shown in (
            ("add", '  @doc("Adds.")\n  def add(x: int) -> int'),
            ("count", '  @doc("Counter.")\n  var count'),
            ("Point", '  @doc("A point.")\n  record Point'),
            ("Whole", '  @doc("Whole.")\n  type Whole = int'),
            ("State", '  @doc("Ready state.")\n  enum State'),
            ("Boom", '@doc("Boom.")'),
            ("x", '  @doc("""\n    First \\"line\\".\n\n    Second.\n  """)\n  let x'),
            ("ask-request", '@doc("Build an agent request'),
        ):
            assert shown in _info(session, name)
        assert "@doc" not in _info(session, "plain")

    def test_module_is_described_by_each_spelling_its_imports_give_it(self, tmp_path: Path) -> None:
        plain = "def f() -> int = 1\n"
        session = _session_over(
            tmp_path,
            {
                "pkg/lib": f'@!doc("Library helpers.")\n\n{plain}',
                "bare": plain,
                "absent": plain,
                "a/twin": f'@!doc("Doc a.")\n{plain}',
                "b/twin": f'@!doc("Doc b.")\n{plain}',
                "sub": plain,
                "sub/below": plain,
                "sup/beneath": plain,
                "inner": plain,
                "deep/owner": f"record R\n  x: int\n\nscope R\n  {plain}end R\n",
            },
        )
        eval_ok(
            session,
            "import pkg/lib\nimport bare\nimport std/fs\nimport a/twin\nimport b/twin\n"
            "import sub/*\nimport sup/* as S\nimport deep/owner",
        )
        eval_ok(session, "scope w\n  import inner\nend w")

        documented = '  @!doc("Library helpers.")\n  module pkg/lib'
        for spelling in ("lib", "pkg/lib"):
            text = _info(session, spelling)
            assert text.startswith(f"{spelling} is a module.")
            assert documented in text
        for spelling, module in (
            ("bare", "bare"),
            ("fs", "std/fs"),
            ("below", "sub/below"),
            ("/sub/below", "sub/below"),
            ("sub", "sub"),
            ("S", "sup/beneath"),
            ("inner", "inner"),
        ):
            assert f"module {module}\n" in _info(session, spelling) + "\n", spelling
        assert "@!doc" not in _info(session, "bare")
        twins = _info(session, "twin")
        assert twins.splitlines()[0] == "twin names two modules."
        for shown in ("module a/twin", "module b/twin", "Doc a.", "Doc b."):
            assert shown in twins
        for spelling in ("absent", "beneath"):
            assert "is a module" not in _info(session, spelling)
        for spelling in ("owner::R", "deep/owner::R"):
            assert "is a constructor" in _info(session, spelling)

        eval_ok(session, "import pkg/lib as renamed")
        text = _info(session, "renamed")
        assert text.startswith("renamed is a module.")
        assert documented in text
        assert "is a module" not in _info(session, "lib")

    def test_every_source_reaching_a_qualifier_is_described_and_highlighted(
        self, tmp_path: Path
    ) -> None:
        """A module alias and a session region of one spelling are both reachable."""
        session = _session_over(tmp_path, {"lib": '@!doc("The library.")\n\ndef f() -> int = 1\n'})
        eval_ok(session, "import lib as L")
        eval_ok(session, 'scope L\n  @!doc("Mine.")\n  def g() -> int = 1\nend L')

        outcome = meta_mod.dispatch_meta(":info L", _session_ctx(session))

        assert outcome.text is not None
        code = [outcome.text[start:end] for start, end in outcome.agl_ranges[1:]]
        assert len(code) == 2
        assert any("module lib" in part and "The library." in part for part in code)
        assert any("scope L" in part and "Mine." in part for part in code)

    def test_every_emitted_section_label_is_highlightable(self) -> None:
        from typing import get_args

        from agnette.agl.repl.info_sections import SECTION_LABELS, SectionLabel

        assert set(SECTION_LABELS) == set(get_args(SectionLabel.__value__))

    def test_region_is_described_by_each_spelling_that_reaches_it(self, tmp_path: Path) -> None:
        """Regression: ``:info`` ignored the regions an import or use brings in unqualified."""

        def region(path: str, doc: str) -> str:
            return f'scope {path}\n  @!doc("{doc}")\n  def helper() -> int = 1\nend {path}\n'

        session = _session_over(
            tmp_path,
            {
                "qualified": region("Hidden", "Qualified."),
                "glob": region("Globbed", "Globbed."),
                "selected": region("Selected", "Selected."),
                "used": region("Used", "Used."),
                "nested": region("c::d", "Nested."),
                "beside": region("Both", "Library."),
            },
        )
        eval_ok(
            session,
            "import qualified\nimport glob::*\nimport selected::{Selected}\nimport used\n"
            "import nested::*\nimport beside",
        )
        eval_ok(session, "use used::Used")
        eval_ok(session, region("a::b", "Inner."))
        eval_ok(session, region("Both", "Mine.") + region("beside::Both", "Beside."))

        for spelling, path, doc in (
            ("a::b", "a::b", "Inner."),
            ("qualified::Hidden", "Hidden", "Qualified."),
            ("Globbed", "Globbed", "Globbed."),
            ("Selected", "Selected", "Selected."),
            ("Used", "Used", "Used."),
            ("c::d", "c::d", "Nested."),
            ("Both", "Both", "Mine."),
        ):
            text = _info(session, spelling)
            assert text.startswith(f"{spelling} is a scope.")
            assert f'  @!doc("{doc}")\n  scope {path}' in text
            assert text.count("@!doc") == 1
            eval_ok(session, f"{spelling}::helper()")
        outer = _info(session, "a")
        assert "scope a" in outer
        assert "@!doc" not in outer
        assert "is a scope" not in _info(session, "Hidden")
        both = _info(session, "beside::Both")
        assert "Library." in both
        assert "Beside." in both

    def test_inner_attributes_of_a_retained_region_do_not_reach_later_entries(self) -> None:
        """Regression: a retained scoped import kept its region's ``@!doc`` and ``@!allow``."""
        session = repl_session(default_stdlib=False)
        entry = 'scope s\n  @!doc("v %{n}")\n  import std/text\n  let n = "1"\nend s'
        assert session.eval_entry(entry).ok

        assert session.eval_entry("1 + 1").ok
        assert session.eval_entry("2 + 2").ok
        assert '@!doc("v 1")' in _info(session, "s")

    @pytest.mark.parametrize("default_stdlib", [False, True])
    def test_an_item_less_entry_runs_nothing(self, default_stdlib: bool) -> None:
        """Regression: an entry with no items crashed echo classification without the prelude."""
        session = repl_session(default_stdlib=default_stdlib)
        for check_only in (False, True):
            for source in ("", "# c\n", '@!doc("x")\n', '@!allow("tab-indentation")\n'):
                result = session.eval_entry(source, check_only=check_only)
                assert result.ok, source
                assert result.kind == "statement"
                echoed = render_mod.render_entry_result(result, echo=True)
                # Only the unused documentation is warned about.
                assert (echoed is None) == (not source.startswith("@!doc")), source
            for source in (
                '@!bogus("x")\n',
                "@!doc(1)\n",
                '@!doc("a")\n@!doc("b")\n',
                '@!allow("no-such")\n',
                "@!doc(nope)\n",
            ):
                assert not session.eval_entry(source, check_only=check_only).ok, source

    def test_reset_forgets_session_regions_and_docs(self) -> None:
        session = repl_session(default_stdlib=False)
        assert session.eval_entry('scope r\n  @!doc("R.")\n  def g() -> int = 1\nend r').ok
        assert session.eval_entry('@doc("Adds.")\ndef add(x: int) -> int = x').ok
        session.reset()
        assert session.eval_entry("def add(x: int) -> int = x").ok

        assert "is a scope" not in _info(session, "r")
        assert "@doc" not in _info(session, "add")


class TestInfoAsEntry:
    """``:info`` reports exactly what an entry spelling the same name would see."""

    def test_info_answers_before_the_first_entry(self) -> None:
        session = ReplSession()
        for name in ("print", "Some", "Option"):
            text = session.info_of(name)

            assert text is not None
            assert text.startswith(f"{name} is ")

    def test_info_resolves_anchored_spellings_as_an_entry_does(self) -> None:
        session = repl_session(default_stdlib=False)
        eval_ok(session, "def f() -> int = 1")
        eval_ok(session, 'scope D\n  @!doc("S")\n  def z() -> int = 1\nend D')

        for name, kind in (("::f", "function"), ("::D", "scope"), ("::D::z", "function")):
            assert f"is a {kind}." in _info(session, name)

    def test_info_reports_the_verdict_an_entry_gets_for_a_hidden_name(self, tmp_path: Path) -> None:
        """A bare hidden scope or type reads as a qualifier, a hidden declaration as undefined."""
        session = _session_over(
            tmp_path,
            {
                "function": "def hidden-f() -> int = 2\n",
                "binding": "let hidden-v = 1\n",
                "region": "scope D\n  def c() -> int = 1\nend D\n\ndef c() -> int = 2\n",
                "nominal": "record T\n  a: int\n",
                "renaming": "type TA = int\n",
                "qualified-function": "def c() -> int = 2\n",
                "qualified-region": "scope Q\n  def c() -> int = 1\nend Q\n",
                "anchored": "let v = 1\n",
            },
        )
        eval_ok(
            session,
            "import function::* hiding hidden-f\nimport binding::* hiding hidden-v\n"
            "import region::* hiding D\nimport nominal::* hiding T\n"
            "import renaming::* hiding TA\nimport qualified-function hiding c\n"
            "import qualified-region hiding Q\nimport anchored hiding v\n"
            "import std/prelude::* hiding Option",
        )
        for name, entry in (
            ("hidden-f", "hidden-f"),
            ("hidden-v", "hidden-v"),
            ("D::c", "D::c()"),
            ("D::c::x", "D::c::x"),
            ("T::x", "T::x"),
            ("T", "T::x"),
            ("D", "D::c"),
            ("qualified-function::c", "qualified-function::c"),
            ("qualified-region::Q::c", "qualified-region::Q::c()"),
            ("qualified-region::Q", "qualified-region::Q::c()"),
            ("::v", "::v"),
        ):
            result = session.eval_entry(entry)
            assert result.failure is not None
            with pytest.raises(AglError) as raised:
                session.info_of(name)
            assert type(raised.value) is type(result.failure), name

        for name in ("D", "T", "TA", "Option"):
            with pytest.raises(HiddenMemberError) as hidden:
                session.info_of(name)
            assert str(hidden.value).startswith(f"'{name}'")
            span = hidden.value.span
            assert span is not None
            assert name[span.start_offset : span.end_offset] == name


class TestInfoDocsAfterRedeclaration:
    """``:info`` shows the doc of the declaration a name reaches now."""

    def test_redeclaring_replaces_the_superseded_doc(self) -> None:
        documented = '@doc("Alpha")\n'
        session = repl_session(default_stdlib=False)
        for first, second in (
            ("def f() -> int = 1", "def f() -> int = 2"),
            ("let v = 1", "let v = 2"),
            ("type t = int", "type t = bool"),
            ("def g() -> int = 1", '@doc("Beta")\ndef g() -> int = 2'),
        ):
            eval_ok(session, documented + first)
            eval_ok(session, second)
        eval_ok(session, f"{documented}def kept() -> int = 1")
        assert not session.eval_entry('@doc("Beta")\ndef kept() -> int = "x"').ok

        docs = {
            name: [doc for doc in ("Alpha", "Beta") if doc in _info(session, name)]
            for name in ("f", "v", "t", "g", "kept")
        }

        assert docs == {"f": [], "v": [], "t": [], "g": ["Beta"], "kept": ["Alpha"]}


class TestBindings:
    def test_bindings_empty(self) -> None:
        for name in (":bindings", ":env"):
            outcome = meta_mod.dispatch_meta(name, _session_ctx())
            assert outcome.text == "No bindings."

    def test_bindings_lists_with_types_and_values(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 5")
        s.eval_entry('let g = "hi"')
        outcome = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert outcome.text is not None
        assert "x : int = 5" in outcome.text
        assert 'g : text = "hi"' in outcome.text

    def test_bindings_spell_a_superseded_type_apart(self) -> None:
        s = repl_session(default_stdlib=False)
        for entry in ("record P\n  x: int", "let v = P(x = 1)", "record P\n  y: int"):
            assert s.eval_entry(entry).ok
        outcome = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert outcome.text is not None
        assert "v : P#1" in outcome.text

    def test_env_alias_same_as_bindings(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 5")
        out_b = meta_mod.dispatch_meta(":bindings", _session_ctx(s)).text
        out_e = meta_mod.dispatch_meta(":env", _session_ctx(s)).text
        assert out_b == out_e


class TestSet:
    def test_set_echo_off_then_on_toggles_ctx(self) -> None:
        ctx = _session_ctx()
        assert ctx.echo is True
        off = meta_mod.dispatch_meta(":set echo off", ctx)
        assert ctx.echo is False
        assert "off" in (off.text or "").lower()
        assert off.setting_change == ("echo", False)
        on = meta_mod.dispatch_meta(":set echo on", ctx)
        assert ctx.echo is True
        assert "on" in (on.text or "").lower()
        assert on.setting_change == ("echo", True)

    def test_set_echo_bad_state_is_rejected(self) -> None:
        ctx = _session_ctx()
        _assert_rejected(meta_mod.dispatch_meta(":set echo maybe", ctx), ctx)

    def test_set_echo_already_on_still_reports_the_change_to_persist(self) -> None:
        # Already on; setting it to "on" again live-changes nothing, but the
        # explicit command still reports its target for persistence.
        ctx = _session_ctx()
        outcome = meta_mod.dispatch_meta(":set echo on", ctx)
        assert ctx.echo is True
        assert outcome.setting_change == ("echo", True)

    def test_set_echo_unit_off_then_on_toggles_ctx(self) -> None:
        ctx = _session_ctx()
        assert ctx.echo_unit is False
        on = meta_mod.dispatch_meta(":set echo-unit on", ctx)
        assert ctx.echo_unit is True
        assert "on" in (on.text or "").lower()
        assert on.setting_change == ("echo-unit", True)
        off = meta_mod.dispatch_meta(":set echo-unit off", ctx)
        assert ctx.echo_unit is False
        assert "off" in (off.text or "").lower()
        assert off.setting_change == ("echo-unit", False)


class TestLoad:
    def test_load_runs_file_into_session(self, tmp_path: Path) -> None:
        src = tmp_path / "prog.agl"
        src.write_text("let x = 7\n")
        s = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))
        assert outcome.text is not None
        assert "x : int = 7" in outcome.text
        # The binding persisted into the session.
        assert any(n == "x" for n, _t, _v in s.bindings())

    def test_load_agent_call_fires_exactly_once(self, tmp_path: Path) -> None:
        src = tmp_path / "agent.agl"
        src.write_text('let r = ask """do it"""\n')
        agent = _CountingAgent("done")
        s = repl_session(agent_dispatcher=agent)
        meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))
        assert agent.calls == 1

    def test_load_missing_file_clean_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "nope.agl"
        outcome = meta_mod.dispatch_meta(f":load {missing}", _session_ctx())
        assert outcome.text is not None
        assert outcome.text.startswith("error:")
        assert str(missing) in outcome.text
        assert outcome.quit is False

    def test_load_undecodable_file_clean_error(self, tmp_path: Path) -> None:
        binary = tmp_path / "bin.agl"
        binary.write_bytes(b"\xff\xfe")
        outcome = meta_mod.dispatch_meta(f":load {binary}", _session_ctx())
        assert outcome.text is not None
        assert outcome.text.startswith("error:")
        assert outcome.quit is False

    def test_load_empty_arg_is_rejected(self) -> None:
        ctx = _session_ctx()
        _assert_rejected(meta_mod.dispatch_meta(":load", ctx), ctx)

    def test_load_renders_each_statement(self, tmp_path: Path) -> None:
        # Multiple statements load incrementally; each statement's echo surfaces.
        src = tmp_path / "multi.agl"
        src.write_text("let a = 1\nlet b = 2\n")
        s = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))
        assert outcome.text is not None
        assert "a : int = 1" in outcome.text
        assert "b : int = 2" in outcome.text

    def test_load_halts_at_first_error(self, tmp_path: Path) -> None:
        src = tmp_path / "halt.agl"
        src.write_text("let a = 1\nlet z: decimal = 1 / 0\nlet b = 99\n")
        s = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))
        assert outcome.text is not None
        # The failing statement's error surfaced; the unreached one did not run.
        assert "exception" in outcome.text.lower()
        names = {n for n, _t, _v in s.bindings()}
        assert names == {"a"}

    def test_load_empty_file_benign_note(self, tmp_path: Path) -> None:
        src = tmp_path / "empty.agl"
        src.write_text("# only a comment\n")
        s = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))
        assert outcome.text is not None
        assert str(src) in outcome.text
        assert s.bindings() == []


class TestSave:
    def test_save_round_trips_source(self, tmp_path: Path) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 1")
        s.eval_entry("let y = 2")
        out = tmp_path / "out.agl"
        outcome = meta_mod.dispatch_meta(f":save {out}", _session_ctx(s))
        assert str(out) in (outcome.text or "")
        assert out.read_text() == s.dump_source()
        # The saved source replays into a fresh session.
        s2 = repl_session(default_stdlib=False)
        assert all(r.ok for r in s2.load_file(out))

    def test_save_load_round_trips_redefinition(self, tmp_path: Path) -> None:
        # A transcript containing a redefinition must round-trip through
        # :save -> :load (each statement loads as its own entry, so the second
        # `let x` shadows rather than being a duplicate-declaration error).
        s = repl_session(default_stdlib=False)
        s.eval_entry("let x = 1")
        s.eval_entry("let x = 2")
        out = tmp_path / "redef.agl"
        meta_mod.dispatch_meta(f":save {out}", _session_ctx(s))

        s2 = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {out}", _session_ctx(s2))
        # No error surfaced and x reloaded as the shadowed value 2.
        assert "line" not in (outcome.text or "")
        assert "x : int = 2" in (outcome.text or "")
        vals = {n: v for n, _t, v in s2.bindings()}
        assert isinstance(vals["x"], IntValue)
        assert vals["x"].value == 2

    def test_save_empty_arg_is_rejected(self) -> None:
        ctx = _session_ctx()
        _assert_rejected(meta_mod.dispatch_meta(":save", ctx), ctx)

    def test_save_unwritable_path_clean_error(self, tmp_path: Path) -> None:
        # A path whose parent directory does not exist cannot be written.
        bad = tmp_path / "missing_dir" / "out.agl"
        outcome = meta_mod.dispatch_meta(f":save {bad}", _session_ctx())
        assert outcome.text is not None
        assert outcome.text.startswith("error:")
        assert str(bad) in outcome.text
        assert not bad.exists()
        assert outcome.quit is False


class TestTheme:
    def test_no_arg_reports_current_theme(self) -> None:
        ctx = _ctx()
        ctx.theme = "dark"
        outcome = meta_mod.dispatch_meta(":theme", ctx)
        assert outcome.text is not None
        assert "dark" in outcome.text

    def test_switch_to_light(self) -> None:
        ctx = _ctx()
        outcome = meta_mod.dispatch_meta(":theme light", ctx)
        assert ctx.theme == "light"
        assert outcome.text is not None
        assert "light" in outcome.text
        assert outcome.setting_change == ("theme", "light")

    def test_switch_to_dark(self) -> None:
        ctx = _ctx()
        ctx.theme = "light"
        meta_mod.dispatch_meta(":theme dark", ctx)
        assert ctx.theme == "dark"

    def test_switch_to_auto(self) -> None:
        ctx = _ctx()
        meta_mod.dispatch_meta(":theme auto", ctx)
        assert ctx.theme == "auto"

    def test_switch_to_same_theme_still_reports_the_change_to_persist(self) -> None:
        ctx = _ctx()
        ctx.theme = "dark"
        outcome = meta_mod.dispatch_meta(":theme dark", ctx)
        assert outcome.setting_change == ("theme", "dark")

    def test_unknown_theme_returns_error(self) -> None:
        ctx = _ctx()
        outcome = meta_mod.dispatch_meta(":theme neon", ctx)
        assert outcome.text is not None
        assert "neon" in outcome.text
        assert ctx.theme == "auto"  # unchanged
        assert outcome.setting_change is None

    def test_theme_in_help(self) -> None:
        outcome = meta_mod.dispatch_meta(":help", _ctx())
        assert outcome.text is not None
        assert ":theme" in outcome.text

    def test_theme_in_meta_command_names(self) -> None:
        assert ":theme" in meta_mod.meta_command_names()


# ---------------------------------------------------------------------------
# nominal value rendering (record/enum in AgL form and declaration order)
# ---------------------------------------------------------------------------


class TestNominalRenderingEcho:
    """Verify REPL echo renders records and enums in AgL form / declaration order."""

    def test_record_binding_keeps_declaration_order(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("record Point\n  y: int\n  x: int")
        r = s.eval_entry("let p = Point(x = 1, y = 2)")

        assert r.ok
        assert render_mod.render_entry_result(r, echo=True) == (
            "p : Point = Point(\n  y = 2,\n  x = 1\n)"
        )
        outcome = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert outcome.text is not None
        assert "p : Point = Point(\n  y = 2,\n  x = 1\n)" in outcome.text

    def test_enum_binding_echoes_qualified_value(self) -> None:
        s = repl_session(default_stdlib=False)
        s.eval_entry("enum Outcome\n  | Partial(left: int)\n  | Done")
        r = s.eval_entry("let o = Outcome::Partial(left = 7)")

        assert r.ok
        assert render_mod.render_entry_result(r, echo=True) == (
            "o : Outcome::Partial = Outcome::Partial(\n  left = 7\n)"
        )
        outcome = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert outcome.text is not None
        assert "Outcome::Partial(\n  left = 7\n)" in outcome.text

    def test_percent_interpolation_marker_in_text_binding_renders_in_bindings(self) -> None:
        s = repl_session(default_stdlib=False)
        r = s.eval_entry(r'let t = "a\%{b}"')

        assert r.ok
        outcome = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert outcome.text is not None
        assert r"a\%{b}" in outcome.text

    def test_load_persists_record_binding_for_bindings_rendering(self, tmp_path: Path) -> None:
        src = tmp_path / "rec.agl"
        src.write_text("record Point\n  y: int\n  x: int\nlet p = Point(x = 1, y = 2)\n")
        s = repl_session(default_stdlib=False)
        outcome = meta_mod.dispatch_meta(f":load {src}", _session_ctx(s))

        assert outcome.text == "Point declared\np : Point = Point(\n  y = 2,\n  x = 1\n)"
        bindings = meta_mod.dispatch_meta(":bindings", _session_ctx(s))
        assert bindings.text is not None
        assert "Point(\n  y = 2,\n  x = 1\n)" in bindings.text


class TestScopedDeclarationEcho:
    """A declaration echoes the scope it landed in."""

    def test_a_declaration_echoes_its_full_path(self) -> None:
        session = repl_session(default_stdlib=False)
        for entry, echoed in (
            ("scope Region\n  def twice(x: int) -> int = x * 2\nend Region", "Region declared"),
            ("scope Empty\nend Empty", "Empty declared"),
            (
                "scope Outer::Inner\n  def value() -> int = 1\nend Outer::Inner",
                "Outer::Inner declared",
            ),
            (
                "scope Around\n  def value() -> int = 1\n\n  scope Inner\n  end Inner\nend Around",
                "Around declared",
            ),
            ("def Tools::twice(x: int) -> int = x * 2", "Tools::twice declared"),
            ("record Tools::Pair\n  left: int\n  right: int", "Tools::Pair declared"),
            ("record Pair\n  left: int\n  right: int", "Pair declared"),
            ("exception Boom extends Exception\n  code: int", "Boom declared"),
            ("use Tools::*", None),
        ):
            result = eval_ok(session, entry)
            assert render_mod.render_entry_result(result, echo=True) == echoed
