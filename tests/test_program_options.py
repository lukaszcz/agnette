"""Tests for ``cli_support.program_options``: the type-directed CLI projection
shared by engine keys and program parameters, and the ``click`` command a
``program def`` is built into.
"""

from __future__ import annotations

import re
from dataclasses import replace
from itertools import permutations

import click
import pytest
from typer.core import TyperGroup, TyperOption

from agnette.agl.attributes import ProgramOptionSpec
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id
from agnette.agl.modules.ids import ENTRY_ID, STD_CONFIG_ID, ModuleId
from agnette.agl.runtime.arguments import (
    NativeText,
    OptionSome,
    decode_param_value,
    option_none_raw,
)
from agnette.agl.runtime.engine_config import (
    engine_setting_params,
    split_engine_values,
)
from agnette.agl.runtime.option import none_value, some_value
from agnette.agl.runtime.types import HostParamInfo, ProgramDeclInfo, ProgramParamInfo
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import create_seeded_type_table
from agnette.agl.semantics.types import (
    BUILTIN_ALIAS_TYPES,
    BUILTIN_PRELUDE_TYPES,
    RESERVED_ID,
    ArrayType,
    BoolType,
    EnumType,
    IntType,
    JsonType,
    TextType,
    Type,
    is_path_type,
)
from agnette.agl.semantics.values import ArrayValue, BoolValue, IntValue, TextValue, Value
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.type_schema import build_param_decoder
from agnette.agl.zones import ParamZone
from agnette.agm.cli_support.engine_seeds import parse_engine_flags
from agnette.agm.cli_support.program_options import (
    EXEC_RESERVED_FLAGS,
    HELP_FLAGS,
    REGISTERED_RESERVED_FLAGS,
    DuplicateOptionFlagError,
    ExecTail,
    ParsedTail,
    ProgramCommand,
    ProgramHelpRequested,
    ReservedFlagError,
    build_program_command,
    engine_command,
    exec_program_name,
    program_help_requested,
    protect_host_option_values,
    split_exec_tail,
)
from agnette.core.origin import HostValue, ValueOrigin
from agnette.host_params.projection import ValueForm, native_raw_value, project_option
from tests._agl_helpers import (
    EMPTY_REACHABLE,
    discover_program_declarations_from_source,
    next_decl_id,
    raw_values,
)
from tests._help_helpers import assert_lists_execution_options, execution_options_is_last

_PATH = BUILTIN_ALIAS_TYPES["path"]
_SPAN = SourceSpan(1, 1, 1, 2, 0, 1)
_TABLE = create_seeded_type_table()


def _option_type(inner: Type) -> EnumType:
    return EnumType(
        name="Option",
        type_args=(inner,),
        module_id=RESERVED_ID,
        decl_id=require_reserved_nominal_id("Option"),
    )


def _optional_type(inner: Type) -> EnumType:
    return EnumType(
        name="Optional",
        type_args=(inner,),
        module_id=ModuleId.from_path("std/optional"),
        decl_id=next_decl_id(),
    )


def _param(
    name: str,
    typ: Type,
    kind: ParamZone = ParamZone.NAMED_ONLY,
    *,
    has_default: bool = False,
    external: str | None = None,
    short: str | None = None,
    env: str | None = None,
    metavar: str | None = None,
    hidden: bool = False,
    doc: str | None = None,
    cli_positional: bool = False,
) -> ProgramParamInfo:
    return ProgramParamInfo(
        name=name,
        kind=kind,
        type=typ,
        has_default=has_default,
        span=_SPAN,
        cli=ProgramOptionSpec(
            name=name if external is None else external,
            short=short,
            env=env,
            metavar=metavar,
            hidden=hidden,
            doc=doc,
            cli_positional=cli_positional,
        ),
    )


def _program(*params: ProgramParamInfo, doc: str | None = None) -> ProgramDeclInfo:
    return ProgramDeclInfo(
        module=ENTRY_ID,
        scope_path=(),
        name="main",
        node_id=1,
        span=_SPAN,
        parameters=params,
        is_entry=True,
        doc=doc,
        reachable=EMPTY_REACHABLE,
    )


def _registered_command_flags() -> set[str]:
    """Return every option spelling a registered command declares."""
    import typer.main

    from agnette.agm import cli
    from agnette.agm.cli_dispatch import RegisteredProgramCommand, registered_run_options
    from agnette.config.context import current_config_context
    from agnette.packages.activation import CommandRegistration

    command = RegisteredProgramCommand(
        "tools run",
        "tools/run::main",
        CommandRegistration("tools", "tools/run::main"),
        registered_run_options(click.Context(typer.main.get_command(cli.app))),
        current_config_context(),
    )
    return {
        flag
        for param in command.params
        if isinstance(param, TyperOption)
        for flag in (*param.opts, *param.secondary_opts)
    }


#: A parameter doc whose indented listing must print one item per line.
_LISTING_DOC = "Aspects, e.g.:\n  simplicity\n  efficiency"


def _keeps_listing_lines(help_text: str) -> bool:
    """Report whether *help_text* prints :data:`_LISTING_DOC`'s items on their own lines."""
    lines = [line.strip() for line in help_text.splitlines()]
    return "simplicity" in lines and lines[lines.index("simplicity") + 1] == "efficiency"


def _positional(parsed: ParsedTail) -> tuple[object, ...]:
    """Return the raw positional values of *parsed*."""
    return tuple(item.value for item in parsed.arguments.positional)


def _command(*params: ProgramParamInfo, doc: str | None = None) -> ProgramCommand:
    result = build_program_command(_program(*params, doc=doc), EXEC_RESERVED_FLAGS)
    assert isinstance(result, ProgramCommand)
    return result


def _module_param(
    module: ModuleId,
    name: str,
    typ: Type,
    *,
    scope_path: tuple[str, ...] = (),
    external: str | None = None,
    short: str | None = None,
    env: str | None = None,
    metavar: str | None = None,
    hidden: bool = False,
    doc: str | None = None,
) -> HostParamInfo:
    return HostParamInfo.module_param(
        module,
        scope_path,
        name,
        typ,
        ProgramOptionSpec(
            name=name if external is None else external,
            short=short,
            env=env,
            metavar=metavar,
            hidden=hidden,
            doc=doc,
        ),
    )


def _command_with_module_params(program: ProgramDeclInfo, *params: HostParamInfo) -> ProgramCommand:
    result = build_program_command(program, EXEC_RESERVED_FLAGS, params)
    assert isinstance(result, ProgramCommand)
    return result


# ---------------------------------------------------------------------------
# project_option
# ---------------------------------------------------------------------------


class TestProjectOption:
    def test_bool_projects_a_flag_pair_with_no_value(self) -> None:
        projected = project_option("verbose", BoolType())

        assert projected.flag == "--verbose"
        assert projected.negative_flag == "--no-verbose"
        assert projected.takes_value is False
        assert projected.value_form is ValueForm.BOOL

    def test_text_projects_a_verbatim_value_flag_with_no_negative(self) -> None:
        projected = project_option("name", TextType())

        assert projected.flag == "--name"
        assert projected.negative_flag is None
        assert projected.takes_value is True
        assert projected.value_form is ValueForm.TEXT

    def test_option_projects_a_flag_pair_taking_a_value(self) -> None:
        projected = project_option("region", _option_type(TextType()))

        assert projected.flag == "--region"
        assert projected.negative_flag == "--no-region"
        assert projected.takes_value is True
        assert projected.value_form is ValueForm.OPTION

    def test_option_of_bool_still_projects_the_option_form(self) -> None:
        projected = project_option("flag", _option_type(BoolType()))

        assert projected.value_form is ValueForm.OPTION
        assert projected.negative_flag == "--no-flag"

    def test_optional_projects_a_default_aware_flag_pair(self) -> None:
        projected = project_option("file", _optional_type(TextType()))

        assert projected.flag == "--file"
        assert projected.negative_flag == "--no-file"
        assert projected.takes_value is True
        assert projected.value_form is ValueForm.OPTIONAL

    def test_agent_projects_a_host_agent_value(self) -> None:
        projected = project_option("worker", BUILTIN_PRELUDE_TYPES["Agent"])

        assert projected.negative_flag is None
        assert projected.takes_value is True
        assert projected.value_form is ValueForm.AGENT

    def test_every_other_type_projects_a_value_form_with_no_negative(self) -> None:
        for typ in (IntType(), ArrayType(elem=TextType())):
            projected = project_option("count", typ)
            assert projected.negative_flag is None
            assert projected.takes_value is True
            assert projected.value_form is ValueForm.VALUE

    def test_json_type_projects_the_json_value_form(self) -> None:
        projected = project_option("payload", JsonType())

        assert projected.negative_flag is None
        assert projected.takes_value is True
        assert projected.value_form is ValueForm.JSON

    def test_user_enum_named_agent_still_projects_as_value(self) -> None:
        user_agent = EnumType(name="Agent", module_id=ENTRY_ID, decl_id=next_decl_id())

        assert project_option("worker", user_agent).value_form is ValueForm.VALUE

    def test_flag_spelling_preserves_the_name_verbatim(self) -> None:
        assert project_option("my-flag", TextType()).flag == "--my-flag"

    def test_entry_module_enum_named_option_projects_as_value_not_option(self) -> None:
        """A user-declared ``enum Option[T]`` in the entry module shares the
        name but not the identity with the standard ``Option`` — it must not
        be misprojected as the ``Option`` shape (see ``is_standard_option_enum``)."""
        user_option = EnumType(
            name="Option", type_args=(TextType(),), module_id=ENTRY_ID, decl_id=next_decl_id()
        )

        projected = project_option("thing", user_option)

        assert projected.value_form is ValueForm.VALUE
        assert projected.negative_flag is None
        assert projected.takes_value is True

    def test_entry_module_enum_named_optional_projects_as_an_ordinary_value(self) -> None:
        user_optional = EnumType(
            name="Optional", type_args=(TextType(),), module_id=ENTRY_ID, decl_id=next_decl_id()
        )

        projected = project_option("thing", user_optional)

        assert projected.value_form is ValueForm.VALUE
        assert projected.negative_flag is None


# ---------------------------------------------------------------------------
# reserved flag inventories
# ---------------------------------------------------------------------------


class TestReservedFlags:
    def test_exec_reserves_exactly_the_flags_the_exec_command_declares(self) -> None:
        """The reserved set is derived from ``agm exec``'s own declarations,
        not restated. An unreserved host flag would silently shadow the
        program parameter advertised under it; a reserved one the command no
        longer declares would reject a parameter that could now claim it.
        ``agm exec`` recognizes the help flags itself instead of declaring
        them to Click, so they are reserved without appearing there.
        """
        import typer.main

        from agnette.agm import cli

        group = typer.main.get_command(cli.app)
        assert isinstance(group, TyperGroup)
        exec_command = group.commands["exec"]
        declared = {
            flag
            for param in exec_command.params
            if isinstance(param, TyperOption)
            for flag in (*param.opts, *param.secondary_opts)
        }

        assert declared | frozenset(HELP_FLAGS) == EXEC_RESERVED_FLAGS

    def test_every_flag_a_registered_command_declares_is_reserved(self) -> None:
        """Derived from the registered command's own declarations, as for ``agm exec``."""
        assert _registered_command_flags() <= REGISTERED_RESERVED_FLAGS

    def test_a_registered_command_declares_every_run_time_exec_flag(self) -> None:
        assert {"--echo", "--no-echo", "--max-call-depth"} <= _registered_command_flags()


# ---------------------------------------------------------------------------
# build_program_command: shape and reservation
# ---------------------------------------------------------------------------


