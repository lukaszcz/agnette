"""Showing a type whose arguments repeat costs work in its written size, not its expanded one."""

from __future__ import annotations

import pytest

from agnette.agl.pipeline import PipelineDriver
from tests._agl_helpers import run_inline_code


def test_shared_alias_arguments_do_not_expand_exponentially(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The deepest alias expands to 2**60 arguments: planning each one would never end."""
    depth = 60
    aliases = ["type A0 = int"]
    aliases.extend(f"type A{i} = Pair[A{i - 1}, A{i - 1}]" for i in range(1, depth + 1))
    source = "\n".join(
        [
            "record Pair[A, B]\n  left: A\n  right: B",
            *aliases,
            'instance Show[A0]\n  def show(self) = "number"',
            f"def display(x: A{depth}) -> unit = print(x)",
            "let number: A0 = 1",
            "let pair: A1 = Pair(number, number)",
            "print(pair)",
        ]
    )

    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)

    assert result.ok, result.diagnostics
    assert capsys.readouterr().out.count("number") == 2
