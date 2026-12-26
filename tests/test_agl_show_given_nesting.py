"""Explicit Show evidence is preserved when rendering nested values."""

from __future__ import annotations

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_nested_instance_context_uses_given(capsys: pytest.CaptureFixture[str]) -> None:
    source = """\
record Box[T, U]
  item: T
  other: U

instance[T, U]{Show[array[T]]} Show[Box[T, U]]
  def show(self) = show([self.item])

def display[T, U]{Show[array[T]]}(box: Box[T, U]) -> unit =
  print(box)
  print([box])

let custom: Show[array[int]] = Show(show = fn(x: array[int]) => "custom")
display::{custom}(Box(7, true))
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.error
    assert capsys.readouterr().out == 'custom\n["custom"]\n'