class TestBuildProgramCommand:
    def test_positional_only_and_standard_params_are_positional_in_order(self) -> None:
        command = _command(
            _param("first", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("second", TextType(), ParamZone.STANDARD),
            _param("third", TextType(), ParamZone.NAMED_ONLY),
        )

        assert [p.name for p in command.positional] == ["first", "second"]

    def test_standard_and_named_only_params_are_options(self) -> None:
        command = _command(
            _param("first", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("second", TextType(), ParamZone.STANDARD),
            _param("third", TextType(), ParamZone.NAMED_ONLY),
        )

        assert [p.name for p, _projected in command.options] == ["second", "third"]

    def test_the_command_is_named_after_the_program_declaration(self) -> None:
        assert _command().command.name == "main"

    def test_the_programs_own_doc_becomes_the_command_help(self) -> None:
        assert _command(doc="Greets an addressee.").command.help == "Greets an addressee."

    def test_positional_only_param_is_never_reserved_checked(self) -> None:
        assert isinstance(
            build_program_command(
                _program(_param("help", TextType(), ParamZone.POSITIONAL_ONLY)), EXEC_RESERVED_FLAGS
            ),
            ProgramCommand,
        )

    def test_named_param_colliding_with_a_builtin_flag_is_rejected(self) -> None:
        result = build_program_command(_program(_param("help", TextType())), EXEC_RESERVED_FLAGS)

        assert result == ReservedFlagError(parameter="help", flag="--help", span=_SPAN)

    def test_named_param_named_like_an_engine_setting_shadows_its_bare_flag(self) -> None:
        params = engine_setting_params()
        result = build_program_command(
            _program(_param("timeout", TextType())), EXEC_RESERVED_FLAGS, params
        )

        assert isinstance(result, ProgramCommand)
        parsed = result.parse(["--timeout", "abc", "--std.config.timeout", "5s"])
        assert raw_values(parsed.arguments.named) == {"timeout": "abc"}
        assert parsed.params[(STD_CONFIG_ID, (), "timeout")].value == OptionSome("5s")

    def test_bool_param_colliding_only_via_its_negative_flag_is_rejected(self) -> None:
        # ``--no-stdlib`` is a reserved built-in host flag with no paired
        # ``--stdlib``, so only a bool param's negative form collides.
        result = build_program_command(_program(_param("stdlib", BoolType())), EXEC_RESERVED_FLAGS)

        assert result == ReservedFlagError(parameter="stdlib", flag="--no-stdlib", span=_SPAN)

    def test_bool_negative_colliding_with_another_params_positive_flag_is_rejected(self) -> None:
        result = build_program_command(
            _program(_param("cache", BoolType()), _param("no-cache", BoolType())),
            EXEC_RESERVED_FLAGS,
        )

        assert result == DuplicateOptionFlagError(
            first_parameter="cache", second_parameter="no-cache", flag="--no-cache", span=_SPAN
        )

    def test_option_negative_colliding_with_another_bool_params_positive_flag_is_rejected(
        self,
    ) -> None:
        result = build_program_command(
            _program(
                _param("region", _option_type(TextType())),
                _param("no-region", BoolType()),
            ),
            EXEC_RESERVED_FLAGS,
        )

        assert result == DuplicateOptionFlagError(
            first_parameter="region", second_parameter="no-region", flag="--no-region", span=_SPAN
        )

    def test_external_name_is_what_the_reservation_check_sees(self) -> None:
        result = build_program_command(
            _program(_param("tag", TextType(), external="help")), EXEC_RESERVED_FLAGS
        )

        assert result == ReservedFlagError(parameter="tag", flag="--help", span=_SPAN)

    def test_two_params_renamed_onto_the_same_external_name_collide(self) -> None:
        result = build_program_command(
            _program(
                _param("first", TextType(), external="shared"),
                _param("second", TextType(), external="shared"),
            ),
            EXEC_RESERVED_FLAGS,
        )

        assert result == DuplicateOptionFlagError(
            first_parameter="first", second_parameter="second", flag="--shared", span=_SPAN
        )

    def test_short_option_colliding_with_a_reserved_host_short_is_rejected(self) -> None:
        result = build_program_command(
            _program(_param("path", TextType(), short="p")), EXEC_RESERVED_FLAGS
        )

        assert result == ReservedFlagError(parameter="path", flag="-p", span=_SPAN)

    def test_exec_only_flags_are_free_on_a_registered_command(self) -> None:
        result = build_program_command(
            _program(
                _param("agent", BUILTIN_PRELUDE_TYPES["Agent"]),
                _param("stdlib", BoolType()),
                _param("path", TextType(), short="p"),
            ),
            REGISTERED_RESERVED_FLAGS,
        )

        assert isinstance(result, ProgramCommand)

    @pytest.mark.parametrize("flag", ["max-call-depth", "echo", "no-echo"])
    def test_run_time_exec_flags_are_reserved_on_a_registered_command(self, flag: str) -> None:
        result = build_program_command(
            _program(_param("value", TextType(), external=flag)), REGISTERED_RESERVED_FLAGS
        )

        assert isinstance(result, ReservedFlagError)
        assert result.flag == f"--{flag}"

    def test_exec_leaves_the_agent_flag_to_the_program(self) -> None:
        result = build_program_command(
            _program(_param("agent", BUILTIN_PRELUDE_TYPES["Agent"])), EXEC_RESERVED_FLAGS
        )

        assert isinstance(result, ProgramCommand)

    @pytest.mark.parametrize("reserved", [EXEC_RESERVED_FLAGS, REGISTERED_RESERVED_FLAGS])
    def test_dry_run_spelling_is_available_to_program_parameters(
        self, reserved: frozenset[str]
    ) -> None:
        result = build_program_command(_program(_param("dry-run", BoolType())), reserved)

        assert isinstance(result, ProgramCommand)

    @pytest.mark.parametrize("reserved", [EXEC_RESERVED_FLAGS, REGISTERED_RESERVED_FLAGS])
    def test_help_flags_are_reserved_on_every_surface(self, reserved: frozenset[str]) -> None:
        result = build_program_command(_program(_param("tag", TextType(), short="h")), reserved)

        assert result == ReservedFlagError(parameter="tag", flag="-h", span=_SPAN)

    def test_short_option_colliding_with_another_params_short_is_rejected(self) -> None:
        result = build_program_command(
            _program(
                _param("alpha", TextType(), short="a"),
                _param("author", TextType(), short="a"),
            ),
            EXEC_RESERVED_FLAGS,
        )

        assert result == DuplicateOptionFlagError(
            first_parameter="alpha", second_parameter="author", flag="-a", span=_SPAN
        )

    def test_distinct_shorts_are_accepted(self) -> None:
        command = _command(
            _param("alpha", TextType(), short="a"),
            _param("beta", TextType(), short="b"),
        )

        assert [p.name for p, _projected in command.options] == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# ProgramCommand.parse
# ---------------------------------------------------------------------------


class TestParseText:
    def test_named_value_flag(self) -> None:
        args = _command(_param("name", TextType())).parse(["--name", "hello"])
        assert args.arguments.positional == ()
        assert raw_values(args.arguments.named) == {"name": "hello"}

    def test_equals_form(self) -> None:
        args = _command(_param("name", TextType())).parse(["--name=hello"])
        assert raw_values(args.arguments.named) == {"name": "hello"}

    def test_equals_form_preserves_embedded_equals(self) -> None:
        args = _command(_param("expr", TextType())).parse(["--expr=a=b"])
        assert raw_values(args.arguments.named) == {"expr": "a=b"}

    def test_missing_value_raises(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("name", TextType())).parse(["--name"])

    def test_equals_form_with_empty_value_yields_empty_string(self) -> None:
        args = _command(_param("name", TextType())).parse(["--name="])
        assert raw_values(args.arguments.named) == {"name": ""}

    def test_a_flag_shaped_token_is_taken_as_the_preceding_options_value(self) -> None:
        """Click's convention: an option that requires a value consumes the
        next token whatever it looks like, so ``--msg --x`` supplies ``--x``."""
        args = _command(_param("msg", TextType())).parse(["--msg", "--x"])
        assert raw_values(args.arguments.named) == {"msg": "--x"}

    def test_a_repeated_option_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="more than once"):
            _command(_param("name", TextType())).parse(["--name", "a", "--name", "b"])

    def test_a_repeated_option_error_names_the_flag(self) -> None:
        with pytest.raises(ValueError, match=r"'--name'"):
            _command(_param("name", TextType())).parse(["--name", "a", "--name", "b"])

    @pytest.mark.parametrize(
        "param",
        [
            _param("name", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("name", TextType(), ParamZone.STANDARD, cli_positional=True),
        ],
    )
    def test_an_option_spelling_a_positional_argument_says_it_is_positional(
        self, param: ProgramParamInfo
    ) -> None:
        command = _command(param, _param("count", IntType()))
        with pytest.raises(ValueError, match="positional"):
            command.parse(["--name", "a"])
        with pytest.raises(ValueError, match="No such option") as unknown:
            command.parse(["--nam", "a"])
        assert "positional" not in str(unknown.value)


class TestParseShortOptions:
    def test_separate_value(self) -> None:
        args = _command(_param("name", TextType(), short="n")).parse(["-n", "hello"])
        assert raw_values(args.arguments.named) == {"name": "hello"}

    def test_attached_value(self) -> None:
        args = _command(_param("name", TextType(), short="n")).parse(["-nhello"])
        assert raw_values(args.arguments.named) == {"name": "hello"}

    def test_bundled_bool_flags(self) -> None:
        args = _command(
            _param("alpha", BoolType(), short="a"),
            _param("beta", BoolType(), short="b"),
        ).parse(["-ab"])
        assert raw_values(args.arguments.named) == {"alpha": True, "beta": True}

    def test_bundled_bool_flag_followed_by_a_value_option(self) -> None:
        args = _command(
            _param("alpha", BoolType(), short="a"),
            _param("name", TextType(), short="n"),
        ).parse(["-an", "hello"])
        assert raw_values(args.arguments.named) == {"alpha": True, "name": "hello"}

    def test_a_repetition_across_the_short_and_long_spellings_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="more than once"):
            _command(_param("name", TextType(), short="n")).parse(["-n", "a", "--name", "b"])

    def test_a_repeated_short_option_is_named_as_typed(self) -> None:
        with pytest.raises(ValueError, match="'-n'"):
            _command(_param("name", TextType(), short="n")).parse(["--name", "a", "-n", "b"])

    def test_short_option_for_an_externally_renamed_parameter(self) -> None:
        args = _command(_param("who", TextType(), external="addressee", short="a")).parse(
            ["-a", "agm"]
        )
        assert raw_values(args.arguments.named) == {"who": "agm"}


class TestParseBool:
    def test_positive_flag_is_true(self) -> None:
        args = _command(_param("verbose", BoolType())).parse(["--verbose"])
        assert raw_values(args.arguments.named) == {"verbose": True}

    def test_negative_flag_is_false(self) -> None:
        args = _command(_param("verbose", BoolType())).parse(["--no-verbose"])
        assert raw_values(args.arguments.named) == {"verbose": False}

    def test_value_for_a_bool_flag_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("verbose", BoolType())).parse(["--verbose=true"])

    def test_negative_flag_with_value_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("verbose", BoolType())).parse(["--no-verbose=true"])

    def test_a_repeated_positive_flag_is_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"'--verbose' specified more than once"):
            _command(_param("verbose", BoolType())).parse(["--verbose", "--verbose"])

    @pytest.mark.parametrize("tokens", permutations(["--verbose", "--no-verbose"]))
    def test_both_polarities_are_named_when_supplied_together(
        self, tokens: tuple[str, str]
    ) -> None:
        """Regression: one of the two was reported as specified more than once."""
        with pytest.raises(ValueError, match="'--verbose' and '--no-verbose'"):
            _command(_param("verbose", BoolType())).parse(tokens)

    def test_a_repeated_negative_flag_names_the_spelling_as_typed(self) -> None:
        with pytest.raises(ValueError, match=r"'--no-verbose' specified more than once"):
            _command(_param("verbose", BoolType())).parse(["--no-verbose", "--no-verbose"])

    def test_omitted_bool_supplies_nothing(self) -> None:
        args = _command(_param("verbose", BoolType())).parse([])
        assert args.arguments.named == {}


class TestParseJson:
    def test_json_form_value_stays_a_raw_string(self) -> None:
        args = _command(_param("count", IntType())).parse(["--count", "42"])
        assert raw_values(args.arguments.named) == {"count": "42"}

    def test_array_typed_value_stays_a_raw_string(self) -> None:
        args = _command(_param("tags", ArrayType(elem=TextType()))).parse(["--tags", '["a","b"]'])
        assert raw_values(args.arguments.named) == {"tags": '["a","b"]'}

    def test_equals_form_with_empty_value_yields_empty_string(self) -> None:
        args = _command(_param("count", IntType())).parse(["--count="])
        assert raw_values(args.arguments.named) == {"count": ""}

    def test_a_repeated_option_is_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"'--n' specified more than once"):
            _command(_param("n", IntType())).parse(["--n", "1", "--n", "2"])


