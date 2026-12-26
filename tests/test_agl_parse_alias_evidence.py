"""Parse evidence selected for generic aliases."""

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_generic_alias_uses_its_parse_instance() -> None:
    source = """\
type Id[T] = T
instance[T] Parse[Id[T]]
  def parse(source, origin) = raise Abort(message = "custom")
def read[T](source: text) -> Id[T] = Parse::parse::[Id[T]](source)
let _ = read::[int]("1")
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok
    assert "custom" in str(result.error)
