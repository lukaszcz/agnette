"""Shared assertions over rendered CLI help."""

from __future__ import annotations

from collections.abc import Collection
from unittest import mock

from typer.main import get_command

import agnette.agm.cli as cli
import agnette.agm.commands.exec as exec_command
from agnette.agm.cli_support.execution_options import EXECUTION_OPTION_SPECS
from agnette.config.engine_keys import ENGINE_KEY_NAMES

#: Every flag spelling of the shared execution options.
EXECUTION_OPTION_FLAGS = frozenset(
    flag
    for spec in EXECUTION_OPTION_SPECS
    for declaration in spec.declarations
    for flag in declaration.split("/")
)


def execution_options_section(text: str) -> str:
    """Return the body of *text*'s ``Execution options`` section."""
    _, heading, rest = text.partition("Execution options:\n")
    assert heading, "no Execution options section"
    section, _, _ = rest.partition("\n\n")
    return section


def execution_options_is_last(text: str) -> bool:
    """Report whether *text*'s ``Execution options`` section ends it."""
    return "\n\n" not in text.partition("Execution options:\n")[2].rstrip("\n")


def _is_engine_flag(flag: str) -> bool:
    """Report whether *flag* spells an engine setting, bare or qualified, positive or negative."""
    name = flag.removeprefix("--").removeprefix("no-").removeprefix("std.config.")
    return name in ENGINE_KEY_NAMES


def assert_lists_execution_options(text: str) -> None:
    """Assert *text*'s ``Execution options`` lists the shared flags and engine settings only."""
    section = execution_options_section(text)
    listed = {token for token in section.split() if token.startswith("--")}
    assert EXECUTION_OPTION_FLAGS <= listed
    assert all(flag in EXECUTION_OPTION_FLAGS or _is_engine_flag(flag) for flag in listed)
    assert "Engine settings:" not in text


def print_exec_help(
    *,
    tokens: list[str],
    file: str | None,
    code: str | None,
    program: str | None = None,
    module_paths: list[str] | None = None,
    no_stdlib: bool = False,
) -> bool:
    """Run ``agm exec`` with *tokens* after its source; report whether it printed help instead.

    A program that would run is not run.
    """
    options = [
        *(("-c", code) if code is not None else ()),
        *(("-p", program) if program is not None else ()),
        *(argument for path in module_paths or () for argument in ("-I", path)),
        *(("--no-stdlib",) if no_stdlib else ()),
    ]
    source = () if file is None else (file,)
    with mock.patch.object(exec_command, "run") as run:
        try:
            get_command(cli.app).main(
                ["exec", *options, *source, *tokens], prog_name="agm", standalone_mode=False
            )
        except SystemExit as exit_request:
            if exit_request.code != 0:
                raise
    return not run.called


#: The engine settings that also have a negative flag, rendered beside the positive one.
_NEGATABLE_ENGINE_SETTINGS = ("trace", "strict-json", "timeout", "debug")


def assert_lists_engine_settings(text: str, *, qualified: Collection[str] = ()) -> None:
    """Assert *text*'s ``Execution options`` section lists every engine setting.

    Each setting is listed under its bare flag, or, for a name in *qualified*,
    under its ``--std.config.`` flag; a negatable one lists its negative beside it.
    """

    def flag(name: str, prefix: str = "") -> str:
        return f"--{prefix}std.config.{name}" if name in qualified else f"--{prefix}{name}"

    tokens = execution_options_section(text).split()
    pairs = [
        (t, before)
        for t, before in zip(tokens, ["", *tokens], strict=False)
        if t.startswith("--") and t not in EXECUTION_OPTION_FLAGS
    ]
    listed = {t for t, before in pairs if before != "/"}
    negatives = {t for t, before in pairs if before == "/"}
    assert listed == {flag(name) for name in ENGINE_KEY_NAMES}
    assert negatives == {flag(name, "no-") for name in _NEGATABLE_ENGINE_SETTINGS}