class TestParseOption:
    def test_positive_text_option_boxes_the_value_verbatim(self) -> None:
        args = _command(_param("region", _option_type(TextType()))).parse(["--region", "eu"])
        assert raw_values(args.arguments.named) == {"region": OptionSome("eu")}

    def test_negative_option_flag_is_none(self) -> None:
        args = _command(_param("region", _option_type(TextType()))).parse(["--no-region"])
        assert raw_values(args.arguments.named) == {"region": {"$case": "None"}}

    def test_positive_int_option_boxes_the_raw_token(self) -> None:
        """A CLI token is boxed, not parsed: decoding is deferred to ``decode_param_value``."""
        args = _command(_param("count", _option_type(IntType()))).parse(["--count", "5"])
        assert raw_values(args.arguments.named) == {"count": OptionSome("5")}

    def test_positive_bool_option_boxes_the_raw_token(self) -> None:
        args = _command(_param("flag", _option_type(BoolType()))).parse(["--flag", "true"])
        assert raw_values(args.arguments.named) == {"flag": OptionSome("true")}

    @pytest.mark.parametrize(
        "token",
        [
            "claude/sonnet@custom",
            '{"$case":"AgentCommand","command":"worker --flag"}',
        ],
    )
    def test_positive_agent_option_boxes_the_raw_token(self, token: str) -> None:
        args = _command(_param("worker", _option_type(BUILTIN_PRELUDE_TYPES["Agent"]))).parse(
            ["--worker", token]
        )

        assert raw_values(args.arguments.named) == {"worker": OptionSome(token)}

    def test_positive_nested_option_boxes_the_raw_token(self) -> None:
        token = '{"$case": "Some", "value": 7}'
        args = _command(_param("nested", _option_type(_option_type(IntType())))).parse(
            ["--nested", token]
        )
        assert raw_values(args.arguments.named) == {"nested": OptionSome(token)}

    def test_malformed_option_value_is_not_rejected_at_parse_time(self) -> None:
        """Decoding (and any diagnostic) is deferred to ``decode_param_value``."""
        args = _command(_param("count", _option_type(IntType()))).parse(["--count", "not-json"])
        assert raw_values(args.arguments.named) == {"count": OptionSome("not-json")}

    def test_text_option_empty_inline_value_is_a_verbatim_empty_string(self) -> None:
        args = _command(_param("region", _option_type(TextType()))).parse(["--region="])
        assert raw_values(args.arguments.named) == {"region": OptionSome("")}

    def test_json_option_empty_inline_value_is_boxed(self) -> None:
        args = _command(_param("count", _option_type(IntType()))).parse(["--count="])
        assert raw_values(args.arguments.named) == {"count": OptionSome("")}

    def test_a_repeated_positive_flag_is_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"'--region' specified more than once"):
            _command(_param("region", _option_type(TextType()))).parse(
                ["--region", "a", "--region", "b"]
            )

    def test_a_repeated_negative_flag_is_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"'--no-region' specified more than once"):
            _command(_param("region", _option_type(TextType()))).parse(
                ["--no-region", "--no-region"]
            )

    def test_both_polarities_together_are_rejected(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("region", _option_type(TextType()))).parse(
                ["--region", "eu", "--no-region"]
            )

    def test_omitted_option_supplies_nothing(self) -> None:
        args = _command(_param("region", _option_type(TextType()))).parse([])
        assert args.arguments.named == {}


class TestParseOptional:
    def test_positive_value_boxes_some(self) -> None:
        args = _command(_param("file", _optional_type(TextType()))).parse(["--file", "result.txt"])

        assert raw_values(args.arguments.named) == {"file": OptionSome("result.txt")}

    def test_negative_flag_supplies_none(self) -> None:
        args = _command(_param("file", _optional_type(TextType()))).parse(["--no-file"])

        assert raw_values(args.arguments.named) == {"file": {"$case": "None"}}

    def test_default_token_supplies_default(self) -> None:
        args = _command(_param("file", _optional_type(TextType()))).parse(["--file", "default"])

        assert raw_values(args.arguments.named) == {"file": {"$case": "Default"}}

    def test_config_default_string_supplies_default(self) -> None:
        projected = project_option("file", _optional_type(TextType()))

        assert native_raw_value(projected, "default") == {"$case": "Default"}


