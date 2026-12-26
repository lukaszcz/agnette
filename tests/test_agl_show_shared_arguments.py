"""Show planning shares repeated type arguments."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from agnette.agl.ir.show_plans import ShowNode
from agnette.agl.semantics import show_plans
from agnette.agl.semantics.types import Type
from tests.agl.ir_harness import lower_ir


def test_shared_alias_arguments_do_not_expand_exponentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    count = 0
    original = show_plans._Builder.node

    def counted(
        self: show_plans._Builder[object], typ: Type, slots: Mapping[str, int]
    ) -> ShowNode | None:
        nonlocal count
        count += 1
        return original(self, typ, slots)

    monkeypatch.setattr(show_plans._Builder, "node", counted)
    aliases = ["type A0 = int"]
    aliases.extend(f"type A{i} = Pair[A{i - 1}, A{i - 1}]" for i in range(1, 17))
    source = "\n".join(
        [
            "record Pair[A, B]\n  left: A\n  right: B",
            *aliases,
            'instance Show[A0]\n  def show(self) = "number"',
            "def display(x: A16) -> unit = print(x)",
        ]
    )
    lower_ir(source)
    assert count < 200
