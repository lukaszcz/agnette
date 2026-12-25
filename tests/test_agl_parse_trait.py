"""The ``Parse`` trait beyond what its programs show: refused effects, host interrupts, and how
its member is named."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.runtime.request import AgentRequest
from tests._agl_helpers import check_agl_program, run_inline_code
from tests._agl_testing_helpers import run_the_test, source_of_test
from tests.test_agl_scope import reject_scope

_ASKING = """\
record Reply
  text: text

instance Parse[Reply]
  def parse(source: text, origin) = Reply(text = ask(source))
"""


def test_a_parameter_whose_parse_instance_needs_a_missing_one_is_rejected(tmp_path: Path) -> None:
    source = (
        "trait Mark[A]\n  def mark(self) -> int\n"
        "record Wrapped[T]\n  value: T\n"
        "instance[T]{Mark[T], Parse[T]} Parse[Wrapped[T]]\n"
        "  def parse(source, origin) = Wrapped(value = parse::[T](source))\n"
        "program def main(x: Wrapped[int]) -> unit = ()\n"
    )
    with pytest.raises(AglTypeError):
        check_agl_program(tmp_path, {"entry": source})


def test_a_refused_effect_is_raised_instead_of_the_derived_reading(tmp_path: Path) -> None:
    body = "let _ = try-parse::[Reply]('Reply(text = \"x\")')\n"

    error, refused = run_the_test(tmp_path, source_of_test(body, header=_ASKING))

    assert error is not None
    assert error.type_name == "BlockedEffectError"
    assert refused == ["agent"]


def test_a_host_interrupt_propagates_past_the_derived_reading() -> None:
    def interrupted(request: AgentRequest) -> str:
        raise KeyboardInterrupt

    runtime = PipelineDriver(
        resolve_agent_spec=None, get_sandbox_context=None, agent_dispatcher=interrupted
    )

    with pytest.raises(KeyboardInterrupt):
        run_inline_code(runtime, _ASKING + "let _ = parse::[Reply]('Reply(text = \"x\")')\n()\n")


@pytest.mark.parametrize(
    ("header", "spelling"),
    [
        ("import std/value::parse", "Parse::parse"),
        ("import std/value::{show}", "Show::show"),
        ("import std/value hiding parse", "Parse::parse"),
        ("export std/value::{parse}", "Parse::parse"),
        ("import std/value\nuse std/value::parse", "Parse::parse"),
        (
            "use S::shout\n\nscope S\n  trait Loud[A]\n    def shout(a: A) -> text\nend S",
            "Loud::shout",
        ),
    ],
)
def test_naming_a_trait_member_without_its_trait_says_where_it_is(
    header: str, spelling: str
) -> None:
    assert spelling in str(reject_scope(f"{header}\n()\n"))
