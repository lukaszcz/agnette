"""Deep recursion raises a *catchable* AgL ``RecursionError``, never a host crash.

The tree-walker consumes several Python stack frames per AgL call, so without
intervention a deep recursion (especially the non-tail shape, where the
recursive call is an operand and its frame stays live) hits Python's own
recursion limit and escapes as an uncaught Python ``RecursionError`` before the
AgL ``max_call_depth`` guard ever fires. ``IrInterpreter.run`` raises Python's
limit so the AgL guard governs, and converts any Python ``RecursionError`` that
still escapes (its limit is capped) into the same catchable AgL exception.

The static passes need the same contract for a different reason: they recurse
over the syntax tree, so source nested deeply enough exhausts the stack before
any pass can report anything.  ``frontend_recursion_boundary`` converts that
into an ordinary pre-execution diagnostic for every pass the pipeline and the
REPL drive.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import pytest

from agnette.agl.diagnostics import AglError, Diagnostic, format_diagnostic
from agnette.agl.eval import ir_interpreter
from agnette.agl.pipeline import PipelineDriver, RunResult
from agnette.agl.recursion import NestingTooDeepError, frontend_recursion_boundary
from agnette.agl.repl.meta import MetaContext, dispatch_meta
from agnette.agl.repl.session import ReplSession
from agnette.agl.runtime.request import AgentCancelled
from agnette.agl.semantics.values import IntValue
from tests._agl_helpers import run_inline_code
from tests.agl.ir_harness import RaisingAgent, run_inline_ir

pytestmark = pytest.mark.own_thread

# A non-tail recursive helper plus a variant guarded by a ``try``/``catch``.
_PRELUDE = """
def sum-to(n: int) -> int =
  if n == 0 => 0 else => n + sum-to(n - 1)

def guarded(d: int) -> int =
  try sum-to(d)
  catch RecursionError as e => e.limit
"""


def _run(initializer: str, *, depth: int, max_call_depth: int):
    # ``out`` is bound then used so the block ends in an expression, keeping
    # ``out`` a public binding the caller can inspect.
    source = f"{_PRELUDE}let depth: int = {depth}\nlet out: int = {initializer}\nprint(out)\n"
    driver = PipelineDriver(
        resolve_agent_spec=None, default_call_depth_limit=max_call_depth, get_sandbox_context=None
    )
    return run_inline_code(driver, source)


class TestGuardIsAuthoritative:
    """With the recursion limit raised, the AgL guard trips first and is catchable."""

    def test_non_tail_recursion_error_is_catchable(self) -> None:
        result = _run("guarded(depth)", depth=100_000, max_call_depth=300)
        assert result.ok, [d.message for d in result.diagnostics]
        assert result.bindings["out"] == IntValue(300)

    def test_uncaught_non_tail_recursion_surfaces_the_agl_exception(self) -> None:
        result = _run("sum-to(depth)", depth=100_000, max_call_depth=300)
        assert not result.ok
        assert result.error is not None
        assert result.error.type_name == "RecursionError"
        assert result.error.fields["limit"] == 300


_MEMBER_PRELUDE = """
trait Walk[A]
  def walk(self, n: int) -> int
  def walk-by-default(self, n: int, extra: int = 0) -> int

instance Walk[int]
  def walk(self, n) = if n == 0 => 0 else => n + self.walk(n - 1)
  def walk-by-default(self, n, extra) =
    if n == 0 => 0 else => n + self.walk-by-default(n - 1)
"""


class TestTraitMemberCallDepth:
    """A trait-member call is one activation, however it reaches the member's slot."""

    @pytest.mark.parametrize("member", ["walk", "walk-by-default"])
    def test_recursion_through_a_member_counts_one_activation_per_call(self, member: str) -> None:
        source = f"{_MEMBER_PRELUDE}let out: int = 0.{member}(200)\nprint(out)\n"
        driver = PipelineDriver(
            resolve_agent_spec=None, default_call_depth_limit=300, get_sandbox_context=None
        )
        result = run_inline_code(driver, source)
        assert result.ok, [d.message for d in result.diagnostics]
        assert result.bindings["out"] == IntValue(20100)

    @pytest.mark.parametrize("member_slot", ["", "increment = fn(n: int) => n + 1"])
    @pytest.mark.parametrize("limit", [1, 2])
    def test_inherited_and_supplied_members_have_the_same_depth(
        self, member_slot: str, limit: int
    ) -> None:
        source = f"""
trait Counter[A]
  def increment(n: A) -> int = 1

program def main() -> unit =
  let counter: Counter[int] = Counter({member_slot})
  print(counter.increment(0))
"""
        result, stdout = run_inline_ir(source, default_call_depth_limit=limit)
        if limit == 2:
            assert result.ok, (result.diagnostics, result.error)
            assert stdout == "1\n"
        else:
            assert result.error is not None, result.diagnostics
            assert result.error.type_name == "RecursionError"

    @pytest.mark.parametrize("member", ["walk", "walk-by-default"])
    def test_recursion_through_a_member_is_bounded(self, member: str) -> None:
        source = f"{_MEMBER_PRELUDE}let out: int = 0.{member}(100000)\nprint(out)\n"
        driver = PipelineDriver(
            resolve_agent_spec=None, default_call_depth_limit=300, get_sandbox_context=None
        )
        result = run_inline_code(driver, source)
        assert result.error is not None
        assert result.error.type_name == "RecursionError"


