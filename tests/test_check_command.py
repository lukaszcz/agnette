"""Tests for the `agm check` CLI command.

Covers:
- CLI wires FILE arguments (one or more), -I/--module-path, and --no-stdlib
  into CheckArgs; missing FILE is a usage error.
- A clean program file, a clean library module (no `program def`, which
  `agm exec` cannot run), and a module with no items at all check
  successfully with no output.
- Syntax errors, type errors, and errors inside an imported module are
  reported as GNU-style diagnostics on stderr with exit code 1.
- Several files are each checked independently, in order, even when an
  earlier one failed; every failing file's diagnostics are reported.
- -I/--module-path roots and --no-stdlib behave exactly as they do for
  `agm exec`.
- A missing/unreadable file is reported and does not stop the remaining
  files from being checked.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from typer.main import get_command

import agnette.agm.cli as cli
import agnette.agm.commands.check as check_command
from agnette.agm.cli_support.args import CheckArgs
from agnette.core.path import display_path
from agnette.packages.store import global_store
from tests._agl_helpers import count_typechecks

# Building the Typer app's Click command tree costs more than the assertions in
# the parser-contract tests below; it is derived from module-level definitions
# only, so it is built once here instead of on every invocation.
_AGM_COMMAND = get_command(cli.app)


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


def invoke(runner: CliRunner, argv: list[str]) -> Result:
    return runner.invoke(_AGM_COMMAND, argv, prog_name="agm", catch_exceptions=False)


@pytest.fixture()
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Patch ``check.run`` to record its CheckArgs instead of checking."""
    calls: list[object] = []

    def fake_run(args: object, **_: object) -> None:
        calls.append(args)

    monkeypatch.setattr(check_command, "run", fake_run)
    return calls


class TestCheckArgsParsing:
    """Parser-contract tests: verify CLI flags map to CheckArgs fields."""

    def test_check_single_file_argument(
        self, runner: CliRunner, tmp_path: Path, recorded_runs: list[object]
    ) -> None:
        agl_file = tmp_path / "test.agl"
        agl_file.write_text("def value() -> int = 1\n")

        result = invoke(runner, ["check", str(agl_file)])
        assert result.exit_code == 0

        assert len(recorded_runs) == 1
        args = recorded_runs[0]
        assert isinstance(args, CheckArgs)
        assert args.files == [str(agl_file)]

    def test_check_multiple_file_arguments(
        self, runner: CliRunner, tmp_path: Path, recorded_runs: list[object]
    ) -> None:
        first = tmp_path / "a.agl"
        second = tmp_path / "b.agl"
        first.write_text("def value() -> int = 1\n")
        second.write_text("def other() -> int = 2\n")

        result = invoke(runner, ["check", str(first), str(second)])
        assert result.exit_code == 0

        args = recorded_runs[0]
        assert isinstance(args, CheckArgs)
        assert args.files == [str(first), str(second)]

    def test_check_module_path_flag_repeatable(
        self, runner: CliRunner, tmp_path: Path, recorded_runs: list[object]
    ) -> None:
        agl_file = tmp_path / "test.agl"
        agl_file.write_text("def value() -> int = 1\n")
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()

        result = invoke(
            runner,
            ["check", "-I", str(dir_a), "-I", str(dir_b), str(agl_file)],
        )
        assert result.exit_code == 0

        args = recorded_runs[0]
        assert isinstance(args, CheckArgs)
        assert args.module_paths == [str(dir_a), str(dir_b)]

    def test_check_no_stdlib_flag(
        self, runner: CliRunner, tmp_path: Path, recorded_runs: list[object]
    ) -> None:
        agl_file = tmp_path / "test.agl"
        agl_file.write_text("def value() -> int = 1\n")

        result = invoke(runner, ["check", "--no-stdlib", str(agl_file)])
        assert result.exit_code == 0

        args = recorded_runs[0]
        assert isinstance(args, CheckArgs)
        assert args.no_stdlib is True

    def test_check_no_stdlib_defaults_false(
        self, runner: CliRunner, tmp_path: Path, recorded_runs: list[object]
    ) -> None:
        agl_file = tmp_path / "test.agl"
        agl_file.write_text("def value() -> int = 1\n")

        result = invoke(runner, ["check", str(agl_file)])
        assert result.exit_code == 0

        args = recorded_runs[0]
        assert isinstance(args, CheckArgs)
        assert args.no_stdlib is False

    def test_check_missing_file_argument_errors(self, runner: CliRunner) -> None:
        result = invoke(runner, ["check"])

        assert result.exit_code != 0
        assert result.stderr


