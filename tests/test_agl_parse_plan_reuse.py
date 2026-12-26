"""Repeated parse sites of one type each read their own source."""

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


@pytest.mark.parametrize("custom_root", [False, True])
def test_repeated_closed_parse_sites_each_read_their_own_source(
    capsys: pytest.CaptureFixture[str], custom_root: bool
) -> None:
    declarations = "\n".join(
        f"record R{i}\n  value: {'Tag' if i == 0 else f'R{i - 1}'}" for i in range(12)
    )
    nested = '{"value": ' * 12 + '"%s"' + "}" * 12
    sites = "\n".join(f"let _ = parse::[R11]('{nested % f'#{site}'}')" for site in range(12))
    root_instance = (
        """\
instance Parse[R11]
  def parse(source: text, origin) =
    raise CastError(message = "fallback", source-type = "text", target-type = "R11", raw = source)
"""
        if custom_root
        else ""
    )
    source = f"""\
record Tag
  value: text
var readings = ""
instance Parse[Tag]
  def parse(source: text, origin) =
    readings := readings ++ source
    Tag(source)
{declarations}
{root_instance}
{sites}
print(readings)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.error
    assert capsys.readouterr().out == "".join(f"#{site}" for site in range(12)) + "\n"
