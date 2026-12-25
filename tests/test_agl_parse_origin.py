"""The builtin ``ParseOrigin`` enum: its declaration and the values the host builds."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import HiddenMemberError
from agnette.agl.runtime.parse_origin import parse_origin_value
from agnette.core.origin import OriginKind
from tests.agl.ir_harness import evaluate_ir, evaluate_ir_output, lower_inline_ir
from tests.test_agl_typecheck import reject_at

_IMPORT = "import std/value::ParseOrigin\n"


@pytest.mark.parametrize(
    ("kind", "config_dir", "spelled"),
    (
        (OriginKind.ARGUMENT, None, "ParseOrigin::Argument"),
        (OriginKind.ENVIRONMENT, None, "ParseOrigin::Environment"),
        (OriginKind.CONFIG, Path("/etc/app"), 'ParseOrigin::Config("/etc/app")'),
    ),
)
def test_host_built_origin_equals_the_source_built_one(
    kind: OriginKind, config_dir: Path | None, spelled: str
) -> None:
    source = f"{_IMPORT}let origin = {spelled}\norigin"
    nominals = lower_inline_ir(source).builtin_nominals

    built = parse_origin_value(kind, config_dir, nominals=nominals)

    assert built == evaluate_ir(source)["origin"]


def test_config_directory_must_be_valid_text() -> None:
    nominals = lower_inline_ir(_IMPORT + "()\n").builtin_nominals
    with pytest.raises(ValueError):
        parse_origin_value(OriginKind.CONFIG, Path("/tmp/\udcff"), nominals=nominals)


_OWN_DECLARATIONS = (
    "builtin type path = text\n"
    "builtin enum ParseOrigin\n"
    "  | Argument\n"
    "  | Environment\n"
    "  | Config(dir: path)\n"
    "  | Program\n"
)


@pytest.mark.parametrize(
    ("kind", "config_dir", "spelled"),
    (
        (OriginKind.ARGUMENT, None, "ParseOrigin::Argument"),
        (OriginKind.CONFIG, Path("/etc/app"), 'ParseOrigin::Config("/etc/app")'),
    ),
)
def test_host_built_origin_follows_a_programs_own_declaration(
    kind: OriginKind, config_dir: Path | None, spelled: str
) -> None:
    source = f"{_OWN_DECLARATIONS}let origin = {spelled}\norigin"
    nominals = lower_inline_ir(source, default_stdlib=False).builtin_nominals

    built = parse_origin_value(kind, config_dir, nominals=nominals)

    assert built == evaluate_ir(source, default_stdlib=False)["origin"]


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