class TestCheckCommand:
    """Behavior tests: ``check_command.run`` against the real AgL pipeline."""

    def test_clean_program_file_succeeds_silently(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Uses a program with a call site so a regressed call-site printer would fail this."""
        agl_file = tmp_path / "hello.agl"
        agl_file.write_text(
            'let reviewer = AgentCommand("review-runner")\n'
            "program def main() -> unit =\n"
            '  let r = ask("hello", agent = reviewer)\n'
            "  print r\n"
        )

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        # ``check`` never prints a call-site inventory, even though this
        # program has one (the ``ask`` call above).
        assert captured.out == ""
        assert captured.err == ""

    def test_inherit_address_naming_no_command_passes_for_a_loose_source(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A loose source sees no command registry, so only the address syntax is checked."""
        agl_file = tmp_path / "loose.agl"
        agl_file.write_text(
            'program def main(@inherit("nope.limit") limit: int = 1) -> unit = print limit\n'
        )

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_clean_library_module_without_program_def_succeeds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A library module with no `program def` is legal to check."""
        agl_file = tmp_path / "lib.agl"
        agl_file.write_text("def double(n: int) -> int = n * 2\n")

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    @pytest.mark.parametrize("source", ["", "# a placeholder module\n"])
    def test_module_without_items_succeeds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        """A module holding no items at all is legal and checks clean."""
        agl_file = tmp_path / "blank.agl"
        agl_file.write_text(source)

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_undefaulted_required_program_parameter_does_not_report_missing_argument(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``check`` never argument-checks: a required parameter with no default is silent.

        ``check`` statically validates a program without selecting it or binding
        any arguments, so a required ``program def`` parameter with no default
        never reports a missing-argument diagnostic on every save.
        """
        agl_file = tmp_path / "greet.agl"
        agl_file.write_text("program def main(name: text) -> unit =\n  print name\n")

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_bad_resource_path_reports_diagnostic_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A `resource` referencing a nonexistent path is caught during lowering.

        Regression test for the fix above: ``check`` must reach lowering (not
        stop at match compilation) to still catch this, even though it never
        validates a program's arguments.
        """
        agl_file = tmp_path / "res.agl"
        agl_file.write_text(
            'let prompt = resource("missing.md")\nprogram def main() -> unit =\n  print prompt\n'
        )

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "res.agl" in captured.err
        assert "error:" in captured.err

    def test_syntax_error_reports_diagnostic_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "bad.agl"
        agl_file.write_text("def broken( -> int = 1\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "bad.agl" in captured.err
        assert "error:" in captured.err

    @pytest.mark.parametrize(
        ("source", "accepted"),
        [
            ("    def f() -> int =\n        1\n    let b = 1\n", True),
            ("    def f() -> int =\n  1\n", False),
            ("    let a = 1\n  let b = 2\n", False),
            ("    def f() -> int =\n        1\n  let b = 2\n", False),
            ("    let a = 1\nlet b = 2\n    let c = 3\n", False),
        ],
    )
    def test_a_line_less_indented_than_the_base_of_the_source_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, accepted: bool
    ) -> None:
        agl_file = tmp_path / "base.agl"
        agl_file.write_text(source)

        if accepted:
            check_command.run(CheckArgs(files=[str(agl_file)]))
        else:
            with pytest.raises(SystemExit) as exc_info:
                check_command.run(CheckArgs(files=[str(agl_file)]))
            assert exc_info.value.code == 1
            assert "error:" in capsys.readouterr().err

    def test_type_error_reports_diagnostic_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "types.agl"
        agl_file.write_text(
            'def add(a: int, b: int) -> int = a + b\ndef bad() -> int = add(1, "two")\n'
        )

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "types.agl" in captured.err
        assert "error:" in captured.err

    @pytest.mark.parametrize(
        "source",
        [
            'def bad() -> int = "one"\n',
            "enum Color = Red | Green\ndef name(c: Color) -> int = case c of\n  | Red => 1\n",
        ],
        ids=["type-error", "non-exhaustive-match"],
    )
    def test_a_rejected_file_is_type_checked_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        agl_file = tmp_path / "rejected.agl"
        agl_file.write_text(source)
        typechecks = count_typechecks(monkeypatch)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)]))

        assert exc_info.value.code == 1
        assert typechecks() == 1

    def test_undecodable_program_parameter_type_reports_diagnostic_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``program def`` value parameter must decode from a host-supplied argument."""
        agl_file = tmp_path / "types.agl"
        agl_file.write_text("program def main(p: unit) -> unit = ()\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "types.agl" in captured.err
        assert "error:" in captured.err
        assert "unit" in captured.err

    def test_function_param_declarations_are_validated_without_values(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``@param`` ``def`` parameter checks cleanly, or reports its misplaced type."""
        good = tmp_path / "good.agl"
        good.write_text("def f(@param n: int = 1) -> int = n\nprogram def main() -> unit = ()\n")
        bad = tmp_path / "bad.agl"
        bad.write_text(
            "def f(@param n: array[(int) -> int] = []) -> int = 1\n"
            "program def main() -> unit = ()\n"
        )

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(good), str(bad)]))

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "bad.agl" in err
        assert "good.agl" not in err

    @pytest.mark.parametrize(
        "route",
        [
            pytest.param("def refine(@param x: int = 1) -> int = x\n", id="function"),
            pytest.param("scope refine\n  @param let x: int = 1\nend refine\n", id="scope"),
        ],
    )
    def test_import_closure_parameters_sharing_a_spelling_are_rejected(
        self, route: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A declaration route colliding with a module route is static, as for ``agm exec``."""
        lib_dir = tmp_path / "lib"
        (lib_dir / "a").mkdir(parents=True)
        (lib_dir / "a.agl").write_text(route)
        (lib_dir / "a" / "refine.agl").write_text("@param let x: int = 2\n")
        entry = tmp_path / "entry.agl"
        entry.write_text("import a\nimport a/refine\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(entry)], module_paths=[str(lib_dir)]))

        assert exc_info.value.code == 1
        assert capsys.readouterr().err

    def test_parameters_with_distinct_spellings_are_accepted(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lib_dir = tmp_path / "lib"
        (lib_dir / "a").mkdir(parents=True)
        (lib_dir / "a.agl").write_text("def tune(@param x: int = 1) -> int = x\n")
        (lib_dir / "a" / "refine.agl").write_text("@param let x: int = 2\n")
        entry = tmp_path / "entry.agl"
        entry.write_text("import a\nimport a/refine\n")

        check_command.run(CheckArgs(files=[str(entry)], module_paths=[str(lib_dir)]))

        assert capsys.readouterr().err == ""

    def test_error_inside_imported_module_reports_that_modules_path(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "broken.agl").write_text("def f() -> int = undeclared-name\n")
        entry = tmp_path / "entry.agl"
        entry.write_text("import broken::*\ndef g() -> int = f()\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(entry)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "broken.agl" in captured.err

    @pytest.mark.parametrize(
        ("hidden", "pattern", "import_", "changes_verdict"),
        [
            ("g", "g", "import hid::*", False),
            ("g", "hid::g", "import hid", False),
            ("Rec", "Rec", "import hid::*", True),
            ("Rec", "hid::Rec", "import hid", True),
        ],
    )
    def test_hiding_a_name_changes_a_pattern_verdict_only_for_a_constructor(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        hidden: str,
        pattern: str,
        import_: str,
        changes_verdict: bool,
    ) -> None:
        """Hiding a constructor rejects its pattern differently; hiding any other name does not."""
        (tmp_path / "hid.agl").write_text("record Rec\n  a: int\n\ndef g() -> int = 2\n")
        entry = tmp_path / "entry.agl"

        def verdict(hiding: str) -> str:
            entry.write_text(
                f"{import_}{hiding}\n"
                "def h(c: int) -> int =\n"
                f"  case c of\n    | {pattern} => 1\n    | _ => 2\n"
            )
            with pytest.raises(SystemExit) as exc_info:
                check_command.run(CheckArgs(files=[str(entry)]))
            assert exc_info.value.code == 1
            return capsys.readouterr().err

        assert (verdict(f" hiding {hidden}") != verdict("")) is changes_verdict

    def test_an_entry_type_error_is_reported_before_an_imported_modules(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "lib.agl").write_text("record L\n  x: Option\n")
        main = tmp_path / "main.agl"
        main.write_text("import lib::*\nrecord M\n  y: Option\n")

        with pytest.raises(SystemExit):
            check_command.run(CheckArgs(files=[str(main)]))

        assert capsys.readouterr().err.startswith(str(main))

    def test_mixed_results_across_several_files_all_reported_exit_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        clean = tmp_path / "clean.agl"
        clean.write_text("def value() -> int = 1\n")
        bad_syntax = tmp_path / "bad_syntax.agl"
        bad_syntax.write_text("def broken( -> int = 1\n")
        bad_scope = tmp_path / "bad_scope.agl"
        bad_scope.write_text("def bad() -> int = undeclared-name\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(clean), str(bad_syntax), str(bad_scope)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        # Every failing file is checked and reported, not just the first.
        assert "bad_syntax.agl" in captured.err
        assert "bad_scope.agl" in captured.err
        assert "clean.agl" not in captured.err

    def test_module_path_flag_resolves_a_library_in_another_directory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lib_dir = tmp_path / "lib"
        lib_dir.mkdir()
        (lib_dir / "helper.agl").write_text("def answer() -> int = 42\n")
        work = tmp_path / "work"
        work.mkdir()
        entry = work / "entry.agl"
        entry.write_text("import helper::*\ndef g() -> int = answer()\n")

        # Without -I, the library is unreachable: a static module-not-found error.
        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(entry)]))
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert captured.err

        # With -I pointing at the library directory, the entry checks clean.
        check_command.run(CheckArgs(files=[str(entry)], module_paths=[str(lib_dir)]))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_no_stdlib_disables_automatic_std_core_opening(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "opt.agl"
        agl_file.write_text("let x = Some(value = 1)\n")

        # std/prelude is opened automatically by default, so this checks clean.
        check_command.run(CheckArgs(files=[str(agl_file)]))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

        # --no-stdlib disables that automatic opening, so `Some` is undefined.
        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(agl_file)], no_stdlib=True))
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "opt.agl" in captured.err

    def test_missing_file_reports_error_and_still_checks_remaining_files(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        missing = tmp_path / "missing.agl"
        clean = tmp_path / "clean.agl"
        clean.write_text("def value() -> int = 1\n")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(missing), str(clean)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert captured.err
        assert "missing.agl" in captured.err
        # The second, clean file was still checked and produced no diagnostics.
        assert "clean.agl" not in captured.err

    def test_unreadable_file_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # An over-long name fails every access, whatever privileges the runner has.
        unreadable = tmp_path / ("x" * 300 + ".agl")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(unreadable)]))

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert err
        assert "Traceback" not in err

    def test_program_def_is_validated_but_never_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """check never executes a program: an evaluation-time effect never runs."""
        agl_file = tmp_path / "would_print.agl"
        agl_file.write_text('program def main() -> unit =\n  print "should not print"\n')

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""

    def test_dry_run_flag_is_rejected(self, runner: CliRunner, tmp_path: Path) -> None:
        agl_file = tmp_path / "hello.agl"
        agl_file.write_text('program def main() -> unit =\n  print "hi"\n')

        result = invoke(runner, ["check", str(agl_file), "--dry-run"])

        assert result.exit_code == 2

    def test_warning_only_file_exits_0_and_prints_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A TAB-indented line is a genuine warning-severity advisory, not an error."""
        agl_file = tmp_path / "tabby.agl"
        agl_file.write_bytes(b'program def main() -> unit =\n\tprint "hi"\n')

        # A warning-only file does not raise: it exits 0.
        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "tabby.agl" in captured.err
        assert "warning:" in captured.err
        assert captured.err.rstrip().endswith("[tab-indentation]")

    def test_imported_module_tab_warning_names_the_imported_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "tabby.agl").write_bytes(b"def answer() -> int =\n\t42\n")
        main = tmp_path / "main.agl"
        main.write_text("import tabby::*\nprogram def main() -> unit =\n  print answer()\n")

        check_command.run(CheckArgs(files=[str(main)]))

        err = capsys.readouterr().err
        assert err.count("warning:") == 1
        assert "tabby.agl:2:" in err
        assert "main.agl" not in err

    def test_extern_call_inside_program_is_checked_without_execution(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agl_file = tmp_path / "returned_extern.agl"
        agl_file.write_text(
            "extern def choose() -> (int) -> int\n"
            "program def main() -> unit =\n"
            "  let result = choose()(1)\n"
            "  ()\n"
        )
        agl_file.with_suffix(".py").write_text("")

        check_command.run(CheckArgs(files=[str(agl_file)]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_invalid_module_root_configuration_reports_error_and_continues(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Inject the failure at the lower-level ``effective_exec_roots`` (in
        # ``agnette.agm.cli_support.exec_roots``) so ``check.py``'s own call to the
        # ``_or_none`` wrapper exercises the real error-reporting path,
        # instead of the test reimplementing it.
        from agnette.agm.cli_support import exec_roots as exec_roots_module
        from agnette.config.module_roots import StdlibResolutionError

        bad = tmp_path / "bad.agl"
        clean = tmp_path / "clean.agl"
        bad.write_text("def value() -> int = 1\n")
        clean.write_text("def other() -> int = 2\n")

        original = exec_roots_module.effective_exec_roots

        def flaky(
            *,
            entry_path: Path | None,
            module_paths: list[str],
            cwd: Path,
            home: Path,
            proj_dir: Path | None,
        ) -> exec_roots_module.ExecRoots:
            if entry_path == bad:
                raise StdlibResolutionError("corrupt active std package")
            return original(
                entry_path=entry_path,
                module_paths=module_paths,
                cwd=cwd,
                home=home,
                proj_dir=proj_dir,
            )

        monkeypatch.setattr(exec_roots_module, "effective_exec_roots", flaky)

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(bad), str(clean)]))
        assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert captured.err
        # The second, clean file was still checked and produced no diagnostics.
        assert "clean.agl" not in captured.err


def test_check_searches_the_development_std_checkout_holding_the_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    install_store_stdlib: Callable[..., Path],
) -> None:
    """A standard-library module is checked against its own checkout, not the store."""
    home = tmp_path / "agm-home"
    monkeypatch.delenv("AGM_STDLIB", raising=False)
    monkeypatch.setenv("AGM_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    store_root = install_store_stdlib(global_store(home=home, env={"AGM_HOME": str(home)}))
    checkout = tmp_path / "checkout"
    (checkout / "src").mkdir(parents=True)
    (checkout / "package.toml").write_text(
        '[package]\nname = "std"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    entry = checkout / "src" / "agent.agl"
    entry.write_text("def value() -> int = 1\n", encoding="utf-8")

    # The checkout holds no ``std/prelude``, so the check fails against it; the
    # activated store tree — which does — was never searched.
    with pytest.raises(SystemExit):
        check_command.run(CheckArgs(files=[str(entry)]))

    # The entry's own path is stripped first, so the checkout is proven present
    # as a searched root rather than as the name of the file being checked.
    searched = capsys.readouterr().err.replace(display_path(entry.resolve()), "")
    assert display_path(checkout.resolve()) in searched
    assert display_path(store_root.resolve()) not in searched


_CONSTRUCTOR_FORMS = """\
record Point
  x: int
  y: int

