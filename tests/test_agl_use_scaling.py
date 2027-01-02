"""Reading a module's ``use`` items does work linear in their number."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.semantics.values import IntValue, Value
from agnette.agm.cli_support.args import CheckArgs
from agnette.agm.commands import check as check_command
from tests._agl_helpers import agl_roots, eval_ok, repl_session_with_root
from tests.agl.ir_harness import completed_bindings, run_inline_ir
from tests.agl.loop_steps import assert_linear, loop_steps_in


def _run(host: str, root: Path, text: str, *results: str) -> tuple[Value | None, ...]:
    """Run *text*, an accepted ``script`` or ``repl`` entry over the modules in *root*.

    Returns the values of the root bindings *results* it makes.
    """
    if host == "repl":
        session = repl_session_with_root(root)
        eval_ok(session, text)
        return tuple(eval_ok(session, name).value for name in results)
    bindings = completed_bindings(
        run_inline_ir(text, roots=agl_roots(root), entry_path=root / "main.agl")
    )
    return tuple(bindings[name] for name in results)


def _write_program(root: Path, uses: int, form: str, callee: str) -> Path:
    (root / "lib.agl").write_text(
        "".join(f"def f{i}() -> int = {i}\n" for i in range(uses)), encoding="utf-8"
    )
    entry = root / "main.agl"
    entry.write_text(
        "import lib\n"
        + "".join(form.format(i=i) + "\n" for i in range(uses))
        + f"def r() -> int = {callee.format(i=uses - 1)}()\n",
        encoding="utf-8",
    )
    return entry


@pytest.mark.parametrize(
    ("form", "callee"),
    [
        ("use lib::f{i}", "f{i}"),
        ("use lib::f{i} as g{i}", "g{i}"),
        ("use lib::{{f{i} as g{i}}}", "g{i}"),
        ("use lib as g{i}", "g{i}::f{i}"),
    ],
    ids=("plain", "renamed", "tail", "module"),
)
def test_reading_use_items_costs_work_linear_in_their_number(
    tmp_path: Path, form: str, callee: str
) -> None:
    def check(uses: int) -> None:
        root = tmp_path / str(uses)
        root.mkdir()
        entry = _write_program(root, uses, form, callee)
        check_command.run(CheckArgs(files=[str(entry)]))

    assert_linear(check, 8)


@pytest.mark.parametrize("shape", ["distinct", "repeated"])
def test_reading_glob_uses_costs_work_linear_in_their_number(tmp_path: Path, shape: str) -> None:
    def check(globs: int) -> None:
        root = tmp_path / str(globs)
        root.mkdir()
        modules = globs if shape == "distinct" else 1
        for i in range(modules):
            (root / f"m{i}.agl").write_text(f"def f{i}() -> int = {i}\n", encoding="utf-8")
        if shape == "distinct":
            text = "".join(f"import m{i}\n" for i in range(globs))
            text += "".join(f"use m{i}::*\n" for i in range(globs))
        else:
            text = "import m0\n" + "use m0::*\n" * globs
        entry = root / "main.agl"
        entry.write_text(text + "def r() -> int = f0()\n", encoding="utf-8")
        check_command.run(CheckArgs(files=[str(entry)]))

    assert_linear(check, 5)


def _glob_program(root: Path, globs: int, *, binding: bool) -> str:
    """A script importing and globbing *globs* modules, then calling a function of the last.

    If *binding*, it binds a value read from each module, and from a scope of it, before that.
    """
    for i in range(globs):
        scope = f"scope K{i}\n  def g() -> int = {i}\nend K{i}\n" if binding else ""
        (root / f"m{i}.agl").write_text(f"def f{i}() -> int = {i}\n{scope}", encoding="utf-8")
    return (
        "".join(f"import m{i}\n" for i in range(globs))
        + "".join(f"use m{i}::*\n" for i in range(globs))
        + "".join(f"let v{j} = f{j}() + K{j}::g()\n" for j in range(globs if binding else 0))
        + f"f{globs - 1}()\n"
    )


@pytest.mark.parametrize("binding", [False, True], ids=("plain", "binding"))
@pytest.mark.parametrize("host", ["script", "repl"])
def test_glob_uses_of_a_script_or_repl_entry_cost_work_linear_in_their_number(
    tmp_path: Path, host: str, binding: bool
) -> None:
    """Binding a value discards only reads that can depend on it: one is bound per glob."""

    def run(globs: int) -> None:
        root = tmp_path / str(globs)
        root.mkdir()
        _run(host, root, _glob_program(root, globs, binding=binding))

    assert_linear(run, 4)


@pytest.mark.parametrize("host", ["script", "repl"])
def test_a_glob_use_reads_a_scoped_binding_only_from_where_the_walk_binds_it(
    tmp_path: Path, host: str
) -> None:
    (tmp_path / "m.agl").write_text("def g() -> int = 1\n", encoding="utf-8")

    text = (
        "import m\nuse m::*\n\nscope S\n  use T::*\n  let a = g()\n"
        "\n"
        "  scope T\n    let g = 7\n  end T\n\n  let b = g\nend S\n"
        "\n"
        "let above = S::a\nlet below = S::b\n"
    )

    # ``g`` is ``m::g`` above the scope ``T``'s binding and ``T::g`` below it.
    assert _run(host, tmp_path, text, "above", "below") == (IntValue(1), IntValue(7))


@pytest.mark.parametrize("host", ["script", "repl"])
def test_a_first_name_beneath_globs_is_read_before_and_after_a_scope_binds_it(
    tmp_path: Path, host: str
) -> None:
    (tmp_path / "m.agl").write_text("scope K\n  def x() -> int = 1\nend K\n", encoding="utf-8")
    text = (
        "import m\nuse m::*\nuse T::*\n\n"
        "scope T\n  let a = K::x()\n  let K = 2\n  let b = K\nend T\n"
        "\n"
        "let before = T::a\nlet after = T::b\n"
    )

    assert _run(host, tmp_path, text, "before", "after") == (IntValue(1), IntValue(2))


def _scoped_glob_program(root: Path, globs: int) -> str:
    """A script globbing *globs* modules, declaring as many scopes and reading one scope each."""
    for i in range(globs):
        scope = f"scope K{i}\n  def g() -> int = {i}\nend K{i}\n"
        (root / f"m{i}.agl").write_text(f"def f{i}() -> int = {i}\n{scope}", encoding="utf-8")
    return (
        "".join(f"import m{i}\n" for i in range(globs))
        + "".join(f"use m{i}::*\n" for i in range(globs))
        + "".join(f"scope S{j}\n  let w = f{j}()\nend S{j}\n" for j in range(globs))
        + "".join(f"let v{j} = K{j}::g()\n" for j in range(globs))
    )


@pytest.mark.parametrize("host", ["script", "repl"])
def test_a_name_beneath_globs_costs_work_linear_in_their_number(tmp_path: Path, host: str) -> None:
    """A name is asked only of the globs that can expose it, not of every glob."""

    def run(globs: int) -> None:
        root = tmp_path / str(globs)
        root.mkdir()
        _run(host, root, _scoped_glob_program(root, globs))

    assert_linear(run, 4)


@pytest.mark.parametrize("mistyped", ["Color::Rde", "Rde", "fn(c: Color::Rde) => c"])
def test_a_mistyped_name_does_not_cost_more_with_each_retained_glob(
    tmp_path: Path, mistyped: str
) -> None:
    def steps(globs: int) -> int:
        root = tmp_path / str(globs)
        root.mkdir()
        session = repl_session_with_root(root)
        regions = [f"scope s{i}\n  enum E{i}\n    | A{i}\nend s{i}\n" for i in range(globs)]
        eval_ok(session, "".join(regions))
        eval_ok(session, "".join(f"use s{i}::*\n" for i in range(globs)))
        eval_ok(session, "enum Color\n  | Red\n  | Green")
        session.eval_entry("Color::Blue")  # Loads what the first error of a process needs.
        return loop_steps_in(lambda: session.eval_entry(mistyped))

    assert steps(8) < 2 * steps(1)
