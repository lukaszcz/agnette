"""The builtin ``ParseOrigin`` enum's declaration."""

from __future__ import annotations

import pytest

from agnette.agl.diagnostics import HiddenMemberError
from tests.agl.ir_harness import evaluate_ir_output
from tests.test_agl_typecheck import reject_at


@pytest.mark.parametrize("member", ("Argument", "Environment", "Config", "Program"))
def test_the_prelude_does_not_export_the_members(member: str) -> None:
    reject_at(f"let origin = {member}\norigin", member, kind=HiddenMemberError)


def test_a_program_may_declare_its_own_parse_origin() -> None:
    source = (
        "enum ParseOrigin\n  | Program\n"
        "let own = case ParseOrigin::Program of\n  | ParseOrigin::Program => 1\n"
        "print(own)"
    )
    assert evaluate_ir_output(source) == "1\n"


@pytest.mark.parametrize(
    "members",
    (
        "Argument\n  | Program",
        "Argument\n  | Environment\n  | Config(dir: int)\n  | Program",
    ),
)
def test_a_differing_builtin_declaration_is_rejected(members: str) -> None:
    declaration = f"builtin enum ParseOrigin\n  | {members}"
    reject_at(f"{declaration}\n()", declaration, default_stdlib=False)