class TestPythonRecursionErrorBackstop:
    """When Python's (capped) limit is hit before the guard, it is still catchable.

    The cap is lowered so ``run`` cannot raise Python's limit high enough for the
    guard to be reached, forcing the deep recursion to hit Python's limit first —
    the pathological case the backstop exists for — at a shallow, fast depth.
    """

    @pytest.fixture(autouse=True)
    def _cap_recursion_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ir_interpreter, "_MAX_PYTHON_RECURSION_LIMIT", 1500)

    def test_backstop_recursion_error_is_catchable(self) -> None:
        result = _run("guarded(depth)", depth=1_000_000, max_call_depth=1_000_000)
        assert result.ok, [d.message for d in result.diagnostics]
        assert result.bindings["out"] == IntValue(1_000_000)

    def test_uncaught_backstop_recursion_error_surfaces_the_agl_exception(self) -> None:
        result = _run("sum-to(depth)", depth=1_000_000, max_call_depth=1_000_000)
        assert not result.ok
        assert result.error is not None
        assert result.error.type_name == "RecursionError"

    def test_finally_runs_after_a_backstop_recursion_error_in_the_body(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = (
            f'{_PRELUDE}try\n  try\n    let _ = sum-to(1000000)\n  finally =>\n    print("fin")\n'
            'catch RecursionError =>\n  print("handler")\n'
        )
        run = run_inline_ir(source, default_call_depth_limit=1_000_000, capture_stdout=False)
        assert run[0].ok
        assert capsys.readouterr().out.split() == ["fin", "handler"]

    def test_finally_runs_after_a_backstop_recursion_error_in_a_handler(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = (
            f'{_PRELUDE}try\n  try\n    raise Abort(message = "x")\n'
            "  catch Abort =>\n    let _ = sum-to(1000000)\n"
            '  finally =>\n    print("fin")\n'
            'catch RecursionError =>\n  print("handler")\n'
        )
        run = run_inline_ir(source, default_call_depth_limit=1_000_000, capture_stdout=False)
        assert run[0].ok
        assert capsys.readouterr().out.split() == ["fin", "handler"]

    def test_a_backstop_recursion_error_in_the_finally_becomes_the_agl_one(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = (
            f'{_PRELUDE}try\n  try\n    print("body")\n  finally =>\n    let _ = sum-to(1000000)\n'
            'catch RecursionError =>\n  print("handler")\n'
        )
        run = run_inline_ir(source, default_call_depth_limit=1_000_000, capture_stdout=False)
        assert run[0].ok
        assert capsys.readouterr().out.split() == ["body", "handler"]

    def test_a_pending_termination_survives_a_failing_finally_recursion_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even when building the AgL ``RecursionError`` itself overflows, no catch intercepts.

        Patching the builder is the only deterministic way to overflow at that exact
        point: real stack depth there varies with the host's frames.
        """

        def overflow(self: object) -> NoReturn:
            raise RecursionError

        monkeypatch.setattr(ir_interpreter.IrInterpreter, "_recursion_error", overflow)
        source = (
            f'{_PRELUDE}try\n  try\n    let _ = ask """x"""\n  finally =>\n'
            "    let _ = sum-to(1000000)\n"
            "catch _ =>\n  print(1)\n"
        )
        with pytest.raises(AgentCancelled):
            run_inline_ir(
                source,
                agent_dispatcher=RaisingAgent(KeyboardInterrupt()),
                default_call_depth_limit=1_000_000,
            )

    def test_backstop_during_a_repl_root_initializer_is_catchable(self) -> None:
        """A REPL session's root `let` runs as a module initializer, not a program invocation.

        Deep non-tail recursion there exercises the Python-``RecursionError``
        backstop in ``IrInterpreter.run``'s outer boundary (around every
        module initializer), distinct from the inner boundary around the
        invoked entry that the tests above cover.
        """
        session = ReplSession(default_call_depth_limit=1_000_000)
        defn = session.eval_entry(_PRELUDE)
        assert defn.ok, defn.diagnostics

        result = session.eval_entry("let out: int = sum-to(1000000)")
        assert not result.ok
        assert result.error is not None
        assert result.error.type_name == "RecursionError"


def _nested_parens(depth: int) -> str:
    return f"let x: int = {'(' * depth}1{')' * depth}\nprint(x)\n"


def _nested_type_args(depth: int) -> str:
    return f"let x: {'array[' * depth}int{']' * depth} = []\nprint(1)\n"


def _nested_calls(depth: int) -> str:
    return f"def f(n: int) -> int = n\nlet x: int = {'f(' * depth}1{')' * depth}\nprint(x)\n"


def _nested_if(depth: int) -> str:
    body = "0"
    for _ in range(depth):
        body = f"(if 1 == 1 => 1 else => {body})"
    return f"let x: int = {body}\nprint(x)\n"


def _nested_case(depth: int) -> str:
    body = "0"
    for _ in range(depth):
        body = f"(case 1 of | 0 => 0 | _ => {body})"
    return f"let x: int = {body}\nprint(x)\n"


def _operator_chain(terms: int) -> str:
    return f"let x: int = {'+'.join(['1'] * terms)}\nprint(x)\n"


def _check_source(source: str) -> RunResult:
    """Run every static frontend pass over *source* without executing it."""
    return run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None), source, check_only=True
    )


def _raise_recursion_error(*_args: object, **_kwargs: object) -> object:
    raise RecursionError("maximum recursion depth exceeded")


class TestFrontendNestingDegradesToDiagnostic:
    """Source too deeply nested for the frontend is a diagnostic, never a host crash.

    Which pass runs out of stack first depends on the shape — and, for any one
    shape, on how many frames the host already has on the stack — so these
    depths are chosen well past the shallowest cliff rather than at it.  The
    contract under test is shape- and pass-independent: whichever pass gives
    out, the user gets an ordinary pre-execution diagnostic.
    """

    @pytest.mark.parametrize(
        ("build", "depth"),
        [
            (_nested_parens, 600),
            (_nested_type_args, 600),
            (_nested_calls, 600),
            (_nested_if, 400),
            (_nested_case, 400),
            (_operator_chain, 1200),
        ],
        ids=["parens", "type-args", "calls", "if", "case", "operator-chain"],
    )
    def test_deep_nesting_reports_a_diagnostic(
        self, build: Callable[[int], str], depth: int
    ) -> None:
        assert _check_source(build(5)).ok
        result = _check_source(build(depth))
        assert not result.ok
        assert result.error is None
        assert len(result.diagnostics) == 1


def _sibling_scopes(count: int) -> str:
    members = "".join(
        f"  scope B{index}\n    def f() -> int = {index}\n  end B{index}\n"
        for index in range(count)
    )
    return f"scope A\n{members}end A\nprint(A::B7::f())\n"


def test_many_sibling_scopes_check_without_nesting_deeper() -> None:
    """Breadth is not nesting: scope paths are declared without a stack frame each."""
    result = _check_source(_sibling_scopes(400))
    assert result.ok, result.diagnostics


class TestEveryGuardedPassReportsStackExhaustion:
    """Each static pass the pipeline drives converts stack exhaustion on its own.

    A depth-based test only reaches whichever pass happens to give out first,
    which leaves the later passes' handling untested — that is exactly how
    lowering came to have no handler at all.  Injecting the failure at each pass
    boundary pins every one of them independently of the host's stack.
    """

    @pytest.mark.parametrize(
        ("module", "name"),
        [
            ("agnette.agl.modules.loader", "parse_entry_module"),
            ("agnette.agl.modules.loader", "build_repl_graph"),
            ("agnette.agl.scope.program", "resolve_program"),
            ("agnette.agl.typecheck.program", "check_program"),
            ("agnette.agl.lower", "lower_program"),
        ],
        ids=["parse", "module-load", "scope", "typecheck", "lower"],
    )
    def test_pass_stack_exhaustion_becomes_a_diagnostic(
        self, monkeypatch: pytest.MonkeyPatch, module: str, name: str
    ) -> None:
        monkeypatch.setattr(f"{module}.{name}", _raise_recursion_error)
        result = _check_source("print(1)\n")
        assert not result.ok
        assert result.error is None
        assert len(result.diagnostics) == 1
        assert result.error is None
        assert result.diagnostics
        assert all(isinstance(d, Diagnostic) for d in result.diagnostics)

    def test_repl_lowering_stack_exhaustion_becomes_a_diagnostic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = ReplSession()
        with monkeypatch.context() as patch:
            patch.setattr("agnette.agl.lower.lower_repl_program", _raise_recursion_error)
            assert session.eval_entry("let deep: int = 1 + 1").diagnostics
        # The failed entry rolled back cleanly: the session still evaluates.
        assert not session.eval_entry("1 + 1").diagnostics


class TestFrontendRecursionBoundary:
    """The frontend boundary converts Python's ``RecursionError`` into an AgL error."""

    def test_python_recursion_error_becomes_an_agl_error(self) -> None:
        def blow(n: int) -> int:
            return blow(n + 1)

        with pytest.raises(NestingTooDeepError) as excinfo:
            with frontend_recursion_boundary():
                blow(0)
        assert isinstance(excinfo.value, AglError)
        assert isinstance(excinfo.value.to_diagnostic(), Diagnostic)

    def test_other_errors_pass_through_unchanged(self) -> None:
        with pytest.raises(ValueError):
            with frontend_recursion_boundary():
                raise ValueError("unrelated")


class TestReplNestingDegradesToDiagnostic:
    """The REPL reports over-deep source the same way, without killing the session."""

    def test_deep_operator_chain_reports_a_diagnostic(self) -> None:
        session = ReplSession()
        result = session.eval_entry(f"let deep: int = {'+'.join(['1'] * 1200)}")
        assert result.diagnostics
        assert all(isinstance(d, Diagnostic) for d in result.diagnostics)
        # The session survives: an ordinary entry still evaluates afterwards.
        assert not session.eval_entry("1 + 1").diagnostics


DEEP_PARENS = "(" * 200 + "1" + ")" * 200
DEEP_TYPE = "array[" * 1500 + "int" + "]" * 1500


class TestReplQueriesReportNestingAsDiagnostic:
    """Entries, ``:type`` and ``:info`` report over-deep source without crashing."""

    @pytest.mark.parametrize("source", [DEEP_PARENS, DEEP_TYPE], ids=["parens", "type"])
    def test_entry_fails_with_nesting_too_deep(self, source: str) -> None:
        session = ReplSession()
        result = session.eval_entry(source)

        assert isinstance(result.failure, NestingTooDeepError)
        assert not session.eval_entry("1 + 1").diagnostics

    @pytest.mark.parametrize("source", [DEEP_PARENS, DEEP_TYPE], ids=["parens", "type"])
    def test_type_and_info_raise_nesting_too_deep(self, source: str) -> None:
        session = ReplSession()
        with pytest.raises(NestingTooDeepError):
            session.type_of(source)
        with pytest.raises(NestingTooDeepError):
            session.info_of(source)

    def test_meta_commands_show_a_diagnostic(self) -> None:
        """``:type`` and ``:info`` print the nesting diagnostic their query raises."""
        session = ReplSession()
        with pytest.raises(NestingTooDeepError) as raised:
            session.type_of(DEEP_PARENS)
        rendered = "\n".join(
            format_diagnostic(diagnostic, source_name=None)
            for diagnostic in raised.value.diagnostics()
        )
        ctx = MetaContext(session=session)
        for command in (":type", ":info"):
            assert dispatch_meta(f"{command} {DEEP_PARENS}", ctx).text == rendered

    def test_load_reports_a_deeply_nested_file(self, tmp_path: Path) -> None:
        source = tmp_path / "deep.agl"
        source.write_text(DEEP_PARENS, encoding="utf-8")
        session = ReplSession()

        results = session.load_file(source)

        assert [type(r.failure) for r in results] == [NestingTooDeepError]


@pytest.mark.parametrize("max_call_depth", [1000, 10])
def test_an_uncaught_exception_holding_a_deeply_nested_value_is_reported(
    max_call_depth: int,
) -> None:
    source = """\
enum Chain
  | Link(next: Chain)
  | End

exception Oops extends Exception
  chain: Chain

program def main() -> unit =
  var chain: Chain = Chain::End
  var i = 0
  while i < 3000 do
    chain := Chain::Link(chain)
    i := i + 1
  raise Oops(message = "deep", chain = chain)
"""
    driver = PipelineDriver(
        resolve_agent_spec=None,
        default_call_depth_limit=max_call_depth,
        get_sandbox_context=None,
    )

    result = run_inline_code(driver, source)

    assert result.error is not None, result.diagnostics
    assert result.error.type_name == "Oops"
    assert result.error.to_message().startswith("AgL exception: Oops(")
