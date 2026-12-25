"""Rendering types that nest themselves at ever larger alias spellings."""

from __future__ import annotations

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.pipeline import RunResult
from tests._agl_helpers import run_inline_code

_SOURCE = """\
record Oth[T]
  item: T

record Grown[A]
  t: Oth[A]
  n: Option[Grown[same[A]]]

{alias}

instance[T]{constraints} Show[Oth[T]]
  def show(self) = "o"

def f[T](x: Grown[T]) -> text = "%{{x}}"

print(f(Grown(Oth(1), None)))
"""


def _run(alias: str, constraints: str) -> RunResult:
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    return run_inline_code(runtime, _SOURCE.format(alias=alias, constraints=constraints))


@pytest.mark.parametrize("alias", ["type same[T] = T", "type same[T] = int"], ids=["id", "phantom"])
def test_a_type_growing_only_through_an_alias_argument_renders(
    alias: str, capsys: pytest.CaptureFixture[str]
) -> None:
    result = _run(alias, "")

    assert result.ok, result.error
    assert capsys.readouterr().out == 'Grown(t = "o", n = Option::None)\n'


def test_an_instance_needing_more_for_every_alias_spelling_is_refused() -> None:
    result = _run("type same[T] = T", "{Complete[T]}")

    assert not result.ok
    [diagnostic] = result.diagnostics
    assert "unboundedly" in diagnostic.message
