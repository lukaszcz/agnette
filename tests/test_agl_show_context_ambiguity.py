"""Ambiguous instance contexts reached by derived Show."""

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_nested_show_reports_ambiguous_context() -> None:
    source = """\
record Triple[A, B, C]
  a: A
  b: B
  c: C
record Box[T]
  value: T
type Count = int
instance[T]{Complete[T]} Show[Box[T]]
  def show(self) = "box"
""" + (
        "def showbox[T]{Complete[Triple[Count, int, T]], Complete[Triple[int, Count, T]]}"
        "(x: Box[Triple[Count, Count, T]]) -> text =\n  show([x])\n()\n"
    )
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok
    assert any("ambiguous" in diagnostic.message for diagnostic in result.diagnostics)
