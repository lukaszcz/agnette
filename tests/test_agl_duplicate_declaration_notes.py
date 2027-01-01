"""A duplicate declaration points back at the declaration that first took the name."""

from __future__ import annotations

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.scope.symbols import DuplicateDeclarationError
from tests.agl.module_graph import resolve_entry


@pytest.mark.parametrize(
    ("source", "first"),
    [
        pytest.param("def f() -> int = 1\ndef f() -> int = 2\n", (1, 1), id="def-def"),
        pytest.param("record W\n  a: int\nlet W = 1\n", (1, 1), id="binding-after-type"),
        pytest.param("let W = 1\nrecord W\n  a: int\n", (1, 1), id="type-after-binding"),
        pytest.param("record W\n  a: int\nenum W\n  | A\n", (1, 1), id="type-after-type"),
        pytest.param("enum E\n  | A\n  | A\n", (2, 3), id="enum-member"),
        pytest.param(
            "let Region = 1\n\nscope Region\n  def g() -> int = 1\nend Region\n",
            (1, 1),
            id="scope-after-binding",
        ),
        pytest.param(
            "scope Region\n  def g() -> int = 1\nend Region\n\nlet Region = 1\n",
            (1, 1),
            id="binding-after-scope",
        ),
        pytest.param("def f(a: int, a: int) -> int = 1\n", (1, 7), id="parameter"),
        pytest.param(
            "def f() -> int =\n  let twice = 1\n  let twice = 2\n  twice\n",
            (2, 3),
            id="block-binding",
        ),
    ],
)
def test_duplicate_declaration_notes_the_first_declaration(
    source: str, first: tuple[int, int]
) -> None:
    with pytest.raises(DuplicateDeclarationError) as caught:
        resolve_entry(source, default_stdlib=False)

    error = caught.value
    assert [(span.start_line, span.start_col) for _note, span in error.related] == [first]
    assert error.span is not None
    assert (error.span.start_line, error.span.start_col) > first
    assert error.to_diagnostic().related[0].line == first[0]


@pytest.mark.parametrize(
    ("earlier", "entry"),
    [
        pytest.param("let Boom = 1", "record Boom\n  code: int", id="binding"),
        pytest.param(
            "scope Region\n  def g() -> int = 1\nend Region", "def Region() -> int = 1", id="scope"
        ),
        pytest.param(
            "record Base\n\ntype Alias = Base",
            "let Alias = 1",
            id="binding-over-constructing-alias",
        ),
        pytest.param(
            "record Base\n\ntype Alias = Base",
            "def Alias() -> int = 1",
            id="function-over-constructing-alias",
        ),
        pytest.param(
            "scope S\n  record Base\n\n  type Alias = Base\nend S",
            "def S::Alias() -> int = 1",
            id="scoped-function-over-constructing-alias",
        ),
        pytest.param(
            "scope S\n  record Base\n\n  type Alias = Base\nend S",
            "scope S\n  let Alias = 1\nend S",
            id="scoped-binding-over-constructing-alias",
        ),
    ],
)
def test_a_name_an_earlier_repl_entry_declared_has_no_note(earlier: str, entry: str) -> None:
    """Its line would read as one of the rejected entry's own."""
    session = ReplSession(default_stdlib=False)
    assert session.eval_entry(earlier).ok

    failure = session.eval_entry(entry).failure

    assert isinstance(failure, DuplicateDeclarationError)
    assert failure.related == ()
