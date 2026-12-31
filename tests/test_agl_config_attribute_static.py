"""Static semantics of the ``@config`` program attribute.

``@config`` entries resolve their keys and values in the scope that declares
the ``program def`` (before its own parameter scope opens), then type check:
each key must name a root ``std/config`` engine setting or a whole-program
``@param`` binding, no two entries may name the same target, and each value
must be a constant expression assignable to the target's type.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError
from agnette.agl.scope.program import resolve_program
from agnette.agl.scope.symbols import AglScopeError, UnknownMemberError, UnknownQualifierError
from agnette.agl.typecheck.env import AglTypeError
from agnette.agl.typecheck.program import check_program
from tests.agl.ir_harness import make_file_graph_from_files
from tests.agl.module_graph import resolve_and_check_entry


def _check(source: str) -> None:
    """Resolve and type-check a single-module *source*, raising on any static error."""
    resolve_and_check_entry(source)


def _check_multi(tmp_path: Path, modules: dict[str, str]) -> None:
    """Resolve and type-check a multi-module program, raising on any static error."""
    graph = make_file_graph_from_files(tmp_path, modules)
    resolved_program = resolve_program(graph)
    check_program(resolved_program)


def _spanned(error: AglError, source: str) -> tuple[int, str]:
    """Return *error*'s line and the *source* text its span covers."""
    span = error.span
    assert span is not None
    return span.start_line, source[span.start_offset : span.end_offset]


def _rejected(error: type[AglError], source: str) -> tuple[int, str]:
    """Check single-module *source*, expecting *error*; return its location."""
    with pytest.raises(error) as raised:
        resolve_and_check_entry(source)
    return _spanned(raised.value, source)


def _rejected_multi(
    error: type[AglError], tmp_path: Path, modules: dict[str, str]
) -> tuple[int, str]:
    """Check a multi-module program, expecting *error* located in its entry module."""
    with pytest.raises(error) as raised:
        _check_multi(tmp_path, modules)
    return _spanned(raised.value, modules["entry"])


class TestAcceptedConfigTargets:
    def test_engine_setting_bool(self) -> None:
        _check(
            "import std/config\n\n@config(config::trace = true)\nprogram def main() -> unit = ()\n"
        )

    def test_engine_setting_option_text(self) -> None:
        _check(
            "import std/config\n\n"
            "@config(std/config::timeout = Some(1800))\n"
            "program def main() -> unit = ()\n"
        )

    def test_engine_setting_agent(self) -> None:
        _check(
            "import std/config\n\n"
            '@config(config::agent = AgentClaude("opus", "high"))\n'
            "program def main() -> unit = ()\n"
        )

    def test_own_module_param_bare_name(self) -> None:
        _check("@param let count: int = 1\n\n@config(count = 2)\nprogram def main() -> unit = ()\n")

    def test_value_naming_this_modules_own_constant(self) -> None:
        _check(
            "@param let count: int = 1\n"
            "let other: int = 2\n\n"
            "@config(count = other)\n"
            "program def main() -> unit = ()\n"
        )

    def test_value_interpolating_this_modules_own_constant(self) -> None:
        _check(
            '@param let label: text = "plain"\n'
            'let suffix = "tail"\n\n'
            '@config(label = "head-%{suffix}")\n'
            "program def main() -> unit = ()\n"
        )

    def test_own_module_param_current_module_anchored_name(self) -> None:
        _check(
            "@param let count: int = 1\n\n@config(::count = 2)\nprogram def main() -> unit = ()\n"
        )

    def test_own_module_param_declared_name_not_opt_name(self) -> None:
        _check(
            '@param @opt-name("threshold") let count: int = 1\n\n'
            "@config(count = 2)\n"
            "program def main() -> unit = ()\n"
        )

    def test_own_module_param_declared_later_in_the_module(self) -> None:
        """A ``@param let`` is a static-root module-level binding, visible
        regardless of textual order like any other, so a ``@config`` entry
        may reference one declared after the ``program def``."""
        _check("@config(count = 1)\nprogram def main() -> unit = ()\n\n@param let count: int = 0\n")

    def test_scoped_param(self) -> None:
        _check(
            "scope Logging\n"
            "  @param let level: int = 1\n"
            "end Logging\n\n"
            "@config(Logging::level = 2)\n"
            "program def main() -> unit = ()\n"
        )

    def test_program_inside_a_scope_region(self) -> None:
        _check(
            "@param let count: int = 1\n\n"
            "scope Tools\n"
            "\n"
            "  @config(count = 2)\n"
            "  program def run() -> unit = ()\n"
            "end Tools\n\n"
            "program def main() -> unit = ()\n"
        )

    def test_enum_constructor_value(self) -> None:
        _check(
            "import std/agent\n\n"
            "@param let mode: AgentSandbox = AgentSandbox::Disabled\n\n"
            "@config(mode = AgentSandbox::Native)\n"
            "program def main() -> unit = ()\n"
        )

    def test_negative_number_value(self) -> None:
        _check(
            "@param let offset: int = 0\n\n@config(offset = -5)\nprogram def main() -> unit = ()\n"
        )

    def test_array_value(self) -> None:
        _check(
            "@param let names: array[text] = []\n\n"
            '@config(names = ["a", "b"])\n'
            "program def main() -> unit = ()\n"
        )

    def test_dict_value(self) -> None:
        _check(
            "@param let counts: dict[text, int] = {}\n\n"
            '@config(counts = {"a": 1})\n'
            "program def main() -> unit = ()\n"
        )

    def test_imported_module_param_via_suffix_route(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper\n\n@config(helper::value = 2)\nprogram def main() -> unit = ()\n"
                ),
                "helper": "@param let value: int = 1\n",
            },
        )

    def test_imported_module_param_via_anchored_route(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(/helper::value = 2)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "@param let value: int = 1\n",
            },
        )

    def test_own_module_param_var(self) -> None:
        _check("@param var count: int = 1\n\n@config(count = 2)\nprogram def main() -> unit = ()\n")

    def test_program_names_its_own_scope_regions_param_bare(self) -> None:
        _check(
            "scope Tools\n"
            "  @param let level: int = 1\n\n"
            "  @config(level = 2)\n"
            "  program def run() -> unit = ()\n"
            "end Tools\n"
        )

    def test_imported_module_param_via_rename_spelling(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper::{value as v}\n\n"
                    "@config(v = 2)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "@param let value: int = 1\n",
            },
        )


