"""Explicit evidence on a trait-value member with constraints of its own: `f.fmt::{sb}(…)`."""

from __future__ import annotations

import pytest

from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_entry

_TRAITS = """\
trait Show[A]
  def show(x: A) -> text

trait Fmt[A]
  def fmt[B]{Show[B]}(x: A, y: B) -> text

trait Sub[A] extends Fmt[A]
  def sub(x: A) -> text

"""


def _use(receiver: str, entries: str) -> str:
    """A caller whose given ``g`` is a ``Fmt`` (``f``) or a ``Sub`` (``s``) and calls its member."""
    trait = {"f": "Fmt", "s": "Sub"}[receiver]
    return (
        _TRAITS
        + f"def use[A, B]{{{receiver}: {trait}[A], sb: Show[B]}}(x: A, y: B) -> text =\n"
        + f"  {receiver}.fmt::{{{entries}}}(x, y)\n"
    )


@pytest.mark.parametrize("receiver", ["f", "s"])
@pytest.mark.parametrize("entries", ["sb", "_"])
def test_a_member_value_call_takes_only_the_members_own_entries(
    receiver: str, entries: str
) -> None:
    resolve_and_check_entry(_use(receiver, entries))


@pytest.mark.parametrize("receiver", ["f", "s"])
def test_the_receiver_is_not_an_entry_of_the_member(receiver: str) -> None:
    with pytest.raises(AglTypeError):
        resolve_and_check_entry(_use(receiver, f"{receiver}, sb"))
