"""Regression tests for alias joins containing exact trait arguments."""

from pathlib import Path

from tests.test_agl_alias_joins import _joined


def test_generic_join_drops_alias_with_distinct_trait_arguments(tmp_path: Path) -> None:
    declarations = """
trait Tr[A]
  def get(self) -> A
"""
    left = '"a" as Tag[Tr[P]]'
    right = '"b" as Tag[Tr[R]]'
    assert _joined(tmp_path / "array", f"[{left}, {right}]", declarations) == "array[text]"
    assert _joined(tmp_path / "call", f"pick({left}, {right}, {right})", declarations) == "text"