class TestAcceptedFunctionParameterTargets:
    """A key may also name a ``@param`` parameter of a ``def`` or a program parameter."""

    def test_function_param_of_this_module(self) -> None:
        _check(
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            "@config(refine::steps = 7)\n"
            "program def main() -> unit = ()\n"
        )

    def test_function_param_of_a_scoped_function(self) -> None:
        _check(
            "scope Tools\n"
            "  def refine(@param steps: int = 4) -> int = steps\n"
            "end Tools\n\n"
            "@config(Tools::refine::steps = 7)\n"
            "program def main() -> unit = ()\n"
        )

    def test_function_param_of_an_imported_module_via_suffix_route(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(helper::refine::steps = 7)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "def refine(@param steps: int = 4) -> int = steps\n",
            },
        )

    def test_function_param_of_an_imported_module_via_anchored_route(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(/helper::refine::steps = 7)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "def refine(@param steps: int = 4) -> int = steps\n",
            },
        )

    def test_function_param_through_a_current_module_anchor(self) -> None:
        _check(
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            "@config(::refine::steps = 7)\n"
            "program def main() -> unit = ()\n"
        )

    def test_method_param_through_its_receiver(self, tmp_path: Path) -> None:
        _check_multi(
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(helper::Counter::bump::by = 3)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": (
                    "record Counter\n  start: int\n\n"
                    "def Counter::bump(self, @param by: int = 1) -> int = self.start + by\n"
                ),
            },
        )

    def test_param_named_by_its_declared_name_not_its_opt_name(self) -> None:
        _check(
            'def refine(@param @opt-name("limit") steps: int = 4) -> int = steps\n\n'
            "@config(refine::steps = 7)\n"
            "program def main() -> unit = ()\n"
        )

    def test_own_program_argument(self) -> None:
        _check("@config(main::x = 2)\nprogram def main(x: int) -> unit = ()\n")

    def test_own_program_param_argument(self) -> None:
        _check("@config(main::x = 2)\nprogram def main(@param x: int = 1) -> unit = ()\n")

    def test_another_programs_param_argument(self) -> None:
        _check(
            "program def other(@param x: int = 1) -> unit = ()\n\n"
            "@config(other::x = 2)\n"
            "program def main() -> unit = ()\n"
        )

    def test_a_named_only_program_argument(self) -> None:
        _check("@config(main::x = 2)\nprogram def main(@arg-named x: int) -> unit = ()\n")

    def test_function_param_beside_a_module_param_and_an_engine_setting(self) -> None:
        _check(
            "import std/config\n\n"
            "@param let count: int = 1\n"
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            "@config(count = 2, refine::steps = 7, config::trace = true)\n"
            "program def main() -> unit = ()\n"
        )