class TestParsePositional:
    def test_positional_tokens_collected_in_order(self) -> None:
        args = _command(
            _param("first", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("second", TextType(), ParamZone.POSITIONAL_ONLY),
        ).parse(["a", "b"])
        assert _positional(args) == ("a", "b")
        assert args.arguments.named == {}

    def test_positional_and_options_interleave(self) -> None:
        args = _command(
            _param("first", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("name", TextType()),
        ).parse(["a", "--name", "hello"])
        assert _positional(args) == ("a",)
        assert raw_values(args.arguments.named) == {"name": "hello"}

    def test_more_positional_tokens_than_declared_are_collected_unconditionally(self) -> None:
        """No cap here: an excess positional argument is diagnosed downstream
        by the shared zone binder (``bind_positional_arguments``), which reports
        a different message depending on whether the program declares any
        named-only parameters — this parser defers to it rather than
        duplicating (and pre-empting) that diagnosis."""
        args = _command(_param("first", TextType(), ParamZone.POSITIONAL_ONLY)).parse(["a", "b"])
        assert _positional(args) == ("a", "b")

    def test_bare_token_with_no_positional_params_is_still_collected(self) -> None:
        args = _command(_param("name", TextType())).parse(["bare"])
        assert _positional(args) == ("bare",)
        assert args.arguments.named == {}

    def test_double_dash_ends_options(self) -> None:
        args = _command(_param("first", TextType(), ParamZone.POSITIONAL_ONLY)).parse(
            ["--", "--not-a-flag"]
        )
        assert _positional(args) == ("--not-a-flag",)

    def test_double_dash_with_no_positional_params_still_collects_the_rest(self) -> None:
        assert _positional(_command().parse(["--", "x"])) == ("x",)

    def test_a_bare_leading_dash_token_is_an_unknown_option(self) -> None:
        """``@opt-short`` makes single-dash spellings real options, so a bare
        ``-5`` is an unknown option rather than a positional token; a
        leading-dash value is spelled after ``--``, or attached to its own
        option (see the two tests below)."""
        with pytest.raises(ValueError):
            _command(_param("first", IntType(), ParamZone.POSITIONAL_ONLY)).parse(["-5"])

    def test_a_letter_shaped_single_dash_token_is_an_unknown_option(self) -> None:
        """The letter shape of the same rule: ``-x`` is a short option Click
        knows nothing about, not a positional token."""
        with pytest.raises(ValueError, match="-x"):
            _command(_param("first", TextType(), ParamZone.POSITIONAL_ONLY)).parse(["-x"])

    def test_a_leading_dash_positional_is_spelled_after_the_end_of_options_marker(self) -> None:
        args = _command(_param("first", IntType(), ParamZone.POSITIONAL_ONLY)).parse(["--", "-5"])
        assert _positional(args) == ("-5",)

    def test_a_token_skips_a_standard_slot_filled_by_name_to_reach_a_cli_positional_slot(
        self,
    ) -> None:
        command = _command(
            _param("n", IntType(), ParamZone.STANDARD, has_default=True),
            _param("name", TextType(), cli_positional=True),
        )
        args = command.parse(["--n", "2", "Bob"])
        assert args.arguments.positional == ()
        assert raw_values(args.arguments.named) == {"n": "2", "name": "Bob"}

    def test_tokens_fill_every_slot_in_order_when_none_is_filled_by_name(self) -> None:
        command = _command(
            _param("n", IntType(), ParamZone.STANDARD, has_default=True),
            _param("name", TextType(), cli_positional=True),
        )
        args = command.parse(["3", "Bob"])
        assert _positional(args) == ("3",)
        assert raw_values(args.arguments.named) == {"name": "Bob"}

    def test_a_standard_slot_after_a_skipped_one_is_still_filled_by_the_next_token(self) -> None:
        command = _command(
            _param("a", TextType(), ParamZone.STANDARD, has_default=True),
            _param("b", TextType(), ParamZone.STANDARD, has_default=True),
            _param("name", TextType(), cli_positional=True),
        )
        args = command.parse(["--a", "1", "x", "Bob"])
        assert args.arguments.positional == ()
        assert raw_values(args.arguments.named) == {"a": "1", "b": "x", "name": "Bob"}

    def test_a_standard_slot_filled_by_name_is_not_skipped_without_a_cli_positional_slot(
        self,
    ) -> None:
        """The skip exists only so a slot reachable by position alone is
        reachable; otherwise a positional token for a named slot stays a
        duplicate for the binder to reject."""
        command = _command(
            _param("first", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("tag", TextType(), ParamZone.STANDARD, has_default=True),
        )
        args = command.parse(["a", "x", "--tag", "y"])
        assert _positional(args) == ("a", "x")
        assert raw_values(args.arguments.named) == {"tag": "y"}

    def test_an_environment_value_does_not_make_a_slot_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("P_N", "5")
        command = _command(
            _param("n", IntType(), ParamZone.STANDARD, has_default=True, env="P_N"),
            _param("name", TextType(), cli_positional=True),
        )
        args = command.parse(["7", "Bob"])
        assert _positional(args) == ("7",)
        assert raw_values(args.arguments.named) == {"name": "Bob"}

    def test_a_surplus_token_after_a_slot_filled_by_name_is_a_usage_error(self) -> None:
        """The binder pairs a leftover positional token with the first
        positional-capable parameter, misreporting it as a duplicate."""
        command = _command(
            _param("a", TextType(), ParamZone.STANDARD),
            _param("b", TextType(), cli_positional=True),
        )
        with pytest.raises(ValueError):
            command.parse(["--a", "1", "x", "y"])

    def test_a_surplus_token_after_a_cli_positional_slot_is_a_usage_error(self) -> None:
        command = _command(
            _param("a", TextType(), ParamZone.STANDARD),
            _param("b", TextType(), cli_positional=True),
        )
        with pytest.raises(ValueError, match="'y'"):
            command.parse(["1", "x", "y"])

    @pytest.mark.parametrize("zone", [ParamZone.POSITIONAL_ONLY, ParamZone.STANDARD])
    def test_a_positional_option_token_is_boxed_like_a_flag_value(self, zone: ParamZone) -> None:
        args = _command(_param("region", _option_type(TextType()), zone)).parse(["eu"])
        assert _positional(args) == (OptionSome("eu"),)

    def test_a_positional_optional_token_reads_the_default_shortcut(self) -> None:
        command = _command(_param("file", _optional_type(TextType()), ParamZone.POSITIONAL_ONLY))
        assert _positional(command.parse(["default"])) == ({"$case": "Default"},)
        assert _positional(command.parse(["out.txt"])) == (OptionSome("out.txt"),)

    def test_a_positional_option_token_routed_by_name_is_boxed(self) -> None:
        command = _command(
            _param("a", TextType(), ParamZone.STANDARD, has_default=True),
            _param("region", _option_type(TextType()), ParamZone.STANDARD),
            _param("name", TextType(), cli_positional=True),
        )
        args = command.parse(["--a", "1", "eu", "Bob"])
        assert args.arguments.positional == ()
        assert raw_values(args.arguments.named) == {
            "a": "1",
            "region": OptionSome("eu"),
            "name": "Bob",
        }

    def test_a_token_past_the_last_slot_stays_verbatim(self) -> None:
        command = _command(_param("region", _option_type(TextType()), ParamZone.POSITIONAL_ONLY))
        assert _positional(command.parse(["eu", "extra"])) == (OptionSome("eu"), "extra")

    def test_a_leading_dash_option_value_is_spelled_inline_or_as_the_next_token(self) -> None:
        param = _param("n", IntType())
        assert raw_values(_command(param).parse(["--n=-5"]).arguments.named) == {"n": "-5"}
        assert raw_values(_command(param).parse(["--n", "-5"]).arguments.named) == {"n": "-5"}


class TestParseErrors:
    def test_unknown_flag_raises(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("name", TextType())).parse(["--unknown"])

    def test_unknown_flag_in_equals_form_raises(self) -> None:
        with pytest.raises(ValueError):
            _command(_param("name", TextType())).parse(["--unknown=value"])

    def test_unknown_flag_error_names_the_flag(self) -> None:
        with pytest.raises(ValueError, match="--unknown"):
            _command(_param("name", TextType())).parse(["--unknown"])

    def test_empty_tokens_returns_empty_arguments(self) -> None:
        args = _command(_param("name", TextType())).parse([])
        assert args.arguments.positional == ()
        assert args.arguments.named == {}

    def test_no_params_empty_tokens(self) -> None:
        args = _command().parse([])
        assert args.arguments.positional == ()
        assert args.arguments.named == {}


class TestParseEnvironment:
    def test_env_supplies_an_omitted_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GREET_WHO", "world")
        args = _command(_param("who", TextType(), env="GREET_WHO")).parse([])
        assert raw_values(args.arguments.named) == {"who": "world"}

    def test_a_cli_token_overrides_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GREET_WHO", "world")
        args = _command(_param("who", TextType(), env="GREET_WHO")).parse(["--who", "agm"])
        assert raw_values(args.arguments.named) == {"who": "agm"}

    def test_a_positional_standard_argument_overrides_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GREET_WHO", "world")
        args = _command(_param("who", TextType(), ParamZone.STANDARD, env="GREET_WHO")).parse(
            ["agm"]
        )
        assert _positional(args) == ("agm",)
        assert args.arguments.named == {}

    def test_env_supplies_a_bool_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VERBOSE", "true")
        args = _command(_param("verbose", BoolType(), env="VERBOSE")).parse([])
        assert raw_values(args.arguments.named) == {"verbose": True}

    def test_env_supplies_an_option_value_wrapped_some(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("REGION", "eu")
        args = _command(_param("region", _option_type(TextType()), env="REGION")).parse([])
        assert raw_values(args.arguments.named) == {"region": OptionSome("eu")}

    def test_an_unset_variable_supplies_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GREET_WHO", raising=False)
        args = _command(_param("who", TextType(), env="GREET_WHO")).parse([])
        assert args.arguments.named == {}

    def test_an_environment_value_is_taken_verbatim_as_one_occurrence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A path-separator-bearing value is one value, not several: an
        environment fallback can never look like a repeated flag."""
        monkeypatch.setenv("GREET_WHO", "a:b")
        args = _command(_param("who", TextType(), env="GREET_WHO")).parse([])
        assert raw_values(args.arguments.named) == {"who": "a:b"}

    def test_the_negative_flag_beats_an_environment_supplied_option_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A CLI token outranks an environment value, so ``--no-x`` against an
        ``@opt-env``-supplied positive binds ``None`` rather than colliding."""
        monkeypatch.setenv("REGION", "eu")
        args = _command(_param("region", _option_type(TextType()), env="REGION")).parse(
            ["--no-region"]
        )
        assert raw_values(args.arguments.named) == {"region": {"$case": "None"}}


# ---------------------------------------------------------------------------
# The decode seam: every raw value ``parse`` emits must decode through
# ``runtime.arguments.decode_param_value`` (regression protection for the
# module's most important contract — the seam itself is already correct).
# ---------------------------------------------------------------------------


def _decode(typ: Type, raw: object) -> Value:
    decoder = build_param_decoder(typ, ShapeBuilder(_TABLE))
    return decode_param_value(decoder, raw)


_DECODE_SEAM_CASES: tuple[tuple[str, Type, tuple[str, ...], Value], ...] = (
    ("name", TextType(), ("--name", "hello"), TextValue("hello")),
    ("count", IntType(), ("--count", "42"), IntValue(42)),
    (
        "tags",
        ArrayType(elem=TextType()),
        ("--tags", '["a","b"]'),
        ArrayValue([TextValue("a"), TextValue("b")]),
    ),
    ("verbose", BoolType(), ("--verbose",), BoolValue(True)),
    ("verbose", BoolType(), ("--no-verbose",), BoolValue(False)),
    (
        "region",
        _option_type(TextType()),
        ("--region", "eu"),
        some_value(TextValue("eu"), nominals=NO_BUILTIN_DECLARATIONS),
    ),
    (
        "count",
        _option_type(IntType()),
        ("--count", "5"),
        some_value(IntValue(5), nominals=NO_BUILTIN_DECLARATIONS),
    ),
    (
        "flag",
        _option_type(BoolType()),
        ("--flag", "true"),
        some_value(BoolValue(True), nominals=NO_BUILTIN_DECLARATIONS),
    ),
    (
        "nested",
        _option_type(_option_type(IntType())),
        ("--nested", '{"$case": "None"}'),
        some_value(none_value(nominals=NO_BUILTIN_DECLARATIONS), nominals=NO_BUILTIN_DECLARATIONS),
    ),
    (
        "region",
        _option_type(TextType()),
        ("--no-region",),
        none_value(nominals=NO_BUILTIN_DECLARATIONS),
    ),
)


class TestNativeRawValue:
    def test_config_agent_option_boxes_a_host_syntax_string(self) -> None:
        """A native string value is boxed, not resolved: decoding is deferred."""
        projected = project_option("worker", _option_type(BUILTIN_PRELUDE_TYPES["Agent"]))

        assert native_raw_value(projected, "codex/o3@high") == OptionSome("codex/o3@high")

    def test_config_agent_option_keeps_a_native_tagged_object(self) -> None:
        projected = project_option("worker", _option_type(BUILTIN_PRELUDE_TYPES["Agent"]))
        tagged = {"$case": "AgentCommand", "command": "worker"}

        assert native_raw_value(projected, tagged) == OptionSome(tagged)

    def test_config_json_typed_option_marks_a_native_string_as_json_data(self) -> None:
        """A native string for a ``json``-typed ``Option[T]`` slot stays JSON data."""
        projected = project_option("payload", _option_type(JsonType()))

        assert native_raw_value(projected, "hello") == OptionSome(NativeText("hello"))

    def test_config_json_typed_value_marks_a_native_string_as_json_data(self) -> None:
        """A native string for a top-level ``json``-typed slot stays JSON data."""
        projected = project_option("payload", JsonType())

        assert native_raw_value(projected, "hello") == NativeText("hello")

    def test_config_non_json_typed_value_is_host_text(self) -> None:
        """A native string for any other slot is host text, decoded like a CLI token."""
        projected = project_option("count", IntType())

        assert native_raw_value(projected, "Point(x = 1)") == "Point(x = 1)"


class TestDecodeSeam:
    @pytest.mark.parametrize(("name", "typ", "tokens", "expected"), _DECODE_SEAM_CASES)
    def test_raw_value_decodes_to_the_expected_value(
        self, name: str, typ: Type, tokens: tuple[str, ...], expected: Value
    ) -> None:
        args = _command(_param(name, typ)).parse(list(tokens))
        assert _decode(typ, args.arguments.named[name].value) == expected


# ---------------------------------------------------------------------------
# help rendering, help recognition, and completion spellings
# ---------------------------------------------------------------------------


class TestRenderHelp:
    def test_usage_line_names_the_invocation_and_its_positional_slots(self) -> None:
        command = _command(
            _param("file", TextType(), ParamZone.POSITIONAL_ONLY),
            _param("tag", TextType(), ParamZone.STANDARD, has_default=True),
        )

        usage = command.render_help("agm exec prog.agl").splitlines()[0]

        assert usage.startswith("Usage: agm exec prog.agl")
        assert "<file>" in usage
        assert "[tag]" in usage
        assert "_positional" not in usage.lower()

    def test_a_renamed_standard_parameter_shows_its_external_name(self) -> None:
        command = _command(_param("who", TextType(), ParamZone.STANDARD, external="addressee"))

        usage = command.render_help("main").splitlines()[0]

        assert "<addressee>" in usage
        assert "who" not in usage

    def test_a_hidden_standard_parameter_keeps_its_positional_slot(self) -> None:
        """Hiding is about the ``--name`` entry only: the parameter still takes a
        positional token, so the usage line must keep showing its slot."""
        command = _command(
            _param("secret", TextType(), ParamZone.STANDARD, hidden=True),
            _param("name", TextType(), ParamZone.STANDARD),
        )

        text = command.render_help("main")
        usage = text.splitlines()[0]

        assert "<secret>" in usage
        assert "<name>" in usage
        assert "--secret" not in text

    def test_a_declared_metavar_names_the_positional_slot(self) -> None:
        command = _command(
            _param("file", TextType(), ParamZone.POSITIONAL_ONLY, metavar="PATH"),
            _param("tag", TextType(), ParamZone.STANDARD, has_default=True, metavar="LABEL"),
        )

        usage = command.render_help("main").splitlines()[0]

        assert "<PATH>" in usage
        assert "[LABEL]" in usage
        assert "file" not in usage
        assert "tag" not in usage

    def test_the_program_doc_is_the_description(self) -> None:
        command = _command(_param("tag", TextType()), doc="Tags one artifact.")

        assert "Tags one artifact." in command.render_help("main")

    def test_an_indented_example_block_in_the_program_doc_keeps_its_lines(self) -> None:
        doc = "Runs a workflow.\n\nExamples:\n  agm exec main\n  agm exec tip\n"

        text = _command(doc=doc).render_help("main")

        assert "  Examples:\n    agm exec main\n    agm exec tip\n" in text
        assert "\x08" not in text

    def test_prose_in_the_program_doc_still_rewraps(self) -> None:
        text = _command(doc="Refines\na subject.").render_help("main")

        assert "Refines a subject." in text

    @pytest.mark.parametrize("zone", [ParamZone.NAMED_ONLY, ParamZone.POSITIONAL_ONLY])
    def test_an_indented_example_block_in_a_parameter_doc_keeps_its_lines(
        self, zone: ParamZone
    ) -> None:
        command = _command(_param("aspects", TextType(), zone, doc=_LISTING_DOC))

        assert _keeps_listing_lines(command.render_help("main"))

    def test_a_supplied_description_overrides_the_program_doc(self) -> None:
        command = _command(_param("tag", TextType()), doc="Tags one artifact.")

        text = command.render_help("main", description="Publish a subject")

        assert "Publish a subject" in text
        assert "Tags one artifact." not in text

    def test_each_parameter_doc_is_rendered_beside_its_flag(self) -> None:
        command = _command(_param("tag", TextType(), doc="The tag to apply."))

        text = command.render_help("main")

        assert "--tag" in text
        assert "The tag to apply." in text

    def test_a_declared_metavar_stands_for_the_value(self) -> None:
        command = _command(_param("tag", TextType(), metavar="LABEL"))

        assert "LABEL" in command.render_help("main")

    @pytest.mark.parametrize(("metavar", "shown"), [("LABEL", "LABEL"), (None, "tag")])
    def test_a_positional_parameters_doc_stands_beside_its_name(
        self, metavar: str | None, shown: str
    ) -> None:
        tag = _param("tag", TextType(), ParamZone.POSITIONAL_ONLY, metavar=metavar, doc="A tag.")

        [line] = [
            line for line in _command(tag).render_help("main").splitlines() if "A tag." in line
        ]

        assert line.split()[0] == shown

    def test_a_hidden_parameter_is_absent_from_help(self) -> None:
        command = _command(
            _param("tag", TextType()), _param("secret", TextType(), hidden=True, doc="Internal.")
        )

        text = command.render_help("main")

        assert "--tag" in text
        assert "--secret" not in text
        assert "Internal." not in text

    def test_a_short_spelling_is_listed_with_its_long_flag(self) -> None:
        text = _command(_param("tag", TextType(), short="t")).render_help("main")

        assert "-t" in text
        assert "--tag" in text

    def test_both_polarities_of_a_bool_parameter_are_listed(self) -> None:
        text = _command(_param("verbose", BoolType())).render_help("main")

        assert "--verbose" in text
        assert "--no-verbose" in text

    def test_the_variable_of_a_positional_parameter_adds_no_option(self) -> None:
        command = _command(_param("who", TextType(), env="GREET_WHO", cli_positional=True))

        assert "--_" not in command.render_help("main")

    def test_the_help_flags_themselves_are_listed(self) -> None:
        text = _command(_param("tag", TextType())).render_help("main")

        assert "--help" in text
        assert "-h" in text

    def test_extra_options_are_listed_beside_the_program_flags(self) -> None:
        text = _command(_param("tag", TextType())).render_help(
            "main", extra_options=(click.Option(["--dry-run"], is_flag=True, help="Check only."),)
        )

        assert "--tag" in text
        assert "--dry-run" in text
        assert "Check only." in text

    def test_exec_runtime_options_render_in_a_shared_section_at_the_end(self) -> None:
        from typer.main import get_command

        from agnette.agm.cli import app
        from agnette.agm.cli_dispatch import registered_run_options

        run_options = registered_run_options(click.Context(get_command(app)))
        text = _command(_param("tag", TextType())).render_help(
            "agm publish", extra_options=run_options
        )
        assert_lists_execution_options(text)
        assert execution_options_is_last(text)
        assert text.index("Execution options:") > text.index("--tag")
        assert "--help" in text.partition("Execution options:")[0]

    def test_a_parameterless_program_renders_usage_and_options_only(self) -> None:
        text = _command().render_help("main")

        assert text.splitlines()[0].startswith("Usage: main")
        assert "--help" in text


class TestRenderProgramHelp:
    def test_a_built_command_renders_its_own_help(self) -> None:
        from agnette.agm.cli_support.program_options import render_program_help

        text = render_program_help(_command(_param("tag", TextType())), program_name="main")

        assert "--tag" in text

    def test_without_a_command_the_surface_is_still_rendered(self) -> None:
        from agnette.agm.cli_support.program_options import render_program_help

        text = render_program_help(
            None,
            program_name="agm tools lint",
            description="Lint package inputs",
            extra_options=(click.Option(["--dry-run"], is_flag=True),),
        )

        assert text.splitlines()[0].startswith("Usage: agm tools lint")
        assert "Lint package inputs" in text
        assert "--dry-run" in text


class TestProgramHelpRequested:
    """Click owns ``-h``/``--help``, including where a token is a value."""

    def _command_with_shorts(self) -> ProgramCommand:
        return _command(
            _param("verbose", BoolType(), short="v"),
            _param("addressee", TextType(), short="a"),
        )

    def test_a_bare_short_flag_asks_for_help(self) -> None:
        assert program_help_requested(["-h"], self._command_with_shorts()) is True

    def test_a_long_flag_asks_for_help(self) -> None:
        assert program_help_requested(["--help"], self._command_with_shorts()) is True

    def test_a_short_flag_bundled_with_a_bool_short_asks_for_help(self) -> None:
        assert program_help_requested(["-vh"], self._command_with_shorts()) is True

    def test_a_value_taking_bundle_consumes_the_following_short_flag(self) -> None:
        """``-va -h`` binds ``-h`` as ``-a``'s value, exactly as Click parses it."""
        assert program_help_requested(["-va", "-h"], self._command_with_shorts()) is False

    def test_a_value_taking_flags_own_value_is_not_a_help_request(self) -> None:
        assert program_help_requested(["--addressee", "-h"], self._command_with_shorts()) is False

    def test_a_token_past_the_end_of_options_marker_is_positional(self) -> None:
        assert program_help_requested(["--", "-h"], self._command_with_shorts()) is False

    def test_a_usage_error_before_the_flag_is_not_a_help_request(self) -> None:
        assert program_help_requested(["--nope", "-h"], self._command_with_shorts()) is False

    def test_without_a_command_a_bare_flag_still_asks_for_help(self) -> None:
        assert program_help_requested(["-h"], None) is True

    def test_without_a_command_an_unknown_option_is_still_tolerated(self) -> None:
        assert program_help_requested(["--tag", "x", "--help"], None) is True

    def test_without_a_command_the_end_of_options_marker_still_applies(self) -> None:
        assert program_help_requested(["--", "-h"], None) is False


class TestParseHelpRequest:
    def test_parsing_a_help_token_raises_the_help_request(self) -> None:
        command = _command(_param("tag", TextType()))

        with pytest.raises(ProgramHelpRequested) as exc_info:
            command.parse(["-h"])

        assert exc_info.value.command is command


class TestDefaultMetavar:
    """A value-taking option's placeholder names how its token is read."""

    def test_a_text_parameter_reads_its_token_verbatim(self) -> None:
        help_text = _command(_param("tag", TextType())).render_help("prog")

        assert "--tag TEXT" in help_text

    def test_a_value_form_parameter_announces_its_token_as_value(self) -> None:
        help_text = _command(_param("count", IntType())).render_help("prog")

        assert "--count VALUE" in help_text

    def test_a_json_typed_parameter_announces_its_token_as_json(self) -> None:
        help_text = _command(_param("payload", JsonType())).render_help("prog")

        assert "--payload JSON" in help_text

    def test_an_option_parameter_follows_its_inner_type(self) -> None:
        help_text = _command(
            _param("tag", _option_type(TextType())), _param("count", _option_type(IntType()))
        ).render_help("prog")

        assert "--tag TEXT" in help_text
        assert "--count VALUE" in help_text

    def test_an_option_of_json_follows_its_inner_json_type(self) -> None:
        help_text = _command(_param("payload", _option_type(JsonType()))).render_help("prog")

        assert "--payload JSON" in help_text

    def test_an_explicit_metavar_replaces_the_default(self) -> None:
        help_text = _command(_param("count", IntType(), metavar="N")).render_help("prog")

        assert "--count N" in help_text

    def test_a_path_parameter_announces_a_path(self) -> None:
        help_text = _command(
            _param("out", _PATH),
            _param("journal", _option_type(_PATH)),
            _param("file", _optional_type(_PATH)),
            _param("dest", _PATH, metavar="DIR"),
        ).render_help("prog")

        assert "--out PATH" in help_text
        assert "--journal PATH" in help_text
        assert "--file PATH" in help_text
        assert "--dest DIR" in help_text

    def test_an_alias_typed_parameter_announces_its_alias_name(self) -> None:
        (program,) = discover_program_declarations_from_source(
            "import std/git\n"
            "type out-dir = path\n"
            "type maybe-dir = Option[path]\n"
            "\n"
            "scope files\n  type spot = path\nend files\n"
            "\n"
            "type label = text\n"
            "type labels = array[label]\n"
            "\n"
            "program def main(\n"
            "  @arg-named plain: path,\n"
            "  @arg-named optional: Option[path],\n"
            "  @arg-named defaultable: Optional[path],\n"
            "  @arg-named aliased: out-dir,\n"
            "  @arg-named optional-alias: Option[out-dir],\n"
            "  @arg-named defaultable-alias: Optional[out-dir],\n"
            "  @arg-named wrapped: maybe-dir,\n"
            "  @arg-named scoped: files::spot,\n"
            "  @arg-named revision: git::ref,\n"
            "  @arg-named optional-revision: Option[git::ref],\n"
            "  @arg-named defaultable-revision: Optional[git::ref],\n"
            "  @arg-named words: text,\n"
            "  @arg-named named: label,\n"
            "  @arg-named listed: labels,\n"
            "  @arg-named many: array[path],\n"
            '  @arg-named @opt-metavar("TARGET") overridden: out-dir,\n'
            ") -> unit = ()\n"
        )
        command = build_program_command(program, EXEC_RESERVED_FLAGS)
        assert isinstance(command, ProgramCommand)
        help_text = command.render_help("prog")

        for flag, metavar in {
            "plain": "PATH",
            "optional": "PATH",
            "defaultable": "PATH",
            "aliased": "OUT-DIR",
            "optional-alias": "OUT-DIR",
            "defaultable-alias": "OUT-DIR",
            "wrapped": "MAYBE-DIR",
            "scoped": "SPOT",
            "revision": "REF",
            "optional-revision": "REF",
            "defaultable-revision": "REF",
            "words": "TEXT",
            "named": "LABEL",
            "listed": "LABELS",
            "many": "VALUE",
            "overridden": "TARGET",
        }.items():
            assert re.search(rf"--{flag} {metavar}(?![\w-])", help_text), flag


class TestCompletionQueries:
    """What a completer needs to know about a partially typed program invocation."""

    def test_aliases_are_completed_and_recognized_as_value_options(self) -> None:
        param = _param("output", TextType(), short="o")
        param = replace(
            param,
            cli=replace(param.cli, name_aliases=("out",), short_aliases=("O",)),
        )
        command = _command(param)
        assert {"--output", "--out", "-o", "-O"} <= set(command.option_spellings())
        assert command.option_arity()["--out"]
        assert command.option_arity()["-O"]
        assert command.value_options()[0][1] == ("--output", "--out", "-o", "-O")

    def _command(self) -> ProgramCommand:
        return _command(
            _param("source", _PATH, ParamZone.POSITIONAL_ONLY),
            _param("count", IntType(), ParamZone.STANDARD, has_default=True),
            _param("out", _PATH, short="o", has_default=True),
            _param("tag", _option_type(TextType()), has_default=True),
            _param("verbose", BoolType(), short="v", has_default=True),
        )

    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [
            ([], "source"),
            (["a.txt"], "count"),
            (["--out", "x", "a.txt"], "count"),
            (["-o", "x"], "source"),
            (["-vo", "x"], "source"),
            (["-ox", "a.txt"], "count"),
            (["--out=x", "--verbose", "a.txt"], "count"),
            (["--no-tag", "a.txt"], "count"),
            (["--", "--out"], "count"),
            (["a.txt", "3"], None),
            (["--out"], None),
            (["-vo"], None),
        ],
    )
    def test_the_next_positional_slot_skips_option_values(
        self, tokens: list[str], expected: str | None
    ) -> None:
        slot = self._command().next_positional(tokens, "b.txt")

        assert (None if slot is None else slot.name) == expected

    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [
            ([], "std"),
            (["--std", "x"], "mode"),
            (["--std=x"], "mode"),
            (["-s", "x"], "mode"),
            (["-sx"], "mode"),
            (["--std", "x", "m"], None),
            (["m"], "mode"),
        ],
    )
    def test_the_next_positional_slot_skips_slots_supplied_by_name(
        self, tokens: list[str], expected: str | None
    ) -> None:
        command = _command(
            _param("std", TextType(), ParamZone.STANDARD, short="s"),
            _param("mode", TextType(), cli_positional=True),
        )

        slot = command.next_positional(tokens, "m")

        assert (None if slot is None else slot.name) == expected

    def test_a_positional_token_supplies_the_slot_it_fills_not_the_first_slot(self) -> None:
        command = _command(
            _param("std", TextType(), ParamZone.STANDARD),
            _param("mode", TextType(), cli_positional=True),
        )

        parsed = command.parse(["--std", "x", "m"])

        assert parsed.positionally_filled == frozenset({"mode"})

    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [(["--trace-file", "trace.jsonl", "--no-stdlib"], "source"), (["--trace-file"], None)],
    )
    def test_host_options_and_their_values_fill_no_slot(
        self, tokens: list[str], expected: str | None
    ) -> None:
        slot = self._command().next_positional(
            tokens, "b.txt", host_options={"--trace-file": True, "--no-stdlib": False}
        )

        assert (None if slot is None else slot.name) == expected

    def test_value_options_list_every_spelling_that_takes_a_value(self) -> None:
        options = self._command().value_options()

        assert [(param.name, spellings) for param, spellings in options] == [
            ("count", ("--count",)),
            ("out", ("--out", "-o")),
            ("tag", ("--tag",)),
        ]

    def test_value_options_omit_implicitly_positional_parameters(self) -> None:
        command = _command(
            _param("name", TextType(), cli_positional=True), _param("count", IntType())
        )

        assert [param.name for param, _ in command.value_options()] == ["count"]


class TestOptionSpellings:
    def test_both_polarities_of_a_bool_parameter_are_completable(self) -> None:
        spellings = _command(_param("verbose", BoolType())).option_spellings()

        assert "--verbose" in spellings
        assert "--no-verbose" in spellings

    def test_a_short_spelling_is_completable(self) -> None:
        assert "-t" in _command(_param("tag", TextType(), short="t")).option_spellings()

    def test_a_hidden_parameter_contributes_no_spelling(self) -> None:
        spellings = _command(
            _param("secret", TextType(), hidden=True), _param("tag", TextType())
        ).option_spellings()

        assert "--tag" in spellings
        assert "--secret" not in spellings

    def test_a_positional_only_parameter_contributes_no_spelling(self) -> None:
        command = _command(_param("file", TextType(), ParamZone.POSITIONAL_ONLY))
        spellings = command.option_spellings()

        assert not any(spelling.startswith("--file") for spelling in spellings)
        assert "_positionals" not in spellings

    def test_a_renamed_parameter_is_completed_by_its_external_flag(self) -> None:
        spellings = _command(_param("who", TextType(), external="addressee")).option_spellings()

        assert "--addressee" in spellings
        assert "--who" not in spellings

    def test_the_help_flags_are_completable(self) -> None:
        spellings = _command(_param("tag", TextType())).option_spellings()

        assert "--help" in spellings
        assert "-h" in spellings


class TestModuleParameterOptions:
    def _program(self) -> ProgramDeclInfo:
        module = ModuleId(("tool",))
        return ProgramDeclInfo(
            module=module,
            scope_path=(),
            name="main",
            node_id=1,
            span=_SPAN,
            parameters=(),
            is_entry=True,
            doc=None,
            reachable=EMPTY_REACHABLE,
            closure=(module, ModuleId(("A", "logging"))),
        )

    def test_module_params_accept_resolving_forms_and_return_static_keys(self) -> None:
        program = self._program()
        own = _module_param(program.module, "verbose", BoolType(), short="v")
        logging = _module_param(
            ModuleId(("A", "logging")), "level", BoolType(), scope_path=("debug",)
        )
        command = _command_with_module_params(program, own, logging)

        for tokens, expected in (
            (["--verbose"], {own.key: True}),
            (["--no-verbose"], {own.key: False}),
            (["--tool.verbose"], {own.key: True}),
            (["--no-tool.verbose"], {own.key: False}),
            (["--logging.debug.level"], {logging.key: True}),
            (["--no-A.logging.debug.level"], {logging.key: False}),
            (["-v"], {own.key: True}),
        ):
            parsed = command.parse(tokens)
            assert isinstance(parsed, ParsedTail)
            assert parsed.arguments.named == {}
            assert raw_values(parsed.params) == expected

    def test_module_param_value_equals_form_and_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        program = self._program()
        count = _module_param(
            program.module, "count", IntType(), env="TOOL_COUNT", doc="How many to make."
        )
        command = _command_with_module_params(program, count)

        assert command.parse([]).params == {}
        assert raw_values(command.parse(["--count=3"]).params) == {count.key: "3"}
        monkeypatch.setenv("TOOL_COUNT", "4")
        assert raw_values(command.parse([]).params) == {count.key: "4"}
        help_text = command.render_help("agm exec tool.agl")
        assert "TOOL_COUNT" in help_text
        assert "How many to make." in help_text

    def test_module_option_param_supports_present_and_absent_forms(self) -> None:
        program = self._program()
        region = _module_param(program.module, "region", _option_type(TextType()))
        command = _command_with_module_params(program, region)

        assert raw_values(command.parse(["--region", "eu"]).params) == {
            region.key: OptionSome("eu")
        }
        assert raw_values(command.parse(["--no-region"]).params) == {region.key: {"$case": "None"}}
        assert command.parse([]).params == {}
        with pytest.raises(ValueError):
            command.parse(["--region", "eu", "--no-region"])

    def test_module_path_parameter_uses_the_path_metavar_by_default(self) -> None:
        program = self._program()
        output = _module_param(program.module, "out", _PATH)
        command = _command_with_module_params(program, output)

        assert "--out PATH" in command.render_help("agm exec tool.agl")

    def test_ambiguous_module_spelling_is_a_usage_error(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType())
        right = _module_param(ModuleId(("B", "two")), "level", BoolType())
        command = _command_with_module_params(program, left, right)

        with pytest.raises(ValueError) as exc_info:
            command.parse(["--level"])

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)
        assert "--A.one.level" in str(exc_info.value)
        assert "--B.two.level" in str(exc_info.value)
        assert command.parse([]).params == {}

    def test_ambiguous_short_module_spelling_is_a_usage_error(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType(), short="t")
        right = _module_param(ModuleId(("B", "two")), "level", BoolType(), short="t")
        command = _command_with_module_params(program, left, right)

        with pytest.raises(ValueError) as exc_info:
            command.parse(["-t"])

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)

    @pytest.mark.parametrize("tokens", (["-t=ok"], ["-tok"]))
    def test_ambiguous_short_spelling_with_a_suffix_reports_candidates(
        self, tokens: list[str]
    ) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType(), short="t")
        right = _module_param(ModuleId(("B", "two")), "level", BoolType(), short="t")
        command = _command_with_module_params(program, left, right)

        with pytest.raises(ValueError) as parse_error:
            command.parse(tokens)
        with pytest.raises(click.UsageError) as click_error:
            command.command.main(args=tokens, standalone_mode=False)

        for error in (parse_error.value, click_error.value):
            assert left.declaration_path in str(error)
            assert right.declaration_path in str(error)

    def test_a_separated_argument_is_no_ambiguous_short_spelling(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType(), short="t")
        right = _module_param(ModuleId(("B", "two")), "level", BoolType(), short="t")
        command = _command_with_module_params(program, left, right)

        assert _positional(command.parse(["--", "-tok"])) == ("-tok",)

    def test_attached_value_for_a_preceding_short_option_owns_an_ambiguous_letter(self) -> None:
        program = self._program()
        tag = _module_param(program.module, "tag", TextType(), short="x")
        left = _module_param(ModuleId(("A", "one")), "level", BoolType(), short="t")
        right = _module_param(ModuleId(("B", "two")), "level", BoolType(), short="t")
        command = _command_with_module_params(program, tag, left, right)

        assert raw_values(command.parse(["-xt"]).params) == {tag.key: "t"}

    @pytest.mark.parametrize(
        ("tokens", "named"),
        [
            (["--tag", "x", "-tok"], "'-t'"),
            (["--tag=x", "-tok"], "'-t'"),
            (["-x", "v", "-tok"], "'-t'"),
            (["-xv", "-tok"], "'-t'"),
            (["-vtok"], "'-t'"),
            (["-v", "-tok"], "'-t'"),
            (["-v", "-xv", "-t"], "'-t'"),
            # Click reaches the unknown letter first.
            (["-zt"], "'-z'"),
        ],
    )
    def test_the_first_short_letter_that_cannot_be_read_is_reported(
        self, tokens: list[str], named: str
    ) -> None:
        program = self._program()
        command = _command_with_module_params(
            program,
            _module_param(program.module, "tag", TextType(), short="x"),
            _module_param(program.module, "verbose", BoolType(), short="v"),
            _module_param(ModuleId(("A", "one")), "level", BoolType(), short="t"),
            _module_param(ModuleId(("B", "two")), "level", BoolType(), short="t"),
        )

        with pytest.raises(ValueError) as exc_info:
            command.parse(tokens)

        assert named in str(exc_info.value)

    def test_click_command_rejects_ambiguous_options_when_used_directly(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType())
        right = _module_param(ModuleId(("B", "two")), "level", BoolType())
        command = _command_with_module_params(program, left, right)

        with pytest.raises(click.UsageError) as exc_info:
            command.command.main(args=["--level"], standalone_mode=False)

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)

    def test_ambiguous_value_spelling_reports_candidates_before_click_rejects_it(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", TextType())
        right = _module_param(ModuleId(("B", "two")), "level", TextType())
        command = _command_with_module_params(program, left, right)

        with pytest.raises(ValueError) as exc_info:
            command.parse(["--level=hello"])

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)
        with pytest.raises(ValueError) as exc_info:
            command.parse(["--level", "hello"])

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)

    def test_ambiguous_spelling_is_not_taken_from_a_valid_option_value(self) -> None:
        program = self._program()
        tag = _module_param(program.module, "tag", TextType(), short="t")
        left = _module_param(ModuleId(("A", "one")), "level", TextType())
        right = _module_param(ModuleId(("B", "two")), "level", TextType())
        command = _command_with_module_params(program, tag, left, right)

        assert raw_values(command.parse(["--tag", "--level"]).params) == {tag.key: "--level"}
        assert raw_values(command.parse(["-t", "--level"]).params) == {tag.key: "--level"}
        assert raw_values(command.parse(["-t--level"]).params) == {tag.key: "--level"}

    def test_direct_click_ambiguity_with_an_equals_value_reports_candidates(self) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", TextType())
        right = _module_param(ModuleId(("B", "two")), "level", TextType())
        command = _command_with_module_params(program, left, right)

        with pytest.raises(click.UsageError) as exc_info:
            command.command.main(args=["--level=hello"], standalone_mode=False)

        assert left.declaration_path in str(exc_info.value)
        assert right.declaration_path in str(exc_info.value)

    def test_help_sections_and_completion_hide_hidden_module_params(self) -> None:
        program = self._program()
        own = _module_param(program.module, "verbose", BoolType(), doc="Own setting.")
        logging = _module_param(
            ModuleId(("A", "logging")), "level", BoolType(), scope_path=("debug",), doc="Log level."
        )
        hidden = _module_param(ModuleId(("A", "logging")), "secret", TextType(), hidden=True)
        command = _command_with_module_params(program, own, logging, hidden)

        help_text = command.render_help("agm exec tool.agl")

        assert "Parameters of tool" in help_text
        assert "Parameters of A/logging" in help_text
        assert "--verbose" in help_text
        assert "--level" in help_text
        assert "--tool.verbose" not in help_text
        assert "--logging.debug.level" not in help_text
        assert "--secret" not in help_text
        spellings = command.option_spellings()
        expected = {
            "--verbose",
            "--tool.verbose",
            "--logging.debug.level",
            "--A.logging.debug.level",
        }
        assert expected <= set(spellings)
        assert "--secret" not in spellings

    def test_surface_resolves_each_flag_independently(self) -> None:
        program = self._program()
        own = _module_param(program.module, "verbose", BoolType())
        signature = _param("verbose", BoolType())
        program = ProgramDeclInfo(
            module=program.module,
            scope_path=program.scope_path,
            name=program.name,
            node_id=program.node_id,
            span=program.span,
            parameters=(signature,),
            is_entry=program.is_entry,
            doc=program.doc,
            reachable=program.reachable,
            closure=program.closure,
        )
        command = _command_with_module_params(program, own)

        assert raw_values(command.parse(["--tool.verbose"]).params) == {own.key: True}
        assert raw_values(command.parse(["--verbose"]).arguments.named) == {"verbose": True}

    def test_negation_collision_keeps_unrelated_resolving_forms(self) -> None:
        program = self._program()
        foo = _module_param(program.module, "foo", BoolType())
        no_foo = _module_param(program.module, "no-foo", BoolType())
        command = _command_with_module_params(program, foo, no_foo)

        assert raw_values(command.parse(["--foo"]).params) == {foo.key: True}
        assert raw_values(command.parse(["--no-no-foo"]).params) == {no_foo.key: False}
        with pytest.raises(ValueError) as exc_info:
            command.parse(["--no-foo"])
        assert foo.declaration_path in str(exc_info.value)
        assert no_foo.declaration_path in str(exc_info.value)

    def test_module_params_keep_each_resolving_polarity_independently(self) -> None:
        program = self._program()
        foo = _module_param(program.module, "foo", BoolType())
        no_foo = _module_param(program.module, "no-foo", BoolType())
        qualified_shadow = _module_param(
            program.module, "shadow", TextType(), external="no-tool.foo"
        )
        command = _command_with_module_params(program, foo, no_foo, qualified_shadow)

        assert raw_values(command.parse(["--foo"]).params) == {foo.key: True}
        assert raw_values(command.parse(["--no-no-foo"]).params) == {no_foo.key: False}

    def test_module_bool_keeps_only_a_resolving_negative_polarity(self) -> None:
        program = self._program()
        foo = _module_param(program.module, "foo", BoolType())
        no_foo = _module_param(program.module, "no-foo", BoolType())
        qualified_shadow = _module_param(
            program.module, "shadow", TextType(), external="tool.no-foo"
        )
        command = _command_with_module_params(program, foo, no_foo, qualified_shadow)

        assert raw_values(command.parse(["--no-no-foo"]).params) == {no_foo.key: False}

    def test_an_indented_example_block_in_a_module_parameter_doc_keeps_its_lines(self) -> None:
        program = self._program()
        aspects = _module_param(program.module, "aspects", TextType(), doc=_LISTING_DOC)

        command = _command_with_module_params(program, aspects)

        assert _keeps_listing_lines(command.render_help("agm exec tool.agl"))

    def test_help_renders_a_short_only_module_parameter(self) -> None:
        program = self._program()
        verbose = _module_param(program.module, "verbose", BoolType(), short="v")
        command = build_program_command(
            program,
            frozenset(
                {
                    "--verbose",
                    "--no-verbose",
                    "--tool.verbose",
                    "--no-tool.verbose",
                }
            ),
            (verbose,),
        )
        assert isinstance(command, ProgramCommand)

        help_text = command.render_help("agm exec tool.agl")

        assert "-v" in help_text

    def test_help_omits_a_metavar_for_a_negative_only_option_module_parameter(self) -> None:
        program = self._program()
        # The signature's ``--no-foo`` takes the module parameter's positive flag.
        signature = replace(program, parameters=(_param("foo", BoolType()),))
        no_foo = _module_param(ENTRY_ID, "no-foo", _option_type(TextType()))
        command = build_program_command(signature, EXEC_RESERVED_FLAGS, (no_foo,))
        assert isinstance(command, ProgramCommand)

        help_text = command.render_help("agm exec tool.agl")

        assert "--no-no-foo" in help_text
        assert "--no-no-foo TEXT" not in help_text

    def test_module_bool_rejects_both_resolving_polarities(self) -> None:
        program = self._program()
        verbose = _module_param(program.module, "verbose", BoolType())
        command = _command_with_module_params(program, verbose)

        with pytest.raises(ValueError):
            command.parse(["--verbose", "--no-verbose"])

    def test_module_option_keeps_a_resolving_negative_polarity(self) -> None:
        program = self._program()
        region = _module_param(program.module, "region", _option_type(TextType()))
        no_region = _module_param(program.module, "no-region", _option_type(TextType()))
        qualified_shadow = _module_param(
            program.module, "shadow", TextType(), external="tool.no-region"
        )
        command = _command_with_module_params(program, region, no_region, qualified_shadow)

        assert raw_values(command.parse(["--no-no-region"]).params) == {
            no_region.key: {"$case": "None"}
        }

    def test_host_shadowing_keeps_only_the_module_qualified_form(self) -> None:
        program = self._program()
        help_param = _module_param(program.module, "help", BoolType())
        command = _command_with_module_params(program, help_param)

        assert raw_values(command.parse(["--tool.help"]).params) == {help_param.key: True}
        with pytest.raises(ProgramHelpRequested):
            command.parse(["--help"])

    def test_module_env_applies_when_only_its_negative_flag_resolves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        program = self._program()
        foo = _module_param(program.module, "foo", BoolType())
        no_foo = _module_param(program.module, "no-foo", BoolType(), env="TOOL_NO_FOO")
        qualified_shadow = _module_param(
            program.module, "shadow", TextType(), external="tool.no-foo"
        )
        command = _command_with_module_params(program, foo, no_foo, qualified_shadow)
        monkeypatch.setenv("TOOL_NO_FOO", "true")

        assert raw_values(command.parse([]).params) == {no_foo.key: True}
        assert raw_values(command.parse(["--no-no-foo"]).params) == {no_foo.key: False}

    def test_module_env_applies_when_every_cli_spelling_is_shadowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        program = self._program()
        foo = _module_param(program.module, "foo", TextType(), env="TOOL_FOO")
        result = build_program_command(
            program,
            frozenset({"--foo", "--no-foo", "--tool.foo", "--no-tool.foo"}),
            (foo,),
        )
        assert isinstance(result, ProgramCommand)
        monkeypatch.setenv("TOOL_FOO", "value")

        assert raw_values(result.parse([]).params) == {foo.key: "value"}
        # The declaration standing for the variable is not one anyone can type.
        with pytest.raises(ValueError):
            result.parse(["--_module-env-0", "typed"])
        assert "--_" not in result.render_help("main")

    def test_module_env_applies_independently_despite_an_ambiguous_bare_spelling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        program = self._program()
        left = _module_param(ModuleId(("A", "one")), "level", BoolType(), env="LEFT_LEVEL")
        right = _module_param(ModuleId(("B", "two")), "level", BoolType(), env="RIGHT_LEVEL")
        command = _command_with_module_params(program, left, right)
        monkeypatch.setenv("LEFT_LEVEL", "true")
        monkeypatch.setenv("RIGHT_LEVEL", "false")

        assert raw_values(command.parse([]).params) == {left.key: True, right.key: False}
        # Their qualified flags are listed; the ambiguous one is not.
        assert "--level" not in command.render_help("agm exec tool.agl")

    def test_all_hidden_module_params_omit_their_help_section(self) -> None:
        program = self._program()
        secret = _module_param(program.module, "secret", TextType(), hidden=True)
        command = _command_with_module_params(program, secret)

        help_text = command.render_help("agm exec tool.agl")

        assert "Parameters of tool" not in help_text

    def test_module_value_options_protect_their_separate_values(self) -> None:
        program = self._program()
        message = _module_param(program.module, "message", TextType(), short="m")
        enabled = _module_param(program.module, "enabled", BoolType())
        command = _command_with_module_params(program, message, enabled)

        assert command.value_token_indexes(
            ["--message", "--no-stdlib", "-m", "--no-stdlib", "--enabled"]
        ) == frozenset({1, 3})

    def test_value_options_include_path_typed_module_parameters(self) -> None:
        program = self._program()
        output = _module_param(program.module, "out", _PATH)
        command = _command_with_module_params(program, output)

        value_options = [
            (param.name, spellings, is_path_type(param.type))
            for param, spellings in command.value_options()
        ]

        assert value_options == [("out", ("--out", "--tool.out"), True)]

    def test_value_options_exclude_negative_optional_module_path_flags(self) -> None:
        program = self._program()
        output = _module_param(program.module, "out", _option_type(_PATH))
        command = _command_with_module_params(program, output)

        value_options = [(param.name, spellings) for param, spellings in command.value_options()]

        assert value_options == [("out", ("--out", "--tool.out"))]

    def test_program_arguments_stay_separate_without_module_param_values(self) -> None:
        program = self._program()
        module_param = _module_param(program.module, "verbose", BoolType())
        signature = _param("name", TextType())
        program = ProgramDeclInfo(
            module=program.module,
            scope_path=program.scope_path,
            name=program.name,
            node_id=program.node_id,
            span=program.span,
            parameters=(signature,),
            is_entry=program.is_entry,
            doc=program.doc,
            reachable=program.reachable,
            closure=program.closure,
        )
        command = _command_with_module_params(program, module_param)

        parsed = command.parse(["--name", "Ada"])

        assert raw_values(parsed.arguments.named) == {"name": "Ada"}
        assert parsed.params == {}


