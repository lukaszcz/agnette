"""Explicit Show evidence is preserved when rendering nested values."""

from __future__ import annotations

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_nested_alias_element_uses_given(capsys: pytest.CaptureFixture[str]) -> None:
    source = """\
type Id[T] = T

def display[T]{Show[Id[T]]}(item: Id[T]) -> unit =
  print(item)
  print([item])
  print([[item]])
  print({"item": item})

let custom: Show[Id[int]] = Show(show = fn(x: Id[int]) => "custom")
display::{custom}(1)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.error
    assert capsys.readouterr().out == 'custom\n["custom"]\n[["custom"]]\n{"item": "custom"}\n'


def test_alias_and_plain_given_are_distinct(capsys: pytest.CaptureFixture[str]) -> None:
    source = """\
type Id[T] = T

def display[T]{Show[T], Show[Id[T]]}(plain: T, aliased: Id[T]) -> unit =
  print([plain])
  print([aliased])

let normal: Show[int] = Show(show = fn(x: int) => "normal")
let custom: Show[Id[int]] = Show(show = fn(x: Id[int]) => "custom")
display::{normal, custom}(1, 2)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.error
    assert capsys.readouterr().out == '["normal"]\n["custom"]\n'