class TestRejectedConfigTargets:
    def test_a_plain_var_is_not_a_legal_target(self) -> None:
        assert _rejected(
            AglTypeError,
            "let count: int = 1\n\n@config(count = 2)\nprogram def main() -> unit = ()\n",
        ) == (3, "count")

    def test_a_function_is_not_a_legal_target(self) -> None:
        assert _rejected(
            AglTypeError,
            "def helper() -> int = 1\n\n@config(helper = 2)\nprogram def main() -> unit = ()\n",
        ) == (3, "helper")

    def test_a_constructor_is_not_a_legal_target(self) -> None:
        assert _rejected(AglTypeError, "@config(Some = 2)\nprogram def main() -> unit = ()\n") == (
            1,
            "Some",
        )

    def test_the_program_own_signature_parameter_is_unresolved(self) -> None:
        assert _rejected(
            AglScopeError, "@config(count = 2)\nprogram def main(count: int) -> unit = ()\n"
        ) == (1, "count")

    def test_an_undefined_key_is_unresolved(self) -> None:
        assert _rejected(
            AglScopeError, "@config(unknown-name = 2)\nprogram def main() -> unit = ()\n"
        ) == (1, "unknown-name")

    def test_an_opt_name_spelling_does_not_name_the_param(self) -> None:
        assert _rejected(
            AglScopeError,
            '@param @opt-name("threshold") let count: int = 1\n\n'
            "@config(threshold = 2)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "threshold")

    def test_duplicate_target_via_two_spellings_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "@param let count: int = 1\n\n"
            "@config(count = 2, ::count = 3)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "::count")

    def test_a_non_constant_call_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "@param let count: int = 1\n"
            "def helper() -> int = 2\n\n"
            "@config(count = helper())\n"
            "program def main() -> unit = ()\n",
        ) == (4, "helper()")

    def test_a_reference_to_a_non_constant_binding_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "@param let count: int = 1\n"
            "def helper() -> int = 2\n"
            "let other: int = helper()\n\n"
            "@config(count = other)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "helper()")

    def test_a_wrong_typed_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "@param let count: int = 1\n\n"
            '@config(count = "not a number")\n'
            "program def main() -> unit = ()\n",
        ) == (3, '"not a number"')

    def test_an_engine_setting_wrong_typed_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "import std/config\n\n@config(config::trace = 1)\nprogram def main() -> unit = ()\n",
        ) == (3, "1")

    def test_a_non_engine_builtin_var_is_not_a_legal_target(self) -> None:
        assert _rejected(
            AglTypeError,
            "import std/env\n\n@config(env::environ = 0)\nprogram def main() -> unit = ()\n",
        ) == (3, "env::environ")

    def test_a_non_engine_builtin_var_is_not_a_legal_target_via_use_bare(self) -> None:
        assert _rejected(
            AglTypeError,
            "import std/env\nuse std/env::environ\n\n"
            "@config(environ = 0)\n"
            "program def main() -> unit = ()\n",
        ) == (4, "environ")

    def test_duplicate_target_via_two_engine_spellings_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "import std/config\nuse std/config::trace\n\n"
            "@config(trace = true, config::trace = false)\n"
            "program def main() -> unit = ()\n",
        ) == (4, "config::trace")

    def test_duplicate_cross_module_target_via_two_spellings_is_rejected(
        self, tmp_path: Path
    ) -> None:
        assert _rejected_multi(
            AglTypeError,
            tmp_path,
            {
                "entry": (
                    "import helper\n"
                    "import helper::{value as v}\n\n"
                    "@config(helper::value = 2, v = 3)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "@param let value: int = 1\n",
            },
        ) == (4, "v")

    def test_a_body_local_let_is_not_in_scope_for_a_key(self) -> None:
        assert _rejected(
            AglScopeError,
            "def helper() -> int =\n"
            "  let x: int = 1\n"
            "  x\n\n"
            "@config(x = 2)\n"
            "program def main() -> unit = ()\n",
        ) == (5, "x")

    def test_a_type_name_is_not_a_legal_key(self) -> None:
        assert _rejected(
            AglTypeError,
            "enum Color =\n"
            "  | Red\n"
            "  | Green\n\n"
            "@config(Color = 2)\n"
            "program def main() -> unit = ()\n",
        ) == (5, "Color")


class TestRejectedFunctionParameterTargets:
    def test_an_unknown_def_is_unresolved(self) -> None:
        assert _rejected(
            AglScopeError, "@config(nothing::steps = 7)\nprogram def main() -> unit = ()\n"
        ) == (1, "nothing::steps")

    def test_a_qualifier_that_is_no_function_reaches_no_parameter(self) -> None:
        main = "program def main() -> unit = ()\n"
        assert _rejected(
            UnknownQualifierError, f"let steps = 1\n\n@config(steps::x = 7)\n{main}"
        ) == (3, "steps::x")
        assert _rejected(
            UnknownMemberError, f"record Plan\n  steps: int\n\n@config(Plan::steps = 7)\n{main}"
        ) == (4, "Plan::steps")

    def test_an_unknown_parameter_of_a_def_is_unresolved(self) -> None:
        assert _rejected(
            AglScopeError,
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            "@config(refine::missing = 7)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "refine::missing")

    def test_a_non_param_parameter_of_a_plain_def_is_rejected(self) -> None:
        assert _rejected(
            AglScopeError,
            "def refine(steps: int = 4) -> int = steps\n\n"
            "@config(refine::steps = 7)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "refine::steps")

    def test_a_non_param_parameter_of_an_imported_def_is_rejected(self, tmp_path: Path) -> None:
        assert _rejected_multi(
            AglScopeError,
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(helper::refine::steps = 7)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "def refine(steps: int = 4) -> int = steps\n",
            },
        ) == (3, "helper::refine::steps")

    def test_a_type_is_not_a_def(self) -> None:
        assert _rejected(
            AglScopeError,
            "record Box\n  steps: int\n\n"
            "@config(Box::steps = 7)\n"
            "program def main() -> unit = ()\n",
        ) == (4, "Box::steps")

    def test_a_wrong_typed_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            '@config(refine::steps = "many")\n'
            "program def main() -> unit = ()\n",
        ) == (3, '"many"')

    def test_a_wrong_typed_program_argument_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError, '@config(main::x = "many")\nprogram def main(x: int) -> unit = ()\n'
        ) == (1, '"many"')

    def test_a_non_constant_value_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "def refine(@param steps: int = 4) -> int = steps\n"
            "def helper() -> int = 2\n\n"
            "@config(refine::steps = helper())\n"
            "program def main() -> unit = ()\n",
        ) == (4, "helper()")

    def test_duplicate_target_via_two_spellings_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "def refine(@param steps: int = 4) -> int = steps\n\n"
            "@config(refine::steps = 7, ::refine::steps = 8)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "::refine::steps")

    def test_duplicate_cross_module_target_via_two_spellings_is_rejected(
        self, tmp_path: Path
    ) -> None:
        assert _rejected_multi(
            AglTypeError,
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(helper::refine::steps = 7, /helper::refine::steps = 8)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "def refine(@param steps: int = 4) -> int = steps\n",
            },
        ) == (3, "/helper::refine::steps")

    def test_a_signature_parameter_is_still_unresolved_bare(self) -> None:
        assert _rejected(
            AglScopeError, "@config(x = 2)\nprogram def main(x: int) -> unit = ()\n"
        ) == (1, "x")

    def test_another_programs_argument_is_rejected(self) -> None:
        assert _rejected(
            AglScopeError,
            "program def other(x: int = 1) -> unit = ()\n\n"
            "@config(other::x = 2)\n"
            "program def main() -> unit = ()\n",
        ) == (3, "other::x")

    def test_another_modules_programs_argument_is_rejected(self, tmp_path: Path) -> None:
        assert _rejected_multi(
            AglScopeError,
            tmp_path,
            {
                "entry": (
                    "import helper\n\n"
                    "@config(helper::other::x = 2)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "program def other(x: int = 1) -> unit = ()\n",
            },
        ) == (3, "helper::other::x")

    def test_a_positional_only_program_argument_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError, "@config(main::x = 5)\nprogram def main(@arg-pos x: int) -> unit = ()\n"
        ) == (1, "main::x")

    def test_a_positional_only_program_argument_with_default_is_rejected(self) -> None:
        assert _rejected(
            AglTypeError,
            "@config(main::x = 5)\nprogram def main(@arg-pos x: int = 1) -> unit = ()\n",
        ) == (1, "main::x")

    def test_an_unknown_parameter_of_a_renamed_import_is_located_as_spelled(
        self, tmp_path: Path
    ) -> None:
        assert _rejected_multi(
            AglScopeError,
            tmp_path,
            {
                "entry": (
                    "import helper::{refine as r}\n\n"
                    "@config(r::missing = 5)\n"
                    "program def main() -> unit = ()\n"
                ),
                "helper": "def refine(@param steps: int = 4) -> int = steps\n",
            },
        ) == (3, "r::missing")
