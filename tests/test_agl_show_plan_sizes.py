"""A show plan is linear in the distinct types it reaches."""

from __future__ import annotations

from agnette.agl.ir.nodes import IrShowEvidence
from tests.agl.ir_harness import lower_ir, program_nodes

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


def test_only_definitions_needing_evidence_are_keyed_by_type_arguments() -> None:
    [show] = program_nodes(lower_ir(_SOURCE), IrShowEvidence)

    # The options, the holder, one ``Shared`` and one ``Keyed`` per type argument.
    assert len(show.plan.definitions) == 6
