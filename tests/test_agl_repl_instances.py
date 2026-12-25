"""Instances in the REPL: declared in one entry, used and superseded in later ones."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.nodes import IrExpr
from agnette.agl.modules.ids import ModuleId
from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue, TextValue
from tests._agl_helpers import repl_session_with_root
from tests.test_agl_repl_session import open_session

_SHOW = "trait Show[A]\n  def show(x: A) -> text"
_SHOW_INT = 'instance show-int: Show[int]\n  def show(x) = "i%{x}"'
_SHOW_ARRAY = (
    'instance show-array[A]{c: Show[A]}: Show[array[A]]\n  def show(x) = "[" ++ c.show(x[0]) ++ "]"'
)


def _session_with_show() -> ReplSession:
    session = open_session()
    assert session.eval_entry(_SHOW).ok
    return session


def test_named_instances_persist_across_entries() -> None:
    s = _session_with_show()

    declared = s.eval_entry(_SHOW_INT)
    parameterised = s.eval_entry(_SHOW_ARRAY)
    plain = s.eval_entry("show-int.show(3)")
    composed = s.eval_entry("show-array::{show-int}.show([4])")

    assert declared.ok, declared.diagnostics
    assert declared.kind == "declaration"
    assert parameterised.ok, parameterised.diagnostics
    assert plain.value == TextValue("i3")
    assert composed.value == TextValue("[i4]")


@pytest.mark.parametrize(
    "declaration",
    [
        'instance int: Show[int]\n  def show(x) = "i%{x}"',
        'instance def int: Show[int] = Show(show = fn(x: int) => "i%{x}")',
    ],
)
def test_an_instance_can_share_a_builtin_type_name(declaration: str) -> None:
    s = _session_with_show()
    declared = s.eval_entry(declaration)
    assert declared.ok, declared.diagnostics
    assert s.eval_entry("int.show(3)").value == TextValue("i3")


def test_a_root_binding_reads_an_instance_declared_earlier() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    bound = s.eval_entry("let shown = show-int.show(5)")
    read = s.eval_entry("shown")

    assert bound.ok, bound.diagnostics
    assert read.value == TextValue("i5")


def test_an_instance_value_reads_an_earlier_binding_and_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry("let base = 10").ok
    assert s.eval_entry(_SHOW_INT).ok

    lifted = s.eval_entry(
        "instance def lifted: Show[text] = Show(show = fn(x: text) => show-int.show(1) ++ x)"
    )
    big = s.eval_entry(
        'instance def big: Show[decimal] = Show(show = fn(x: decimal) => "%{x + base}")'
    )

    assert lifted.ok, lifted.diagnostics
    assert big.ok, big.diagnostics
    assert s.eval_entry('lifted.show("!")').value == TextValue("i1!")
    assert s.eval_entry("big.show(1.5)").value == TextValue("11.5")


def test_a_redeclared_named_instance_supersedes_the_earlier_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok
    assert s.eval_entry(_SHOW_ARRAY).ok

    redeclared = s.eval_entry('instance show-int: Show[int]\n  def show(x) = "new%{x}"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("show-int.show(1)").value == TextValue("new1")
    assert s.eval_entry("show-array::{show-int}.show([2])").value == TextValue("[new2]")


def test_an_unnamed_instance_is_declared_and_redeclared() -> None:
    s = _session_with_show()

    first = s.eval_entry('instance Show[int]\n  def show(x) = "a"')
    second = s.eval_entry('instance Show[int]\n  def show(x) = "b"')
    context = s.eval_entry('instance[A]{Show[A]} Show[array[A]]\n  def show(x) = "c"')

    assert first.ok, first.diagnostics
    assert second.ok, second.diagnostics
    assert context.ok, context.diagnostics
    assert s.eval_entry("1 + 1").value == IntValue(2)


def test_a_failing_instance_entry_leaves_no_declaration() -> None:
    s = _session_with_show()

    failed = s.eval_entry("instance show-int: Show[int]\n  def show(x) = x")
    later = s.eval_entry(_SHOW_INT)

    assert not failed.ok
    assert later.ok, later.diagnostics
    assert s.eval_entry("show-int.show(6)").value == TextValue("i6")


def test_an_instance_initialised_before_a_runtime_failure_is_kept() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry(
        'instance show-int: Show[int]\n  def show(x) = "new%{x}"\nlet boom = [1][9]'
    )

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("new1")


def test_an_instance_not_initialised_before_a_runtime_failure_keeps_the_earlier_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry(
        'let boom = [1][9]\ninstance show-int: Show[int]\n  def show(x) = "new%{x}"'
    )

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("i1")
    assert s.eval_entry(_SHOW_INT).ok


@pytest.mark.parametrize("constraint", ["Eq[A]", "Show[A]"])
def test_a_contextual_block_instance_survives_an_earlier_runtime_failure(constraint: str) -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry(
        f'let boom = [1][9]\ninstance[A]{{{constraint}}} Show[array[A]]\n  def show(x) = "array"'
    )

    assert failed.error is not None
    assert s.eval_entry("show([1])").value == TextValue("array")


def test_an_interrupted_import_can_replace_an_overlapping_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "kit.agl").write_text(
        "trait Display[A]\n  def display(x: A) -> text\n"
        'instance Display[int]\n  def display(x) = "i%{x}"\n'
    )
    worker = tmp_path / "worker.agl"
    record = "import kit::*\nrecord Box[T]\n  value: T\n"
    worker.write_text(
        record + 'instance[A] Display[Box[A]]\n  def display(x) = "old"\nlet pending = 0\n'
    )
    s = repl_session_with_root(tmp_path)
    original = IrInterpreter._eval_and_record_initializer
    worker_id = ModuleId(("worker",))
    interrupted = False

    # Module initializers are constant expressions, so no external boundary
    # runs inside one: simulate Ctrl-C at the worker's initializer directly.
    def interrupt(interp: IrInterpreter, module_id: ModuleId, node: IrExpr) -> None:
        nonlocal interrupted
        if module_id == worker_id:
            interrupted = True
            raise KeyboardInterrupt
        original(interp, module_id, node)

    with monkeypatch.context() as patch:
        patch.setattr(IrInterpreter, "_eval_and_record_initializer", interrupt)
        assert not s.eval_entry("import worker").ok
    assert interrupted

    worker.write_text(record + 'instance Display[Box[int]]\n  def display(x) = "new"\n')
    retried = s.eval_entry(
        "import kit::*\nimport worker\ndisplay(1) ++ display(worker::Box(value = 1))"
    )

    assert retried.ok, retried.diagnostics
    assert retried.value == TextValue("i1new")


def test_interrupted_import_does_not_leave_parse_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "worker.agl").write_text(
        "record Node\n  children: array[Node]\n"
        "instance Parse[Node]\n  def parse(source: text, origin) = Node(children = [])\n"
        'def read() -> array[Node] = parse::[array[Node]]("[]")\n'
        "let pending = 0\n"
    )
    s = repl_session_with_root(tmp_path)
    original = IrInterpreter._eval_and_record_initializer
    interrupted = False

    def interrupt(interp: IrInterpreter, module_id: ModuleId, node: IrExpr) -> None:
        nonlocal interrupted
        if module_id == ModuleId(("worker",)):
            interrupted = True
            raise KeyboardInterrupt
        original(interp, module_id, node)

    with monkeypatch.context() as patch:
        patch.setattr(IrInterpreter, "_eval_and_record_initializer", interrupt)
        assert not s.eval_entry("import worker").ok
    assert interrupted
    assert s.eval_entry("1").ok


def test_a_later_instance_of_one_head_replaces_an_earlier_one_in_any_scope() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    replaced = s.eval_entry('scope Kit\n  instance Show[int]\n    def show(x) = "kit"\nend Kit')

    assert replaced.ok, replaced.diagnostics
    assert s.eval_entry("show(1)").value == TextValue("kit")


def test_an_imported_instance_overlapping_an_earlier_entry_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "convs.agl").write_text("trait Conv[A, B]\n  def conv(x: A, y: B) -> text\n")
    (tmp_path / "targets.agl").write_text(
        "import convs::*\nrecord Y\n  value: int\n"
        'instance[A] Conv[A, Y]\n  def conv(x, y) = "to Y"\n'
    )
    s = repl_session_with_root(tmp_path)
    assert s.eval_entry("import convs::*").ok
    assert s.eval_entry("record Mine\n  value: int").ok
    assert s.eval_entry('instance[B] Conv[Mine, B]\n  def conv(x, y) = "from Mine"').ok

    rejected = s.eval_entry("import targets")

    assert not rejected.ok
    assert rejected.diagnostics
    assert s.eval_entry("conv(Mine(value = 1), 2)").value == TextValue("from Mine")


@pytest.mark.parametrize(
    ("first", "second", "goal"),
    [
        ("Show[int]", "Show[int]", "1"),
        ("Show[array[int]]", "Show[array[A]]", "[1]"),
    ],
    ids=["same-head", "overlapping-head"],
)
def test_a_failed_entry_does_not_restore_an_instance_overlapping_a_surviving_one(
    first: str, second: str, goal: str
) -> None:
    s = _session_with_show()
    assert s.eval_entry(f'instance i: {first}\n  def show(x) = "old"').ok
    parameters = "[A]" if "[A]" in second else ""

    failed = s.eval_entry(
        f'instance j{parameters}: {second}\n  def show(x) = "j"\n'
        "let z: int = [1][5]\n"
        'instance i: Show[text]\n  def show(x) = "newi"'
    )

    assert not failed.ok
    later = s.eval_entry("let k = 1")
    assert later.ok, later.diagnostics
    assert s.eval_entry(f"show({goal})").value == TextValue("j")
    assert s.eval_entry(f"i.show({goal})").value == TextValue("old")


def test_an_instance_value_reading_itself_is_rejected() -> None:
    s = _session_with_show()

    rejected = s.eval_entry("instance def c: Show[text] = c")

    assert not rejected.ok
    assert rejected.diagnostics


def test_an_instance_of_a_record_declared_after_a_failure_is_not_kept() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "dflt"').ok

    failed = s.eval_entry("instance sr: D[R]\nlet boom = [1][9]\nrecord R\n  v: int")
    kept = s.eval_entry("sr")
    redeclared = s.eval_entry("record R\n  w: text")

    assert not failed.ok
    assert not kept.ok
    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("instance sr: D[R]").ok


def test_an_instance_of_an_array_of_a_record_declared_after_a_failure_is_not_kept() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "dflt"').ok

    failed = s.eval_entry("instance sr: D[array[R]]\nlet boom = [1][9]\nrecord R\n  v: int")

    assert not failed.ok
    assert not s.eval_entry("sr").ok


def test_a_value_binding_supersedes_an_instance_of_its_name() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    rebound = s.eval_entry("let show-int = 1")
    again = s.eval_entry('instance Show[int]\n  def show(x) = "u"')

    assert rebound.ok, rebound.diagnostics
    assert again.ok, again.diagnostics


def test_a_function_supersedes_an_instance_of_its_name() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    redefined = s.eval_entry("def show-int() -> int = 1")
    again = s.eval_entry('instance other: Show[int]\n  def show(x) = "o"')

    assert redefined.ok, redefined.diagnostics
    assert again.ok, again.diagnostics


def test_a_binding_not_initialised_before_a_runtime_failure_keeps_the_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry("let boom = [1][9]\nlet show-int = 1")

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("i1")


def test_a_binding_initialised_before_a_runtime_failure_supersedes_the_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry("let show-int = 1\nlet boom = [1][9]")
    again = s.eval_entry('instance Show[int]\n  def show(x) = "u"')

    assert not failed.ok
    assert again.ok, again.diagnostics


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("instance def c: Show[text] = Show(show = c.show)", id="member-read"),
        pytest.param("instance def c: Show[text] = id(c)", id="call"),
        pytest.param("let k = c\ninstance def c: Show[text] = k", id="through-binding"),
        pytest.param(
            "instance def a: Show[text] = b\ninstance def b: Show[text] = a", id="two-instances"
        ),
    ],
)
def test_an_instance_value_reading_itself_through_any_route_is_rejected(entry: str) -> None:
    s = _session_with_show()
    assert s.eval_entry("def id[T](x: T) -> T = x").ok

    rejected = s.eval_entry(entry)

    assert not rejected.ok
    assert rejected.diagnostics
    assert s.eval_entry('instance c: Show[text]\n  def show(x) = "ok"').ok


def test_an_initializer_cycle_through_a_trait_member_is_a_runtime_error() -> None:
    s = open_session()
    assert s.eval_entry("trait G[T]\n  def get(x: T) -> int").ok

    failed = s.eval_entry("let n: int = get(1)\ninstance G[int]\n  def get(x) = n")

    assert not failed.ok
    assert failed.error is not None
    assert failed.error.type_name == "CyclicValueError"
    assert not s.eval_entry("n").ok
    assert s.eval_entry("let n = 42").ok
    assert s.eval_entry("n").value == IntValue(42)


def test_an_instance_value_reads_an_instance_declared_later_in_its_entry() -> None:
    s = _session_with_show()
    assert s.eval_entry("trait Both[A] extends Show[A]\n  def both(x: A) -> text").ok

    declared = s.eval_entry(
        'instance def first: Both[text] = Both::{second}(both = fn(x: text) => "b" ++ x)\n'
        'instance def second: Show[text] = Show(show = fn(x: text) => "s" ++ x)'
    )

    assert declared.ok, declared.diagnostics
    assert s.eval_entry('first.show("!") ++ first.both("?")').value == TextValue("s!b?")


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("let k = c\nlet c = 5", id="value-reads-then-rebinds"),
        pytest.param('def g() -> text = c.show("d")\nlet c = 5', id="function-reads-then-rebinds"),
        pytest.param("let k = c\nvar c = 5", id="var"),
        pytest.param("let k = c\ndef c() -> int = 5", id="function"),
    ],
)
def test_an_entry_may_read_an_instance_and_then_supersede_its_name(entry: str) -> None:
    s = _session_with_show()
    assert s.eval_entry('instance def c: Show[text] = Show(show = fn(x: text) => "c" ++ x)').ok

    superseding = s.eval_entry(entry)

    assert superseding.ok, superseding.diagnostics
    assert s.eval_entry("1 + 1").value == IntValue(2)
    assert s.eval_entry('instance c: Show[text]\n  def show(x) = "again"').ok


_SHOW_USE = "def show-it[A]{Show[A]}(x: A) -> text = show(x)"


def test_an_unnamed_instance_resolves_implicitly_in_later_entries() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "i%{x}"').ok

    assert s.eval_entry("show-it(1)").value == TextValue("i1")
    later = s.eval_entry('instance Show[text]\n  def show(x) = "t" ++ x')
    assert later.ok, later.diagnostics
    assert s.eval_entry('show-it("a")').value == TextValue("ta")
    assert s.eval_entry("show-it(2)").value == TextValue("i2")


def test_a_parameterised_unnamed_instance_resolves_through_its_context() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "i%{x}"').ok
    declared = s.eval_entry(
        'instance[A]{Show[A]} Show[array[A]]\n  def show(x) = "[" ++ show(x[0]) ++ "]"'
    )

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("show-it([[3]])").value == TextValue("[[i3]]")


def test_a_redeclared_unnamed_instance_replaces_the_earlier_one_in_resolution() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "a"').ok
    assert s.eval_entry("show-it(1)").value == TextValue("a")

    redeclared = s.eval_entry('instance Show[int]\n  def show(x) = "b"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("show-it(1)").value == TextValue("b")


@pytest.mark.parametrize(
    ("setup", "original", "respelled"),
    [
        pytest.param(("type Spelled = Show[int]",), "Show[int]", "Spelled", id="trait-alias"),
        pytest.param(
            ("scope K\n  type N = int\nend K", "use K::N"), "Show[K::N]", "Show[N]", id="use"
        ),
    ],
)
def test_an_unnamed_instance_redeclared_under_another_spelling_supersedes_the_earlier_one(
    setup: tuple[str, ...], original: str, respelled: str
) -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    for entry in setup:
        assert s.eval_entry(entry).ok
    assert s.eval_entry(f'instance {original}\n  def show(x) = "a"').ok

    redeclared = s.eval_entry(f'instance {respelled}\n  def show(x) = "b"')

    assert redeclared.ok, redeclared.diagnostics
    head = original.removeprefix("Show[").removesuffix("]")
    assert s.eval_entry(f"let probe: {head} = 1").ok
    assert s.eval_entry("show-it(probe)").value == TextValue("b")


def test_an_unnamed_instance_redeclared_with_renamed_parameters_supersedes_the_earlier_one() -> (
    None
):
    s = open_session()
    assert s.eval_entry("trait P[A, B]\n  def p(x: A, y: B) -> text").ok
    assert s.eval_entry('instance[X, Y] P[X, array[Y]]\n  def p(x, y) = "1"').ok

    redeclared = s.eval_entry('instance[Q, R] P[Q, array[R]]\n  def p(x, y) = "2"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("p(1, [2])").value == TextValue("2")


def test_unnamed_instances_of_different_heads_do_not_supersede_each_other() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance[A] Show[array[A]]\n  def show(x) = "any"').ok

    narrower = s.eval_entry('instance Show[array[int]]\n  def show(x) = "ints"')

    assert not narrower.ok


@pytest.mark.parametrize(
    ("earlier", "later"),
    [
        pytest.param(_SHOW_INT, 'instance Show[int]\n  def show(x) = "later"', id="named-unnamed"),
        pytest.param(
            _SHOW_INT,
            'instance other: Show[int]\n  def show(x) = "later"',
            id="named-named",
        ),
        pytest.param(
            'instance Show[int]\n  def show(x) = "earlier"',
            'instance other: Show[int]\n  def show(x) = "later"',
            id="unnamed-named",
        ),
    ],
)
def test_an_instance_supersedes_a_retained_one_of_an_equivalent_head(
    earlier: str, later: str
) -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry("type Spelled = Show[int]").ok
    assert s.eval_entry(earlier).ok

    superseding = s.eval_entry(later.replace("Show[int]", "Spelled"))

    assert superseding.ok, superseding.diagnostics
    assert s.eval_entry("show-it(1)").value == TextValue("later")


def test_a_named_instance_superseded_by_head_stays_usable_as_a_value() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry(_SHOW_INT).ok

    assert s.eval_entry('instance Show[int]\n  def show(x) = "later"').ok

    assert s.eval_entry("show-it(1)").value == TextValue("later")
    assert s.eval_entry("show-int.show(1)").value == TextValue("i1")


def test_a_failed_entry_keeps_a_named_instance_its_head_redeclaration_would_supersede() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry('let boom = [1][9]\ninstance Show[int]\n  def show(x) = "later"')

    assert not failed.ok
    assert s.eval_entry("show-it(1)").value == TextValue("i1")


def test_a_more_general_overlapping_instance_is_still_an_overlap_in_the_repl() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    general = s.eval_entry('instance[A] Show[A]\n  def show(x) = "any"')

    assert not general.ok


def test_a_failed_respelled_redeclaration_keeps_the_earlier_unnamed_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry("type Spelled = Show[int]").ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "a"').ok

    failed = s.eval_entry('let boom = [1][9]\ninstance Spelled\n  def show(x) = "b"')

    assert not failed.ok
    assert s.eval_entry("show-it(1)").value == TextValue("a")
    assert s.eval_entry('instance Spelled\n  def show(x) = "c"').ok
    assert s.eval_entry("show-it(1)").value == TextValue("c")


def test_instances_of_a_redeclared_trait_keep_the_trait_they_were_declared_for() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry(_SHOW_INT).ok

    redeclared = s.eval_entry("trait Show[A]\n  def show(x: A) -> int")
    retained = s.eval_entry("show-it(1)")
    kept = s.eval_entry("show-int.show(2)")
    fresh = s.eval_entry("instance Show[int]\n  def show(x) = 7")

    assert redeclared.ok, redeclared.diagnostics
    assert retained.value == TextValue("i1")
    assert kept.value == TextValue("i2")
    assert fresh.ok, fresh.diagnostics
    assert s.eval_entry("show(1)").value == IntValue(7)


def test_a_redeclared_trait_updates_members_and_defaults_for_later_instances() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "one"').ok
    assert s.eval_entry("instance old: D[int]").ok

    redeclared = s.eval_entry('trait D[A]\n  def d(x: A) -> text = "two"\n  def e(x: A) -> int = 5')
    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("instance new: D[int]").ok

    assert s.eval_entry("old.d(1)").value == TextValue("one")
    assert s.eval_entry("new.d(1)").value == TextValue("two")
    assert s.eval_entry("new.e(1)").value == IntValue(5)
    assert not s.eval_entry("old.e(1)").ok


def test_a_redeclared_trait_drops_removed_qualified_members() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "old"').ok
    assert s.eval_entry("instance old: D[int]").ok
    assert s.eval_entry("def retained(x: int) -> text = D::d(x)").ok
    assert s.eval_entry("def D::helper() -> int = 2").ok

    replacement = "trait D[A]\n  def e(x: A) -> int = 5"
    assert not s.eval_entry(f"{replacement}\nD::d(1)").ok
    assert s.eval_entry("D::d(1)").value == TextValue("old")
    assert s.eval_entry(replacement).ok
    assert s.eval_entry("instance D[int]").ok

    assert not s.eval_entry("d(1)").ok
    assert not s.eval_entry("D::d(1)").ok
    assert s.eval_entry("D::e(1)").value == IntValue(5)
    assert s.eval_entry("D::helper()").value == IntValue(2)
    assert s.eval_entry("retained(1)").value == TextValue("old")
    assert s.eval_entry("old.d(1)").value == TextValue("old")


def test_a_redeclared_supertrait_leaves_a_retained_subtrait_on_the_old_one() -> None:
    s = _session_with_show()
    assert s.eval_entry("trait Both[A] extends Show[A]\n  def both(x: A) -> text").ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "s"').ok
    assert s.eval_entry('instance Both[int]\n  def both(x) = "b" ++ show(x)').ok
    assert s.eval_entry("def g[A]{Both[A]}(x: A) -> text = show(x) ++ both(x)").ok

    assert s.eval_entry(_SHOW).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "S"').ok

    assert s.eval_entry("g(1)").value == TextValue("sbs")


def test_a_runtime_failed_trait_redeclaration_leaves_the_earlier_trait_intact() -> None:
    s = open_session()
    assert s.eval_entry("trait T[A]\n  def d(x: A) -> text").ok

    failed = s.eval_entry("let boom = [1][9]\nrecord Q\n  b: text\ntrait T[A]\n  def e(x: A) -> Q")

    assert not failed.ok
    declared = s.eval_entry('instance T[int]\n  def d(x) = "ok"')
    assert declared.ok, declared.diagnostics
    constrained = s.eval_entry("def g[A]{T[A]}(x: A) -> text = d(x)")
    assert constrained.ok, constrained.diagnostics
    assert s.eval_entry("d(1)").value == TextValue("ok")
    assert s.eval_entry("T::d(1)").value == TextValue("ok")
    assert not s.eval_entry("T::e(1)").ok
    assert s.eval_entry("g(1)").value == TextValue("ok")


def test_a_runtime_failed_record_and_trait_redeclaration_leaves_the_earlier_ones_intact() -> None:
    s = open_session()
    assert s.eval_entry("record Q\n  b: text\ntrait T[A]\n  def d(x: A) -> Q").ok

    failed = s.eval_entry("let boom = [1][9]\nrecord Q\n  c: int\ntrait T[A]\n  def d(x: A) -> Q")

    assert not failed.ok
    declared = s.eval_entry('instance T[int]\n  def d(x) = Q(b = "ok")')
    assert declared.ok, declared.diagnostics
    assert s.eval_entry("d(1).b").value == TextValue("ok")


def test_a_trait_member_named_like_a_built_in_leaves_the_bare_name_the_built_in() -> None:
    s = open_session()
    assert s.eval_entry("trait Pretty[A]\n  def render(self) -> text").ok
    assert s.eval_entry('instance Pretty[int]\n  def render(self) = "int"').ok

    qualified = s.eval_entry("Pretty::render(1)")
    bare = s.eval_entry("render(1)")

    assert qualified.value == TextValue("int")
    assert bare.value == TextValue("1")


def test_an_unnamed_instance_of_a_redeclared_trait_keeps_the_old_traits_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry('instance Show[int]\n  def show(x) = "old"').ok
    assert s.eval_entry("def g[A]{Show[A]}(x: A) -> text = show(x)").ok
    assert s.eval_entry(_SHOW).ok

    declared = s.eval_entry('instance Show[int]\n  def show(x) = "new"')

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("g(1)").value == TextValue("old")
    assert s.eval_entry("show(1)").value == TextValue("new")


_SHOW_INT_UNNAMED = 'instance Show[int]\n  def show(x) = "i%{x}"'
_SHOW_ARRAY_UNNAMED = (
    'instance[A]{c: Show[A]} Show[array[A]]\n  def show(x) = "[" ++ c.show(x[0]) ++ "]"'
)


@pytest.mark.parametrize("contextual", [False, True], ids=["direct", "nested"])
def test_a_function_using_uninitialised_instance_evidence_is_not_kept(contextual: bool) -> None:
    s = _session_with_show()
    argument = "1"
    if contextual:
        assert s.eval_entry(_SHOW_ARRAY_UNNAMED).ok
        argument = "[1]"

    failed = s.eval_entry(
        f"def f() -> text = show({argument})\nlet boom = [1][9]\n{_SHOW_INT_UNNAMED}"
    )

    assert failed.error is not None
    missing = s.eval_entry("f()")
    assert not missing.ok
    assert missing.error is None


def _session_with_unnamed_instances() -> ReplSession:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT_UNNAMED).ok
    assert s.eval_entry(_SHOW_ARRAY_UNNAMED).ok
    return s


def test_evidence_shared_by_one_entry_is_used_again_by_a_later_entry() -> None:
    s = _session_with_unnamed_instances()

    declared = s.eval_entry("def f() -> text = show([1]) ++ show([2])")
    first = s.eval_entry("f() ++ show([3])")
    later = s.eval_entry("f() ++ show([[4]])")

    assert declared.ok, declared.diagnostics
    assert first.value == TextValue("[i1][i2][i3]")
    assert later.value == TextValue("[i1][i2][[i4]]")


def test_evidence_shared_with_an_instance_of_the_same_entry_follows_its_initialisation() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_ARRAY_UNNAMED).ok

    declared = s.eval_entry(
        'def f() -> text = show([1]) ++ show([2])\ninstance Show[int]\n  def show(x) = "n%{x}"'
    )

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("f()").value == TextValue("[n1][n2]")


def test_a_function_sharing_evidence_survives_a_later_runtime_failure_of_its_entry() -> None:
    s = _session_with_unnamed_instances()

    failed = s.eval_entry("def f() -> text = show([1])\nlet boom = [1][9]")

    assert not failed.ok
    assert s.eval_entry("f()").value == TextValue("[i1]")


def test_a_binding_failing_before_shared_evidence_is_not_kept() -> None:
    s = _session_with_unnamed_instances()

    failed = s.eval_entry("let boom = [1][9]\ndef f() -> text = show([1])")

    assert not failed.ok
    assert not s.eval_entry("boom").ok


def test_shared_evidence_follows_a_redeclared_instance_of_its_term() -> None:
    s = _session_with_unnamed_instances()
    assert s.eval_entry("def f() -> text = show([1])").ok

    assert s.eval_entry('instance Show[int]\n  def show(x) = "new%{x}"').ok

    assert s.eval_entry("f()").value == TextValue("[i1]")
    assert s.eval_entry("show([1])").value == TextValue("[new1]")


def test_an_instance_for_an_alias_leaves_the_one_for_its_target() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok
    assert s.eval_entry("type Num = int").ok
    declared = s.eval_entry('instance Show[Num]\n  def show(x) = "n%{x}"')

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("let n: Num = 1").ok
    assert s.eval_entry("Show::show(n)").value == TextValue("n1")
    assert s.eval_entry("Show::show(2)").value == TextValue("i2")

    # A later one for the same alias supersedes it.
    replaced = s.eval_entry('instance Show[Num]\n  def show(x) = "m%{x}"')
    assert replaced.ok, replaced.diagnostics
    assert s.eval_entry("Show::show(n)").value == TextValue("m1")
    assert s.eval_entry("Show::show(2)").value == TextValue("i2")


_CODE = (
    "record Code\n  value: int",
    'instance Show[Code]\n  def show(self) = "E%{self.value}"',
    "exception Failed extends Exception\n  code: Code",
)


def test_show_instances_render_values_and_exceptions_in_later_entries() -> None:
    s = open_session()
    for entry in _CODE:
        declared = s.eval_entry(entry)
        assert declared.ok, declared.diagnostics
    before = s.eval_entry('let held = show(Failed(message = "no", code = Code(1)))')
    assert before.ok, before.diagnostics
    assert s.eval_entry("record Tag\n  label: text").ok
    assert s.eval_entry('show([Tag("a")])').value == TextValue('[Tag(label = "a")]')
    assert s.eval_entry('instance Show[Tag]\n  def show(self) = "#" ++ self.label').ok

    values = s.eval_entry('show([Tag("a")])')
    exceptions = s.eval_entry('show([Failed(message = "no", code = Code(2))])')

    assert values.value == TextValue('["#a"]')
    assert exceptions.value == TextValue('[Failed(message = "no", code = "E2")]')
    assert s.eval_entry("held").value == TextValue('Failed(message = "no", code = "E1")')


def test_exceptions_render_instances_needing_evidence_declared_in_later_entries() -> None:
    s = open_session()
    for entry in (
        "record Tag[T]\n  item: T",
        "exception Failed\n  held: Tag[bool]",
        'instance[T]{Complete[T]} Show[Tag[T]]\n  def show(self) = "%{completions::[T]("t")}"',
    ):
        assert s.eval_entry(entry).ok
    shown = s.eval_entry('show([Failed(message = "no", held = Tag(item = true))])')

    assert shown.value == TextValue('[Failed(message = "no", held = "[\\"true\\"]")]')


def test_a_redeclared_parse_instance_reads_in_place_of_the_earlier_one() -> None:
    s = open_session()
    declaration = "instance Parse[Mark]\n  def parse(source: text, origin) = Mark({})"
    read = "parse::[array[Mark]]('[\"x\"]')[0].n"
    assert s.eval_entry("record Mark\n  n: int").ok

    assert s.eval_entry(declaration.format(1)).ok
    first = s.eval_entry(read)
    assert s.eval_entry(declaration.format(2)).ok
    second = s.eval_entry(read)

    assert (first.value, second.value) == (IntValue(1), IntValue(2))


def test_an_alias_gets_its_notation_and_rendering_entry_by_entry() -> None:
    session = open_session()
    for entry in (
        "import std/time::duration",
        "type estimate = duration",
        "record Change\n  cost: estimate",
        "def listed[T](items: array[T]) -> text = items as text",
        "def read[T]{Decodable[T]}(source: text) -> T = source as T",
        'instance Show[estimate]\n  def show(self) = "%{(self as decimal) / 60}m"',
    ):
        declared = session.eval_entry(entry)
        assert declared.ok, declared.diagnostics

    shown = session.eval_entry('listed([read::[Change]("Change(cost = 90)")])')
    inherited = session.eval_entry('show(read::[estimate]("2m"))')
    refused = session.eval_entry('read::[estimate]("~150s")')
    assert session.eval_entry(
        "instance Parse[estimate]\n"
        '  def parse(source, origin) = parse::[duration](source.replace("~", "")) as estimate'
    ).ok
    read = session.eval_entry('show(read::[estimate]("~150s"))')

    assert shown.value == TextValue('[Change(cost = "1.5m")]')
    assert inherited.value == TextValue("2m")  # ``duration``'s own notation
    assert not refused.ok
    assert read.value == TextValue("2.5m")