record Box[T]
  value: T

enum Shape
  | Circle(r: int)
  | Square(s: int)

enum Opt[T]
  | Nothing
  | Just(v: T)

type PointAlias = Point

type BoxAlias[T] = Box[T]

def point-ctor() -> (int, int) -> Point = Point

def box-ctor() -> (int) -> Box[int] = Box

def circle-ctor() -> (int) -> Shape = Circle

def just-ctor() -> (int) -> Opt[int] = Just

def alias-point() -> PointAlias = PointAlias(x = 1, y = 2)

def alias-box() -> BoxAlias[int] = BoxAlias(value = 2)

def made() -> Shape = Square(s = 3)
"""

_ENUM_ALIAS_AS_VALUE = """\
enum Opt[T]
  | Nothing
  | Just(v: T)

type OptAlias[T] = Opt[T]

def enum-alias() -> int =
  let f = OptAlias
  1
"""


class TestPackageOwnedEntry:
    """A checked file that a package owns is compiled under its module identity."""

    _REPO_STDLIB = Path(__file__).resolve().parents[1] / "packages" / "stdlib"

    def _isolated_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point the AgM home and cwd at *tmp_path*, away from the developer's own."""
        home = tmp_path / "agm-home"
        home.mkdir()
        monkeypatch.setenv("AGM_HOME", str(home))
        monkeypatch.chdir(tmp_path)

    def _development_package(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> Path:
        """Lay out an empty development package *name* and isolate the AgM home."""
        self._isolated_home(tmp_path, monkeypatch)
        root = tmp_path / name
        (root / "src").mkdir(parents=True)
        (root / "package.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "1.0.0"\n', encoding="utf-8"
        )
        return root

    def test_mutually_importing_package_modules_check_from_either_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Neither file is anonymous, so each may import the other back."""
        root = self._development_package(tmp_path, monkeypatch, "duo")
        first = root / "src" / "a.agl"
        second = root / "src" / "b.agl"
        first.write_text(
            "import duo/b\ndef fa() -> int = duo/b::fb()\n",
            encoding="utf-8",
        )
        second.write_text(
            "import duo/a\ndef fb() -> int = 2\ndef gb() -> int = duo/a::fa()\n",
            encoding="utf-8",
        )

        check_command.run(CheckArgs(files=[str(first), str(second)], no_stdlib=True))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_wildcard_import_reaches_the_package_owned_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A named entry is an ordinary member of its package's module tree."""
        root = self._development_package(tmp_path, monkeypatch, "duo")
        first = root / "src" / "a.agl"
        second = root / "src" / "b.agl"
        first.write_text("import duo/b\ndef fa() -> int = 1\n", encoding="utf-8")
        second.write_text("import duo/*\ndef gb() -> int = duo/a::fa()\n", encoding="utf-8")

        check_command.run(CheckArgs(files=[str(first)], no_stdlib=True))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_standard_library_module_checked_directly_accepts_its_builtins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``builtin var`` is a standard-library privilege the entry must keep."""
        self._isolated_home(tmp_path, monkeypatch)

        check_command.run(CheckArgs(files=[str(self._REPO_STDLIB / "src" / "config.agl")]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_standard_library_prelude_checks_without_importing_itself(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._isolated_home(tmp_path, monkeypatch)

        check_command.run(CheckArgs(files=[str(self._REPO_STDLIB / "src" / "prelude.agl")]))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_builtin_var_outside_the_standard_library_is_still_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._development_package(tmp_path, monkeypatch, "mine")
        module = root / "src" / "settings.agl"
        module.write_text("builtin var log: bool = false\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(module)], no_stdlib=True))

        assert exc_info.value.code == 1
        assert capsys.readouterr().err

    def test_package_owned_module_may_declare_a_builtin_named_function(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A named module's members live in its own qualified namespace, so a
        built-in spelling is free there whether the file is the checked entry
        or one of its library imports."""
        root = self._development_package(tmp_path, monkeypatch, "kit")
        owner = root / "src" / "files.agl"
        user = root / "src" / "user.agl"
        owner.write_text("def copy(n: int) -> int = n\n", encoding="utf-8")
        user.write_text(
            "import kit/files\ndef twice(n: int) -> int = kit/files::copy(n)\n",
            encoding="utf-8",
        )

        check_command.run(CheckArgs(files=[str(owner)], no_stdlib=True))

        assert capsys.readouterr().err == ""

        check_command.run(CheckArgs(files=[str(user)], no_stdlib=True))

        assert capsys.readouterr().err == ""

    def test_loose_entry_file_may_not_declare_a_builtin_named_function(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A file no package owns has only a bare namespace to declare into."""
        home = tmp_path / "agm-home"
        home.mkdir()
        monkeypatch.setenv("AGM_HOME", str(home))
        monkeypatch.chdir(tmp_path)
        loose = tmp_path / "loose.agl"
        loose.write_text("def copy(n: int) -> int = n\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            check_command.run(CheckArgs(files=[str(loose)], no_stdlib=True))

        assert exc_info.value.code == 1
        assert capsys.readouterr().err

    def _check_ok(self, path: Path, capsys: pytest.CaptureFixture[str]) -> bool:
        """Return whether checking *path* alone reported no error."""
        try:
            check_command.run(CheckArgs(files=[str(path)], no_stdlib=True))
        except SystemExit:
            return False
        finally:
            capsys.readouterr()
        return True

    @pytest.mark.parametrize(
        "source, accepted", [(_CONSTRUCTOR_FORMS, True), (_ENUM_ALIAS_AS_VALUE, False)]
    )
    def test_own_constructors_read_alike_as_entry_and_as_import(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        source: str,
        accepted: bool,
    ) -> None:
        """A package module's own constructors resolve against its own name.

        Record and enum constructors, bare and generic, as values and as call
        callees, are accepted or rejected identically whether the host named
        the file or an import reached it.
        """
        root = self._development_package(tmp_path, monkeypatch, "kit")
        owner = root / "src" / "forms.agl"
        owner.write_text(source, encoding="utf-8")
        consumer = root / "src" / "user.agl"
        consumer.write_text("import kit/forms\n", encoding="utf-8")

        assert self._check_ok(owner, capsys) is accepted
        assert self._check_ok(consumer, capsys) is accepted


def test_a_cli_root_that_is_no_directory_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agl_file = tmp_path / "lib.agl"
    agl_file.write_text("def double(n: int) -> int = n * 2\n")
    root = tmp_path / "lbi"

    with pytest.raises(SystemExit) as exc_info:
        check_command.run(CheckArgs(files=[str(agl_file)], module_paths=[str(root)]))

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert str(root) in err
    assert "-I" in err


_OVERLAP_LIBRARY = """\
trait Conv[A, B]
  def conv(x: A, y: B) -> text

record Source

instance[B] Conv[Source, B]
  def conv(x, y) = "from source"
"""
_OVERLAPPING_PROGRAM = """\
import kit::*
record Target

instance[A] Conv[A, Target]
  def conv(x, y) = "to target"

program def main() -> unit = ()
"""


def test_an_overlap_with_a_library_checked_earlier_still_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "kit.agl").write_text(_OVERLAP_LIBRARY)
    (tmp_path / "first.agl").write_text("import kit\nprogram def main() -> unit = ()\n")
    (tmp_path / "main.agl").write_text(_OVERLAPPING_PROGRAM)

    def report(*names: str) -> str:
        with pytest.raises(SystemExit):
            check_command.run(CheckArgs(files=[str(tmp_path / name) for name in names]))
        return capsys.readouterr().err

    alone = report("main.agl")
    assert "kit.agl:6:" in alone
    assert report("first.agl", "main.agl") == alone
