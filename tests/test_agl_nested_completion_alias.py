"""Completion of nested optionals does not require payload evidence."""

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_nested_optional_ignores_ambiguous_payload_completion() -> None:
    source = """\
record Triple[A, B, C]
  a: A
  b: B
  c: C
type Count = int
def complete[T]{Complete[Triple[Count, int, T]], Complete[Triple[int, Count, T]]}() -> array[text] =
  completions::[Option[Option[Triple[Count, Count, T]]]]("")
()
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.diagnostics
