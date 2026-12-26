"""JSON casts leave opaque JSON subtrees intact."""

from __future__ import annotations

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_cast_to_array_of_json_accepts_deep_shared_elements(
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = """\
var value = 0 as json
for _ in 1 to 5000 do
  value := [value, value] as json
done
print((value as array[json]).size())
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)

    assert result.ok, result.diagnostics or result.error
    assert capsys.readouterr().out == "2\n"