class TestEngineSettingFlags:
    """The engine settings project onto flags through the shared module-parameter projection."""

    @staticmethod
    def _engine_command() -> ProgramCommand:
        return engine_command()

    @staticmethod
    def _values(*tokens: str) -> dict[str, object]:
        return {key[2]: item.value for key, item in parse_engine_flags(tokens).items()}

    def test_no_reserved_flag_is_an_engine_setting_flag(self) -> None:
        """So no host with a program-less surface needs to reserve against them."""
        import typer.main

        from agnette.agm import cli

        group = typer.main.get_command(cli.app)
        assert isinstance(group, TyperGroup)
        repl_flags = {
            flag
            for param in group.commands["repl"].params
            if isinstance(param, TyperOption)
            for flag in (*param.opts, *param.secondary_opts)
        }
        engine_flags = set(self._engine_command().option_spellings()) - {"--help", "-h"}

        assert not engine_flags & (repl_flags | EXEC_RESERVED_FLAGS | REGISTERED_RESERVED_FLAGS)
        assert engine_flags >= {"--timeout", "--no-trace"}

    def test_every_setting_has_its_bare_flag_and_the_negations_its_type_has(self) -> None:
        flags = {opt for param in self._engine_command().params for opt in param.opts}

        assert {"--trace", "--no-trace", "--timeout", "--no-timeout"} <= flags
        assert {"--strict-json", "--no-strict-json", "--debug", "--no-debug"} <= flags
        assert {"--agent", "--sandbox", "--parse-error-retries"} <= flags
        assert "--no-agent" not in flags

    def test_the_trace_file_setting_has_no_negation_of_its_own(self) -> None:
        flags = {opt for param in self._engine_command().params for opt in param.opts}

        assert "--trace-file" in flags
        assert "--no-trace-file" not in flags

    def test_values_are_the_raw_values_the_resolver_decodes(self) -> None:
        assert self._values("--timeout", "30s", "--debug", "--no-strict-json") == {
            "timeout": OptionSome("30s"),
            "debug": True,
            "strict-json": False,
        }
        assert self._values("--no-timeout") == {"timeout": option_none_raw()}
        assert self._values("--parse-error-retries", "3") == {"parse-error-retries": "3"}

    def test_unsupplied_settings_are_absent(self) -> None:
        assert self._values() == {}

    def test_the_qualified_spelling_is_unavailable_without_a_program(self) -> None:
        with pytest.raises(ValueError):
            self._engine_command().parse(["--std.config.timeout", "5s"])

    @pytest.mark.parametrize(
        "tokens",
        [
            ["--trace", "--no-trace"],
            ["--trace", "--trace-file", "x"],
            ["--no-trace", "--trace-file", "x"],
            ["--timeout", "5s", "--no-timeout"],
        ],
    )
    def test_conflicting_flags_of_one_setting_or_register_are_rejected(
        self, tokens: list[str]
    ) -> None:
        with pytest.raises(ValueError):
            self._values(*tokens)

    def test_a_program_with_a_parameter_of_the_same_name_keeps_the_setting_qualified(
        self,
    ) -> None:
        result = build_program_command(
            _program(_param("debug", BoolType())), EXEC_RESERVED_FLAGS, engine_setting_params()
        )

        assert isinstance(result, ProgramCommand)
        parsed = result.parse(["--debug", "--std.config.debug"])
        assert raw_values(parsed.arguments.named) == {"debug": True}
        engine = split_engine_values(parsed.params)[1]
        assert {key[2]: item.value for key, item in engine.items()} == {"debug": True}

    @staticmethod
    def _qualified_command() -> ProgramCommand:
        result = build_program_command(_program(), EXEC_RESERVED_FLAGS, engine_setting_params())
        assert isinstance(result, ProgramCommand)
        return result

    @pytest.mark.parametrize(
        ("tokens", "named"),
        [
            (["--std.config.timeout", "1", "--std.config.timeout", "2"], "--std.config.timeout"),
            (["--timeout", "1", "--std.config.timeout", "2"], "--std.config.timeout"),
            (["--std.config.timeout", "1", "--no-std.config.timeout"], "--no-std.config.timeout"),
            (["--no-std.config.debug", "--no-std.config.debug"], "--no-std.config.debug"),
        ],
    )
    def test_a_rejected_option_is_named_as_typed(self, tokens: list[str], named: str) -> None:
        with pytest.raises(ValueError, match=f"'{named}'"):
            self._qualified_command().parse(tokens)

    def test_the_parse_records_each_option_as_typed(self) -> None:
        parsed = self._qualified_command().parse(["--std.config.timeout", "1", "--debug"])

        engine = split_engine_values(parsed.params)[1]
        assert {key[2]: item.origin for key, item in engine.items()} == {
            "timeout": ValueOrigin.argument("--std.config.timeout"),
            "debug": ValueOrigin.argument("--debug"),
        }

    def test_the_parse_records_where_each_value_was_written(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GREET_WHO", "world")
        level = _module_param(ModuleId.from_path("lib"), "level", IntType(), short="l")
        command = _command_with_module_params(
            _program(
                _param("who", TextType(), env="GREET_WHO"),
                _param("name", TextType()),
                _param("count", IntType(), short="n"),
            ),
            level,
        )

        parsed = command.parse(["--name", "x", "-n", "2", "-l", "3"])

        assert {name: item.origin for name, item in parsed.arguments.named.items()} == {
            "who": ValueOrigin.environment("environment variable GREET_WHO"),
            "name": ValueOrigin.argument("--name"),
            "count": ValueOrigin.argument("-n"),
        }
        assert parsed.params[level.key].origin == ValueOrigin.argument("-l")

    @pytest.mark.parametrize("env_set", [True, False])
    @pytest.mark.parametrize("by_name", [True, False])
    def test_a_positional_token_filling_a_parameter_with_a_variable_is_an_argument(
        self, env_set: bool, by_name: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if env_set:
            monkeypatch.setenv("GREET_WHO", "world")
        command = _command(
            _param("who", TextType(), ParamZone.STANDARD, env="GREET_WHO", cli_positional=by_name)
        )

        arguments = command.parse(["moon"]).arguments

        token = arguments.named["who"] if by_name else arguments.positional[0]
        assert token == HostValue("moon", ValueOrigin.argument(None))
        assert len(arguments.named) + len(arguments.positional) == 1

    def test_a_register_conflict_names_the_options_as_typed(self) -> None:
        from agnette.agm.cli_support.engine_seeds import reject_register_conflicts

        parsed = self._qualified_command().parse(
            ["--std.config.trace-file", "x", "--no-std.config.trace"]
        )

        with pytest.raises(ValueError, match="--std.config.trace-file") as exc_info:
            reject_register_conflicts(parsed.params)
        assert "--no-std.config.trace" in str(exc_info.value)


class TestProgramCommandFor:
    def test_returns_the_built_command_for_a_valid_signature(self) -> None:
        from agnette.agm.cli_support.program_options import program_command_for

        command = program_command_for(_program(_param("name", TextType())), EXEC_RESERVED_FLAGS)

        assert isinstance(command, ProgramCommand)
        assert "--name" in command.option_spellings()

    def test_degrades_to_none_on_a_reservation_collision(self) -> None:
        from agnette.agm.cli_support.program_options import program_command_for

        assert (
            program_command_for(_program(_param("help", TextType())), EXEC_RESERVED_FLAGS) is None
        )

    def test_no_program_is_none(self) -> None:
        from agnette.agm.cli_support.program_options import program_command_for

        assert program_command_for(None, EXEC_RESERVED_FLAGS) is None


class TestHostLookingProgramValues:
    """A host must not consume tokens that a program option owns as values."""

    def test_finds_every_separate_value_form(self) -> None:
        command = _command(
            _param("verbose", BoolType()),
            _param("message", TextType()),
            _param("region", _option_type(TextType())),
            _param("tag", TextType(), short="t"),
        )
        tokens = [
            "word",
            "--verbose",
            "--message",
            "--no-stdlib",
            "--region",
            "--no-stdlib",
            "--no-region",
            "-t",
            "--trace",
            "-tagm",
            "--message=inline",
            "--",
            "--message",
        ]

        assert command.value_token_indexes(tokens) == frozenset({3, 5, 8})

    def test_a_module_value_parameter_named_no_x_takes_its_value_after_its_positive_flag(
        self,
    ) -> None:
        program = _program()
        module_param = _module_param(ENTRY_ID, "no-cache", TextType())
        command = _command_with_module_params(program, module_param)

        assert command.option_arity()["--no-cache"] is True
        assert command.value_token_indexes(["--no-cache", "value"]) == frozenset({1})

    def test_incomplete_and_unknown_short_options_claim_no_value(self) -> None:
        command = _command(_param("message", TextType()), _param("tag", TextType(), short="t"))

        assert command.value_token_indexes(["--message"]) == frozenset()
        assert command.value_token_indexes(["-x", "-t"]) == frozenset()

    def test_protection_only_rewrites_host_spelled_values(self) -> None:
        command = _command(_param("message", TextType()))

        protected, replacements = protect_host_option_values(
            ["--message", "--no-stdlib"], command, frozenset({"--no-stdlib"})
        )

        assert protected == ["--message", "agm-program-value-1"]
        assert replacements == {"agm-program-value-1": "--no-stdlib"}

    @pytest.mark.parametrize("value", ["-pnot-a-program", "-csource", "-Idir"])
    def test_protection_recognizes_attached_host_short_option_values(self, value: str) -> None:
        command = _command(_param("message", TextType()))

        protected, replacements = protect_host_option_values(
            ["--message", value], command, {"-p": True, "-c": True, "-I": True}
        )

        assert protected == ["--message", "agm-program-value-1"]
        assert replacements == {"agm-program-value-1": value}

    def test_host_option_value_is_not_scanned_as_a_program_option(self) -> None:
        command = _command(_param("message", TextType()))

        protected, replacements = protect_host_option_values(
            ["--trace-file", "--message", "--no-stdlib"],
            command,
            {"--trace-file": True, "--no-stdlib": False},
        )

        assert protected == ["--trace-file", "--message", "--no-stdlib"]
        assert replacements == {}

    def test_bare_marker_used_as_a_program_value_is_protected(self) -> None:
        command = _command(_param("message", TextType()))

        protected, replacements = protect_host_option_values(
            ["--message", "--", "--no-stdlib"], command, {"--no-stdlib": False}
        )

        assert protected == ["--message", "agm-program-value-1", "--no-stdlib"]
        assert replacements == {"agm-program-value-1": "--"}

    def test_preview_placeholder_does_not_collide_with_a_literal_token(self) -> None:
        from agnette.agm.cli_support.program_options import protect_potential_program_values

        assert protect_potential_program_values(
            ["--message", "--no-stdlib", "agm-program-preview-1"],
            {"--no-stdlib": False},
        ) == ["--message", "agm-program-preview-1-1", "agm-program-preview-1"]

    def test_value_scan_walks_past_a_short_flag_in_a_bundle(self) -> None:
        command = _command(
            _param("verbose", BoolType(), short="v"),
            _param("tag", TextType(), short="t"),
        )

        assert command.value_token_indexes(["-vt", "value"]) == frozenset({1})

    def test_protection_uses_a_placeholder_distinct_from_literal_arguments(self) -> None:
        command = _command(_param("message", TextType()))

        protected, replacements = protect_host_option_values(
            ["--message", "--no-stdlib", "agm-program-value-1"],
            command,
            frozenset({"--no-stdlib"}),
        )

        assert protected == ["--message", "agm-program-value-1-1", "agm-program-value-1"]
        assert replacements == {"agm-program-value-1-1": "--no-stdlib"}

    def test_protection_leaves_unselected_and_non_host_values_unchanged(self) -> None:
        command = _command(_param("message", TextType()))

        assert protect_host_option_values(
            ["--message", "value"], command, frozenset({"--no-stdlib"})
        ) == (
            ["--message", "value"],
            {},
        )
        assert protect_host_option_values(
            ["--message", "--no-stdlib"], None, frozenset({"--no-stdlib"})
        ) == (
            ["--message", "--no-stdlib"],
            {},
        )


class TestExecProgramName:
    def test_a_file_invocation_names_its_source(self) -> None:
        assert exec_program_name(file="prog.agl", program=None) == "agm exec prog.agl"

    def test_a_selected_program_is_part_of_the_invocation(self) -> None:
        assert (
            exec_program_name(file="prog.agl", program="review::main")
            == "agm exec prog.agl -p review::main"
        )

    def test_an_inline_source_is_named_by_its_option(self) -> None:
        assert exec_program_name(file=None, program=None) == "agm exec -c SOURCE"


# ---------------------------------------------------------------------------
# split_exec_tail / retain_end_of_options
# ---------------------------------------------------------------------------


class TestSplitExecTail:
    """``agm exec``'s FILE argument, derived from the tail Click leaves."""

    def _split(self, *tail: str) -> ExecTail:
        from agnette.agm.cli_support.program_options import split_exec_tail

        return split_exec_tail(tail)

    def test_a_lone_token_is_the_file(self) -> None:
        assert self._split("prog.agl") == ExecTail(file="prog.agl", tokens=())

    def test_tokens_after_the_file_belong_to_the_program(self) -> None:
        assert self._split("prog.agl", "--name", "x") == ExecTail(
            file="prog.agl", tokens=("--name", "x")
        )

    def test_a_host_help_flag_before_the_file_is_not_the_file(self) -> None:
        assert self._split("-h", "prog.agl") == ExecTail(file="prog.agl", tokens=("-h",))

    def test_a_program_option_before_the_file_takes_its_value_with_it(self) -> None:
        assert self._split("-h", "--name", "x", "prog.agl") == ExecTail(
            file="prog.agl", tokens=("-h", "--name", "x")
        )

    def test_a_short_program_option_before_the_file_takes_its_value_with_it(self) -> None:
        assert self._split("-h", "-n", "x", "prog.agl") == ExecTail(
            file="prog.agl", tokens=("-h", "-n", "x")
        )

    @pytest.mark.parametrize(
        ("tail", "param"),
        (
            (("--verbose", "prog.agl"), _param("verbose", BoolType())),
            (("-nvalue", "prog.agl"), _param("name", TextType(), short="n")),
            (("--name", "--x", "prog.agl"), _param("name", TextType())),
        ),
    )
    def test_an_ambiguous_pre_file_option_uses_the_programs_own_arity(
        self, tail: tuple[str, ...], param: ProgramParamInfo
    ) -> None:
        command = _command(param)
        selected = split_exec_tail(
            tail,
            program_command_for_file=lambda file: command if file == "prog.agl" else None,
        )

        assert selected == ExecTail(file="prog.agl", tokens=tail[:-1])

    def test_an_inline_value_leaves_the_next_token_as_the_file(self) -> None:
        assert self._split("--name=x", "prog.agl") == ExecTail(
            file="prog.agl", tokens=("--name=x",)
        )

    def test_a_host_option_spelled_inline_is_still_the_hosts(self) -> None:
        assert self._split("--program=main", "prog.agl") == ExecTail(
            file="prog.agl", tokens=("--program=main",)
        )

    def test_no_file_at_all(self) -> None:
        assert self._split("--help") == ExecTail(file=None, tokens=("--help",))

    def test_a_lone_dash_is_a_value_not_an_option(self) -> None:
        assert self._split("-") == ExecTail(file="-", tokens=())

    def test_the_token_after_the_marker_is_the_file_however_it_is_spelled(self) -> None:
        assert self._split("--", "--weird.agl", "-h") == ExecTail(
            file="--weird.agl", tokens=("-h",)
        )

    def test_a_marker_after_the_file_is_forwarded_to_the_program(self) -> None:
        """The FILE was named before the marker, so the marker was written for
        the program and reaches its own parser in place."""
        assert self._split("prog.agl", "--", "-x") == ExecTail(file="prog.agl", tokens=("--", "-x"))

    def test_a_marker_naming_a_flag_shaped_file_is_the_one_the_host_consumes(self) -> None:
        assert self._split("--", "--weird.agl", "--", "-x") == ExecTail(
            file="--weird.agl", tokens=("--", "-x")
        )

    def test_a_trailing_marker_names_no_file(self) -> None:
        assert self._split("-h", "--") == ExecTail(file=None, tokens=("-h", "--"))

    def test_a_pre_file_option_uses_the_programs_arity_past_a_marker(self) -> None:
        """The marker ends host option scanning; it does not stop the selected
        program's own arity from settling which earlier token is the FILE."""
        command = _command(_param("verbose", BoolType()))

        selected = split_exec_tail(
            ("--verbose", "prog.agl", "--", "World"),
            program_command_for_file=lambda file: command if file == "prog.agl" else None,
        )

        assert selected == ExecTail(file="prog.agl", tokens=("--verbose", "--", "World"))

    def test_a_marker_naming_a_program_outranks_the_pre_marker_probe(self) -> None:
        """A marker the reader wrote is an explicit statement of which token is
        the FILE, so it settles the split before the pre-marker probe — whose
        right-to-left guess would otherwise claim a program flag's value."""
        command = _command(_param("input", TextType()))

        def resolve(file: str) -> ProgramCommand | None:
            return command if file in {"inp.agl", "--weird.agl"} else None

        selected = split_exec_tail(
            ("--input", "inp.agl", "--", "--weird.agl"), program_command_for_file=resolve
        )

        assert selected == ExecTail(file="--weird.agl", tokens=("--input", "inp.agl"))

    def test_a_trailing_marker_names_no_file_even_with_a_resolver(self) -> None:
        """There is no token after the marker to name, so the pre-marker tokens
        are all there is — and they name no program here."""
        command = _command(_param("verbose", BoolType()))

        selected = split_exec_tail(
            ("-h", "--"),
            program_command_for_file=lambda file: command if file == "prog.agl" else None,
        )

        assert selected == ExecTail(file=None, tokens=("-h", "--"))


class TestRetainEndOfOptions:
    """The marker Click removes is doubled so the split can still see it."""

    def test_a_marker_is_doubled_in_place(self) -> None:
        from agnette.agm.cli_support.program_options import retain_end_of_options

        assert retain_end_of_options(["-p", "main", "--", "x"]) == ["-p", "main", "--", "--", "x"]

    def test_only_the_first_marker_is_doubled(self) -> None:
        from agnette.agm.cli_support.program_options import retain_end_of_options

        assert retain_end_of_options(["--", "--", "x"]) == ["--", "--", "--", "x"]

    def test_a_tail_without_a_marker_is_unchanged(self) -> None:
        from agnette.agm.cli_support.program_options import retain_end_of_options

        assert retain_end_of_options(["prog.agl", "-h"]) == ["prog.agl", "-h"]

    def test_a_marker_owned_by_a_host_option_is_not_doubled(self) -> None:
        from agnette.agm.cli_support.program_options import retain_end_of_options

        assert retain_end_of_options(
            ["--trace-file", "--", "--no-stdlib", "prog.agl"],
            {"--trace-file": True, "--no-stdlib": False},
        ) == ["--trace-file", "--", "--no-stdlib", "prog.agl"]

    def test_a_host_short_bundle_can_end_in_a_value_option(self) -> None:
        from agnette.agm.cli_support.program_options import retain_end_of_options

        assert retain_end_of_options(["-hp", "value", "--"], {"-h": False, "-p": True}) == [
            "-hp",
            "value",
            "--",
            "--",
        ]
