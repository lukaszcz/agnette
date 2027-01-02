"""Instances in the REPL: declared in one entry, used and superseded in later ones."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.repl import ReplSession
from agnette.agl.scope.symbols import AglScopeError, UnknownMemberError
from agnette.agl.semantics.values import ArrayValue, IntValue, TextValue
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import eval_ok, repl_session, repl_session_with_root
from tests._agl_interrupted_import import SLOW_PARAMETER, session_after_interrupted_import
from tests._repl_histories import Fails, History, Rejected, assert_histories

_SHOW = "trait Show[A]\n  def show(x: A) -> text"
_SHOW_INT = 'instance show-int: Show[int]\n  def show(x) = "i%{x}"'
_SHOW_ARRAY = (
    'instance show-array[A]{c: Show[A]}: Show[array[A]]\n  def show(x) = "[%{c.show(x[0])}]"'
)


_SHOW_INT_UNNAMED = 'instance Show[int]\n  def show(x) = "i%{x}"'
_SHOW_ARRAY_UNNAMED = 'instance[A]{c: Show[A]} Show[array[A]]\n  def show(x) = "[%{c.show(x[0])}]"'


def _session_with_show() -> ReplSession:
    session = repl_session()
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


def test_an_instance_can_share_a_builtin_type_name() -> None:
    s = _session_with_show()
    for declaration, shown in (
        ('instance int: Show[int]\n  def show(x) = "i%{x}"', "i3"),
        ('instance def int: Show[int] = Show(show = fn(x: int) => "d%{x}")', "d3"),
    ):
        eval_ok(s, declaration)
        assert eval_ok(s, "int.show(3)").value == TextValue(shown)


def test_instances_read_and_supersede_other_declarations(tmp_path: Path) -> None:
    renewed = 'instance show-int: Show[int]\n  def show(x) = "new%{x}"'
    assert_histories(
        tmp_path,
        {
            "a binding reads an instance": History(
                (_SHOW, _SHOW_INT, "let shown = show-int.show(5)"), {"shown": TextValue("i5")}
            ),
            "an instance reads a binding and an instance": History(
                (
                    _SHOW,
                    "let base = 10",
                    _SHOW_INT,
                    "instance def lifted: Show[text] = "
                    'Show(show = fn(x: text) => "%{show-int.show(1)}%{x}")',
                    "instance def big: Show[decimal] = "
                    'Show(show = fn(x: decimal) => "%{x + base}")',
                ),
                {
                    'lifted.show("!")': TextValue("i1!"),
                    "big.show(1.5)": TextValue("11.5"),
                },
            ),
            "an instance reads a later one of its entry": History(
                (
                    _SHOW,
                    "trait Both[A] extends Show[A]\n  def both(x: A) -> text",
                    "instance def first: Both[text] = "
                    'Both::{second}(both = fn(x: text) => "b%{x}")\n'
                    'instance def second: Show[text] = Show(show = fn(x: text) => "s%{x}")',
                ),
                {'first.show("!")': TextValue("s!"), 'first.both("?")': TextValue("b?")},
            ),
            "a named instance is redeclared": History(
                (_SHOW, _SHOW_INT, _SHOW_ARRAY, renewed),
                {
                    "show-int.show(1)": TextValue("new1"),
                    "show-array::{show-int}.show([2])": TextValue("[new2]"),
                },
            ),
            "an instance is declared after a rejected one": History(
                (_SHOW, Rejected("instance show-int: Show[int]\n  def show(x) = x"), _SHOW_INT),
                {"show-int.show(6)": TextValue("i6")},
            ),
        },
    )


def test_instances_of_an_entry_failing_as_it_runs(tmp_path: Path) -> None:
    boom = "let boom = [1][9]"
    renewed = 'instance show-int: Show[int]\n  def show(x) = "new%{x}"'
    assert_histories(
        tmp_path,
        {
            "one initialised before is kept": History(
                (_SHOW, _SHOW_INT, Fails(f"{renewed}\n{boom}")),
                {"show-int.show(1)": TextValue("new1")},
            ),
            "one after leaves the earlier one": History(
                (
                    _SHOW,
                    _SHOW_INT,
                    Fails(f"{boom}\n{renewed}"),
                    "let between = show-int.show(1)",
                    _SHOW_INT,
                ),
                {"between": TextValue("i1")},
            ),
            **{
                f"one after, in the context of {constraint}, is kept": History(
                    (
                        _SHOW,
                        _SHOW_INT,
                        Fails(
                            f"{boom}\ninstance[A]{{{constraint}}} Show[array[A]]\n"
                            '  def show(x) = "array"'
                        ),
                    ),
                    {"show([1])": TextValue("array")},
                )
                for constraint in ("Eq[A]", "Show[A]")
            },
            **{
                f"{second} after {first} is not replaced": History(
                    (
                        _SHOW,
                        f'instance i: {first}\n  def show(x) = "old"',
                        Fails(
                            f'instance j{parameters}: {second}\n  def show(x) = "over"\n'
                            "let z: int = [1][5]\n"
                            'instance i: Show[text]\n  def show(x) = "newi"'
                        ),
                        "let k = 1",
                    ),
                    {f"show({goal})": TextValue("over"), f"i.show({goal})": TextValue("old")},
                )
                for first, parameters, second, goal in (
                    ("Show[int]", "", "Show[int]", "1"),
                    ("Show[array[int]]", "[A]", "Show[array[A]]", "[1]"),
                )
            },
            **{
                f"{goal} names a record after the failure": History(
                    (
                        'trait D[A]\n  def d(x: A) -> text = "dflt"',
                        Fails(f"instance sr: {goal}\n{boom}\nrecord R\n  v: int"),
                        Rejected("sr"),
                        "record R\n  w: text",
                        "instance sr: D[R]",
                    ),
                    {},
                )
                for goal in ("D[R]", "D[array[R]]")
            },
        },
        library=True,
    )


def test_an_interrupted_import_can_replace_an_overlapping_instance(tmp_path: Path) -> None:
    (tmp_path / "kit.agl").write_text(
        "trait Display[A]\n  def display(x: A) -> text\n"
        'instance Display[int]\n  def display(x) = "i%{x}"\n'
    )
    worker = tmp_path / "worker.agl"
    record = "import kit::*\nimport slow\nrecord Box[T]\n  value: T\n"
    worker.write_text(
        record + 'instance[A] Display[Box[A]]\n  def display(x) = "old"\n' + SLOW_PARAMETER
    )
    s = session_after_interrupted_import(tmp_path, "import worker")

    worker.write_text(record + 'instance Display[Box[int]]\n  def display(x) = "new"\n')
    retried = s.eval_entry(
        "import kit::*\nimport worker\ndisplay(1) ++ display(worker::Box(value = 1))"
    )

    assert retried.ok, retried.diagnostics
    assert retried.value == TextValue("i1new")


def test_an_interrupted_import_of_a_parse_instance_leaves_the_session_usable(
    tmp_path: Path,
) -> None:
    (tmp_path / "worker.agl").write_text(
        "import slow\n"
        "record Node\n  children: array[Node]\n"
        "instance Parse[Node]\n  def parse(source: text, origin) = Node(children = [])\n"
        'def read() -> array[Node] = parse::[array[Node]]("[]")\n' + SLOW_PARAMETER
    )
    s = session_after_interrupted_import(tmp_path, "import worker")

    assert s.eval_entry("1").value == IntValue(1)
    retried = s.eval_entry("import worker\nworker::read()")
    assert retried.ok, retried.diagnostics
    assert retried.value == ArrayValue([])


def test_an_imported_instance_overlapping_an_earlier_entry_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "convs.agl").write_text("trait Conv[A, B]\n  def conv(x: A, y: B) -> text\n")
    (tmp_path / "targets.agl").write_text(
        "import convs::*\nrecord Y\n  value: int\n"
        'instance[A] Conv[A, Y]\n  def conv(x, y) = "to Y"\n'
    )
    s = repl_session_with_root(tmp_path, default_stdlib=False)
    assert s.eval_entry("import convs::*").ok
    assert s.eval_entry("record Mine\n  value: int").ok
    assert s.eval_entry('instance[B] Conv[Mine, B]\n  def conv(x, y) = "from Mine"').ok

    rejected = s.eval_entry("import targets")

    assert not rejected.ok
    assert rejected.diagnostics
    assert s.eval_entry("conv(Mine(value = 1), 2)").value == TextValue("from Mine")


def test_an_instance_value_reading_itself_through_any_route_is_rejected(tmp_path: Path) -> None:
    assert_histories(
        tmp_path,
        {
            entry: History(
                (
                    _SHOW,
                    "def id[T](x: T) -> T = x",
                    Rejected(entry),
                    'instance c: Show[text]\n  def show(x) = "ok"',
                ),
                {'c.show("")': TextValue("ok")},
            )
            for entry in (
                "instance def c: Show[text] = c",
                "instance def c: Show[text] = Show(show = c.show)",
                "instance def c: Show[text] = id(c)",
                "let k = c\ninstance def c: Show[text] = k",
                "instance def a: Show[text] = b\ninstance def b: Show[text] = a",
            )
        },
    )


def test_a_binding_supersedes_an_instance_of_its_name(tmp_path: Path) -> None:
    boom = "let boom = [1][9]"
    earlier = 'instance def c: Show[text] = Show(show = fn(x: text) => "read %{x}")'
    unnamed = 'instance Show[int]\n  def show(x) = "u"'
    assert_histories(
        tmp_path,
        {
            "a value": History(
                (_SHOW, _SHOW_INT, "let show-int = 1", unnamed), {"show-int": IntValue(1)}
            ),
            "a function": History(
                (
                    _SHOW,
                    _SHOW_INT,
                    "def show-int() -> int = 1",
                    'instance other: Show[int]\n  def show(x) = "o"',
                ),
                {"show-int()": IntValue(1)},
            ),
            "a value before a failure": History(
                (_SHOW, _SHOW_INT, Fails(f"let show-int = 1\n{boom}"), unnamed),
                {"show-int": IntValue(1)},
            ),
            "not a value after a failure": History(
                (_SHOW, _SHOW_INT, Fails(f"{boom}\nlet show-int = 1")),
                {"show-int.show(1)": TextValue("i1")},
            ),
            **{
                f"read and superseded by: {entry}": History(
                    (_SHOW, earlier, entry, 'instance c: Show[text]\n  def show(x) = "again"'),
                    {probe: outcome},
                )
                for entry, probe, outcome in (
                    ("let k = c\nlet c = 5", 'k.show("d")', TextValue("read d")),
                    ('def g() -> text = c.show("d")\nlet c = 5', "g()", TextValue("read d")),
                    ("let k = c\nvar c = 5", 'k.show("d")', TextValue("read d")),
                    ("let k = c\ndef c() -> int = 5", "k()", IntValue(5)),
                )
            },
        },
    )


def test_an_initializer_cycle_through_a_trait_member_is_a_runtime_error() -> None:
    s = repl_session(default_stdlib=False)
    assert s.eval_entry("trait G[T]\n  def get(x: T) -> int").ok

    failed = s.eval_entry("let n: int = get(1)\ninstance G[int]\n  def get(x) = n")

    assert not failed.ok
    assert failed.error is not None
    assert failed.error.type_name == "CyclicValueError"
    assert not s.eval_entry("n").ok
    assert s.eval_entry("let n = 42").ok
    assert s.eval_entry("n").value == IntValue(42)


_SHOW_USE = "def show-it[A]{Show[A]}(x: A) -> text = show(x)"


def test_an_instance_resolves_implicitly_and_replaces_one_of_an_equivalent_head(
    tmp_path: Path,
) -> None:
    spelled = "type Spelled = Show[int]"
    unnamed = 'instance Show[int]\n  def show(x) = "a"'
    later = 'instance {}Spelled\n  def show(x) = "b"'
    assert_histories(
        tmp_path,
        {
            "instances of other heads": History(
                (
                    _SHOW,
                    _SHOW_USE,
                    _SHOW_INT_UNNAMED,
                    "let before = show-it(1)",
                    'instance Show[text]\n  def show(x) = "t%{x}"',
                    'instance[A]{Show[A]} Show[array[A]]\n  def show(x) = "[%{show(x[0])}]"',
                ),
                {
                    "before": TextValue("i1"),
                    "show-it(2)": TextValue("i2"),
                    'show-it("a")': TextValue("ta"),
                    "show-it([[3]])": TextValue("[[i3]]"),
                },
            ),
            "the same spelling": History(
                (
                    _SHOW,
                    _SHOW_USE,
                    unnamed,
                    "let before = show-it(1)",
                    'instance Show[int]\n  def show(x) = "b"',
                ),
                {"before": TextValue("a"), "show-it(1)": TextValue("b")},
            ),
            "a used name of its argument": History(
                (
                    _SHOW,
                    _SHOW_USE,
                    "scope K\n  type N = int\nend K",
                    "use K::N",
                    'instance Show[K::N]\n  def show(x) = "a"',
                    'instance Show[N]\n  def show(x) = "b"',
                    "let goal: K::N = 1",
                ),
                {"show-it(goal)": TextValue("b")},
            ),
            "renamed parameters": History(
                (
                    "trait P[A, B]\n  def p(x: A, y: B) -> text",
                    'instance[X, Y] P[X, array[Y]]\n  def p(x, y) = "1"',
                    'instance[Q, R] P[Q, array[R]]\n  def p(x, y) = "2"',
                ),
                {"p(1, [2])": TextValue("2")},
            ),
            **{
                f"an alias of the trait, {name}": History(
                    (_SHOW, _SHOW_USE, spelled, earlier, later.format(label)),
                    {"show-it(1)": TextValue("b")},
                )
                for name, earlier, label in (
                    ("both unnamed", unnamed, ""),
                    ("named, then unnamed", _SHOW_INT, ""),
                    ("both named", _SHOW_INT, "other: "),
                    ("unnamed, then named", unnamed, "other: "),
                )
            },
        },
    )


def test_an_instance_keeps_those_it_does_not_replace(tmp_path: Path) -> None:
    later = 'instance Show[int]\n  def show(x) = "later"'
    assert_histories(
        tmp_path,
        {
            "one of a narrower head is rejected": History(
                (
                    _SHOW,
                    'instance[A] Show[array[A]]\n  def show(x) = "any"',
                    Rejected('instance Show[array[int]]\n  def show(x) = "ints"'),
                ),
                {"show([1])": TextValue("any")},
            ),
            "one of a more general head is rejected": History(
                (_SHOW, _SHOW_INT, Rejected('instance[A] Show[A]\n  def show(x) = "any"')),
                {"show(1)": TextValue("i1")},
            ),
            "a named one stays a value": History(
                (_SHOW, _SHOW_USE, _SHOW_INT, later),
                {"show-it(1)": TextValue("later"), "show-int.show(1)": TextValue("i1")},
            ),
            "a failed entry keeps a named one": History(
                (_SHOW, _SHOW_USE, _SHOW_INT, Fails(f"let boom = [1][9]\n{later}")),
                {"show-it(1)": TextValue("i1")},
            ),
            "a failed respelling keeps an unnamed one": History(
                (
                    _SHOW,
                    _SHOW_USE,
                    "type Spelled = Show[int]",
                    'instance Show[int]\n  def show(x) = "a"',
                    Fails('let boom = [1][9]\ninstance Spelled\n  def show(x) = "b"'),
                    "let between = show-it(1)",
                    'instance Spelled\n  def show(x) = "c"',
                ),
                {"between": TextValue("a"), "show-it(1)": TextValue("c")},
            ),
            "one of an alias beside one of its target": History(
                (
                    _SHOW,
                    _SHOW_INT,
                    "type Num = int",
                    'instance Show[Num]\n  def show(x) = "first%{x}"',
                    "let n: Num = 1",
                    'let between = "%{Show::show(n)}%{Show::show(2)}"',
                    'instance Show[Num]\n  def show(x) = "m%{x}"',
                ),
                {
                    "between": TextValue("first1i2"),
                    '"%{Show::show(n)}%{Show::show(2)}"': TextValue("m1i2"),
                },
            ),
            "one in a scope replaces the root's": History(
                (
                    _SHOW,
                    _SHOW_INT,
                    'scope Kit\n  instance Show[int]\n    def show(x) = "kit"\nend Kit',
                ),
                {"show(1)": TextValue("kit")},
            ),
        },
    )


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


def test_a_redeclared_trait_applies_to_later_instances_only(tmp_path: Path) -> None:
    replacement = "trait D[A]\n  def e(x: A) -> int = 5"
    boom = "let boom = [1][9]"
    assert_histories(
        tmp_path,
        {
            "its members and defaults": History(
                (
                    'trait D[A]\n  def d(x: A) -> text = "one"',
                    "instance old: D[int]",
                    'trait D[A]\n  def d(x: A) -> text = "two"\n  def e(x: A) -> int = 5',
                    "instance new: D[int]",
                ),
                {
                    "old.d(1)": TextValue("one"),
                    "new.d(1)": TextValue("two"),
                    "new.e(1)": IntValue(5),
                    "old.e(1)": AglTypeError,
                },
            ),
            "its removed members": History(
                (
                    'trait D[A]\n  def d(x: A) -> text = "first"',
                    "instance old: D[int]",
                    "def retained(x: int) -> text = D::d(x)",
                    "def D::helper() -> int = 2",
                    Rejected(f"{replacement}\nD::d(1)"),
                    "let before = D::d(1)",
                    replacement,
                    "instance D[int]",
                ),
                {
                    "before": TextValue("first"),
                    "d(1)": AglScopeError,
                    "D::d(1)": UnknownMemberError,
                    "D::e(1)": IntValue(5),
                    "D::helper()": IntValue(2),
                    "retained(1)": TextValue("first"),
                    "old.d(1)": TextValue("first"),
                },
            ),
            "its retained subtrait": History(
                (
                    _SHOW,
                    "trait Both[A] extends Show[A]\n  def both(x: A) -> text",
                    'instance Show[int]\n  def show(x) = "s"',
                    'instance Both[int]\n  def both(x) = "b%{show(x)}"',
                    'def g[A]{Both[A]}(x: A) -> text = "%{show(x)}%{both(x)}"',
                    _SHOW,
                    'instance Show[int]\n  def show(x) = "later"',
                ),
                {"g(1)": TextValue("sbs"), "show(1)": TextValue("later")},
            ),
            "a function constrained by the old one": History(
                (
                    _SHOW,
                    'instance Show[int]\n  def show(x) = "old"',
                    "def g[A]{Show[A]}(x: A) -> text = show(x)",
                    _SHOW,
                    'instance Show[int]\n  def show(x) = "new"',
                ),
                {"g(1)": TextValue("old"), "show(1)": TextValue("new")},
            ),
            "not when its entry failed earlier": History(
                (
                    "trait T[A]\n  def d(x: A) -> text",
                    Fails(f"{boom}\nrecord Q\n  b: text\ntrait T[A]\n  def e(x: A) -> Q"),
                    'instance T[int]\n  def d(x) = "ok"',
                    "def g[A]{T[A]}(x: A) -> text = d(x)",
                ),
                {
                    "d(1)": TextValue("ok"),
                    "T::d(1)": TextValue("ok"),
                    "T::e(1)": UnknownMemberError,
                    "g(1)": TextValue("ok"),
                },
            ),
            "nor the record beside it": History(
                (
                    "record Q\n  b: text\ntrait T[A]\n  def d(x: A) -> Q",
                    Fails(f"{boom}\nrecord Q\n  c: int\ntrait T[A]\n  def d(x: A) -> Q"),
                    'instance T[int]\n  def d(x) = Q(b = "ok")',
                ),
                {"d(1).b": TextValue("ok")},
            ),
        },
    )


def test_a_trait_member_named_like_a_built_in_leaves_the_bare_name_the_built_in() -> None:
    s = repl_session()
    assert s.eval_entry("trait Pretty[A]\n  def render(self) -> text").ok
    assert s.eval_entry('instance Pretty[int]\n  def render(self) = "int"').ok

    qualified = s.eval_entry("Pretty::render(1)")
    bare = s.eval_entry("render(1)")

    assert qualified.value == TextValue("int")
    assert bare.value == TextValue("1")


def test_evidence_follows_the_instances_its_entry_initialised(tmp_path: Path) -> None:
    boom = "let boom = [1][9]"
    shown = (_SHOW, _SHOW_INT_UNNAMED, _SHOW_ARRAY_UNNAMED)
    assert_histories(
        tmp_path,
        {
            "a function of an uninitialised instance": History(
                (_SHOW, Fails(f"def f() -> text = show(1)\n{boom}\n{_SHOW_INT_UNNAMED}")),
                {"f()": AglScopeError},
            ),
            "a function of one inside another": History(
                (
                    _SHOW,
                    _SHOW_ARRAY_UNNAMED,
                    Fails(f"def f() -> text = show([1])\n{boom}\n{_SHOW_INT_UNNAMED}"),
                ),
                {"f()": AglScopeError},
            ),
            "shared by later entries": History(
                (
                    *shown,
                    'def f() -> text = "%{show([1])}%{show([2])}"',
                    'let first = "%{f()}%{show([3])}"',
                ),
                {
                    "first": TextValue("[i1][i2][i3]"),
                    '"%{f()}%{show([[4]])}"': TextValue("[i1][i2][[i4]]"),
                },
            ),
            "shared with an instance of the entry": History(
                (
                    _SHOW,
                    _SHOW_ARRAY_UNNAMED,
                    'def f() -> text = "%{show([1])}%{show([2])}"\n'
                    'instance Show[int]\n  def show(x) = "n%{x}"',
                ),
                {"f()": TextValue("[n1][n2]")},
            ),
            "a function before the failure": History(
                (*shown, Fails(f"def f() -> text = show([1])\n{boom}")),
                {"f()": TextValue("[i1]")},
            ),
            "a binding that failed": History(
                (*shown, Fails(f"{boom}\ndef f() -> text = show([1])")), {"boom": AglScopeError}
            ),
            "a redeclared instance": History(
                (
                    *shown,
                    "def f() -> text = show([1])",
                    'instance Show[int]\n  def show(x) = "new%{x}"',
                ),
                {"f()": TextValue("[i1]"), "show([1])": TextValue("[new1]")},
            ),
        },
    )


_CODE = (
    "record Code\n  value: int",
    'instance Show[Code]\n  def show(self) = "E%{self.value}"',
    "exception Failed extends Exception\n  code: Code",
)


def test_show_instances_render_values_and_exceptions_in_later_entries() -> None:
    s = repl_session()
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
    s = repl_session()
    for entry in (
        "record Tag[T]\n  item: T",
        "exception Failed\n  held: Tag[bool]",
        'instance[T]{Complete[T]} Show[Tag[T]]\n  def show(self) = "%{completions::[T]("t")}"',
    ):
        assert s.eval_entry(entry).ok
    shown = s.eval_entry('show([Failed(message = "no", held = Tag(item = true))])')

    assert shown.value == TextValue('[Failed(message = "no", held = "[\\"true\\"]")]')


def test_a_redeclared_parse_instance_reads_in_place_of_the_earlier_one() -> None:
    s = repl_session()
    declaration = "instance Parse[Mark]\n  def parse(source: text, origin) = Mark({})"
    read = "parse::[array[Mark]]('[\"x\"]')[0].n"
    assert s.eval_entry("record Mark\n  n: int").ok

    assert s.eval_entry(declaration.format(1)).ok
    first = s.eval_entry(read)
    assert s.eval_entry(declaration.format(2)).ok
    second = s.eval_entry(read)

    assert (first.value, second.value) == (IntValue(1), IntValue(2))


def test_an_alias_gets_its_notation_and_rendering_entry_by_entry() -> None:
    session = repl_session()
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
