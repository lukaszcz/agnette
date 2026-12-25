"""A show plan is linear in the distinct types it reaches."""

from __future__ import annotations

import pytest

from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.semantics import evidence
from tests.agl.ir_harness import lower_ir

_SOURCE = """\
record Tag[T]
  item: T

instance[T]{Complete[T]} Show[Tag[T]]
  def show(self) = "tag"

record Shared[A]
  value: A
  next: Option[Shared[A]]

record Keyed[A]
  tag: Tag[A]
  next: Option[Keyed[A]]

record Holder
  a: Keyed[bool]
  b: Keyed[int]
  c: Keyed[text]
  d: Shared[Keyed[bool]]
  e: Shared[Keyed[int]]

program def main() -> unit =
  print(None as Option[Holder])
"""


def test_only_definitions_needing_evidence_are_keyed_by_type_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plans: list[ShowPlan] = []
    build = evidence.show_plan

    def recording(*args: object) -> object:
        built = build(*args)
        assert built is not None
        plans.append(built[0])
        return built

    monkeypatch.setattr(evidence, "show_plan", recording)

    lower_ir(_SOURCE)

    # The options, the holder, one ``Shared`` and one ``Keyed`` per type argument.
    assert [len(plan.definitions) for plan in plans] == [6]
