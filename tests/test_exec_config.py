"""Tests for exec configuration loading."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl.runtime.engine_config import EngineSettings
from agnette.agl.semantics.values import BoolValue
from agnette.agm.cli_support.engine_seeds import (
    engine_seed_values,
    resolve_timeout,
    trace_decision,
)
from agnette.agm.cli_support.exec_args import ExecArgs
from agnette.agm.commands import exec_program as exec_engine
from agnette.config.general import (
    ConfigKeyError,
    exec_options_from_merged,
    load_general_config,
)
from agnette.core.log import TraceDecision
from agnette.core.path import display_path
from tests._agm_helpers import invoke_agm
from tests._engine_settings import resolve_every_setting
from tests._exec_helpers import use_home, write_home_config
from tests._package_helpers import exec_args, write_installed_package


class TestExecConfigFromConfigFiles:
    """The ``[exec]`` section as every exec host reads it: layers, then the resolver."""

    def _settings(self, home: Path, cwd: Path, proj_dir: Path | None = None) -> EngineSettings:
        config = load_general_config(home=home, proj_dir=proj_dir, cwd=cwd)
        settings, diagnostics, usage = resolve_every_setting(config, {})
        assert diagnostics == usage == ()
        return settings

    @staticmethod
    def _timeout(settings: EngineSettings) -> float | None:
        return resolve_timeout(engine_seed_values(settings))

    def test_load_defaults_when_no_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        assert self._settings(home, tmp_path) == EngineSettings({}, {})
        merged = load_general_config(home=home, proj_dir=None, cwd=tmp_path).merged
        assert exec_options_from_merged(merged).echo is False

    def test_exec_settings_load_from_toml(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        config = home / ".agm" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[exec]\nstrict-json = true\ntimeout = "30m"\n')
        settings = self._settings(home, tmp_path)
        assert settings.values["strict-json"] == BoolValue(True)
        assert self._timeout(settings) == pytest.approx(1800.0)

    def test_agent_output_echo_loads_from_toml(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        config = home / ".agm" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[exec]\necho = true\n")

        merged = load_general_config(home=home, proj_dir=None, cwd=tmp_path).merged
        assert exec_options_from_merged(merged).echo is True

    def test_project_config_overrides_home(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text("[exec]\ntimeout = 3\n")
        proj_dir = tmp_path / "proj"
        (proj_dir / "config").mkdir(parents=True)
        (proj_dir / "config" / "config.toml").write_text("[exec]\ntimeout = 7\n")
        assert self._timeout(self._settings(home, tmp_path, proj_dir)) == pytest.approx(7.0)

    def test_a_nested_exec_sub_table_supplies_nothing(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        config = home / ".agm" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[exec]\ntimeout = 3\n\n[exec.myflow]\ntimeout = 7\n")
        assert self._timeout(self._settings(home, tmp_path)) == pytest.approx(3.0)

    def test_numeric_timeout(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        config = home / ".agm" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[exec]\ntimeout = 60\n")
        assert self._timeout(self._settings(home, tmp_path)) == pytest.approx(60.0)

    def test_trace_settings_loaded_from_config(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        config = home / ".agm" / "config.toml"
        config.parent.mkdir(parents=True)
        trace_path = tmp_path / "trace.jsonl"
        config.write_text(f"[exec]\ntrace = true\ntrace-file = {str(trace_path)!r}\n")
        decision = trace_decision(self._settings(home, tmp_path))
        assert decision == TraceDecision(enabled=True, explicit_path=str(trace_path))

    def test_escaped_trace_file_reference_is_not_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NAME", "expanded")
        home = tmp_path / "home"
        config_dir = home / ".agm"
        literal_dir = config_dir / "$NAME"
        literal_dir.mkdir(parents=True)
        (literal_dir / "base.jsonl").touch()
        (config_dir / "config.toml").write_text('[exec]\ntrace-file = "\\\\$NAME/base.jsonl"\n')

        decision = trace_decision(self._settings(home, tmp_path))

        assert decision.explicit_path == str(literal_dir / "base.jsonl")


class TestExecConfigOptions:
    def test_valid_options_are_read(self) -> None:
        options = exec_options_from_merged({"exec": {"max-call-depth": 7, "echo": True}})
        assert (options.max_call_depth, options.echo) == (7, True)
        assert exec_options_from_merged({}) == exec_options_from_merged({"exec": {}})

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("max-call-depth", 0),
            ("max-call-depth", -3),
            ("max-call-depth", True),
            ("max-call-depth", "64"),
            ("echo", "yes"),
            ("echo", 1),
        ],
    )
    def test_an_invalid_option_is_an_error_naming_its_key(self, key: str, value: object) -> None:
        with pytest.raises(ConfigKeyError) as raised:
            exec_options_from_merged({"exec": {key: value}})
        assert raised.value.key == ("exec", key)

    def test_an_invalid_option_exits_1_before_anything_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[exec]\nmax-call-depth = "deep"\n')
        program = tmp_path / "prog.agl"
        program.write_text('program def main() -> unit =\n  print("ran")\n')
        use_home(monkeypatch, home, tmp_path)

        with pytest.raises(SystemExit) as raised:
            exec_engine.run(ExecArgs(file=str(program), argument_tokens=["--no-trace"]))

        captured = capsys.readouterr()
        assert raised.value.code == 1
        assert "exec.max-call-depth" in captured.err
        assert captured.out == ""

    @pytest.mark.parametrize(
        ("configured", "option", "exit_code"),
        [(8, None, 2), (64, None, 0), (8, "64", 0), (64, "8", 2)],
    )
    def test_the_call_depth_option_overrides_the_configured_limit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        configured: int,
        option: str | None,
        exit_code: int,
    ) -> None:
        write_home_config(tmp_path, monkeypatch, f"[exec]\nmax-call-depth = {configured}\n")
        program = tmp_path / "prog.agl"
        program.write_text(
            "def countdown(n: int) -> int = if n <= 0 => 0 else => countdown(n - 1)\n\n"
            "program def main() -> unit = print(countdown(20))\n",
            encoding="utf-8",
        )
        options = [] if option is None else ["--max-call-depth", option]

        result = invoke_agm("exec", *options, "--no-trace", str(program))

        assert result.exit_code == exit_code, result.output
        assert ("RecursionError" in result.stderr) is (exit_code == 2)

    @pytest.mark.parametrize(
        ("toml", "key"),
        [
            ('[exec]\nmax-call-depth = "deep"\n', "exec.max-call-depth"),
            ("[exec]\necho = 1\n", "exec.echo"),
            ("agent = 1\n", "agent"),
            ("[agent.bogus]\n", "agent.bogus"),
            ("[agent.pi]\neffort = 1\n", "agent.pi.effort"),
            ("[agent.pi]\nbogus = 'x'\n", "agent.pi.bogus"),
            ("[agent.claude.m]\nx = {}\n", "agent.claude.m.x"),
            ('[agent.pi]\nsandbox = "Bogus"\n', "agent.pi.sandbox"),
        ],
    )
    def test_an_invalid_setting_names_its_key_and_the_file_setting_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        toml: str,
        key: str,
    ) -> None:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text("[exec]\necho = false\n")
        cwd = tmp_path / "cwd"
        (cwd / ".agm").mkdir(parents=True)
        defining = cwd / ".agm" / "config.toml"
        defining.write_text(toml)
        program = tmp_path / "prog.agl"
        program.write_text('program def main() -> unit =\n  print("ran")\n')
        use_home(monkeypatch, home, cwd)

        with pytest.raises(SystemExit) as raised:
            exec_engine.run(ExecArgs(file=str(program), argument_tokens=["--no-trace"]))

        err = capsys.readouterr().err
        assert raised.value.code == 1
        assert err.count("\n") == 1
        assert key in err
        assert f" {display_path(defining)}: " in err
        assert str(home) not in err


class TestModuleParameterConfigRoutes:
    """Module parameter config routes feed the ordinary exec host."""

    def _program(self, tmp_path: Path) -> tuple[Path, Path]:
        modules = tmp_path / "modules"
        module = modules / "A" / "logging.agl"
        module.parent.mkdir(parents=True)
        module.write_text(
            "@param let verbose: bool = false\n"
            "scope debug\n"
            "  @param let trace: bool = false\n"
            "end debug\n",
            encoding="utf-8",
        )
        source = tmp_path / "main.agl"
        source.write_text(
            "import A/logging\n"
            "program def main() -> unit =\n"
            "  print A/logging::verbose\n"
            "  print A/logging::debug::trace\n",
            encoding="utf-8",
        )
        return source, modules

    def _configure_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, project: bool = False
    ) -> tuple[Path, Path | None]:
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        proj_dir = tmp_path / "project" if project else None
        if proj_dir is not None:
            (proj_dir / "config").mkdir(parents=True)
            monkeypatch.setenv("PROJ_DIR", str(proj_dir))
        use_home(monkeypatch, home, tmp_path)
        return home, proj_dir

    def _run(self, source: Path, modules: Path) -> None:
        exec_engine.run(
            replace(
                # The module parameter `trace` shadows the bare engine flag.
                ExecArgs(file=str(source), argument_tokens=["--no-std.config.trace"]),
                module_paths=[str(modules)],
            )
        )

    @pytest.mark.parametrize(
        "table",
        ["[A.logging.debug]", '["A/logging".debug]'],
    )
    def test_scope_region_config_routes_accept_dotted_and_anchor_spellings(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        table: str,
    ) -> None:
        source, modules = self._program(tmp_path)
        home, _ = self._configure_context(tmp_path, monkeypatch)
        (home / ".agm" / "config.toml").write_text(f"{table}\ntrace = true\n")

        self._run(source, modules)

        assert capsys.readouterr().out == "false\ntrue\n"

    def test_program_table_overrides_module_route_across_config_layers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source, modules = self._program(tmp_path)
        home, project = self._configure_context(tmp_path, monkeypatch, project=True)
        assert project is not None
        (home / ".agm" / "config.toml").write_text("[A.logging]\nverbose = false\n")
        (project / "config" / "config.toml").write_text("[main.main]\nverbose = true\n")

        self._run(source, modules)

        assert capsys.readouterr().out == "true\nfalse\n"

    def test_program_table_accepts_a_qualified_module_parameter_leaf(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source, modules = self._program(tmp_path)
        home, _ = self._configure_context(tmp_path, monkeypatch)
        (home / ".agm" / "config.toml").write_text(
            '[main.main]\n"A.logging.verbose" = true\n"A.logging.debug.trace" = true\n'
        )

        self._run(source, modules)

        assert capsys.readouterr().out == "true\ntrue\n"

    def test_undeclared_keys_are_reported_for_module_and_program_routes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source, modules = self._program(tmp_path)
        home, _ = self._configure_context(tmp_path, monkeypatch)
        (home / ".agm" / "config.toml").write_text(
            "[A.logging]\nunknown-module = true\n\n"
            "[main.main]\nunknown-program = true\nmax-iters = 1\n"
        )

        self._run(source, modules)

        err = capsys.readouterr().err
        assert "unknown-module" in err
        assert "unknown-program" in err
        assert "max-iters" in err


class TestPackageEntryConfigRoute:
    """Every spelling of one package program reads the same config table.

    A program that belongs to a package is addressed by its package-qualified
    module route, so its configuration lives under that route whether it was
    reached by file path, by installed reference, or as a registered command.
    """

    _SOURCE = 'program def main(level: text = "unset") -> unit = print level\n'

    def _install(self, tmp_path: Path) -> tuple[Path, Path]:
        """Install a one-module ``tools`` package and configure its program argument."""
        home = tmp_path / "home"
        module = write_installed_package(home, "tools", source=self._SOURCE)
        (home / ".agm" / "config.toml").write_text('[tools.main.main]\nlevel = "prod"\n')
        return home, module

    def test_store_package_file_path_reads_the_qualified_table(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, module = self._install(tmp_path)
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(module)))

        assert capsys.readouterr().out == "prod\n"

    def test_installed_reference_reads_the_qualified_table(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, _module = self._install(tmp_path)
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run_registered("tools/main::main", args=exec_args())

        assert capsys.readouterr().out == "prod\n"

    def _install_registered(self, tmp_path: Path, table: str) -> tuple[Path, Path]:
        """Install a ``tools`` package registering ``agm dv review``, with *table* config."""
        home = tmp_path / "home"
        module = write_installed_package(
            home, "tools", source=self._SOURCE, commands={"dv review": "tools/main::main"}
        )
        (home / ".agm" / "config.toml").write_text(table)
        return home, module

    def test_registered_command_path_addresses_the_program(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``agm dv review`` reads the ``[dv.review]`` table its registration names."""
        home, _module = self._install_registered(tmp_path, '[dv.review]\nlevel = "cmd"\n')
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run_registered(
            "tools/main::main", args=exec_args(), package="tools", command_path="dv review"
        )

        assert capsys.readouterr().out == "cmd\n"

    def test_command_path_table_addresses_the_program_by_any_spelling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The command table addresses the program, not one way of reaching it."""
        home, module = self._install_registered(tmp_path, '[dv.review]\nlevel = "cmd"\n')
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(module)))
        exec_engine.run_registered("tools/main::main", args=exec_args())

        assert capsys.readouterr().out == "cmd\ncmd\n"

    def test_rejects_a_command_table_conflicting_with_the_module_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, module = self._install_registered(
            tmp_path, '[dv.review]\nlevel = "cmd"\n\n[tools.main.main]\nlevel = "route"\n'
        )
        use_home(monkeypatch, home, tmp_path)

        with pytest.raises(SystemExit):
            exec_engine.run(ExecArgs(file=str(module)))

    def test_command_table_key_is_not_reported_as_undeclared(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, module = self._install_registered(tmp_path, '[dv.review]\nlevel = "cmd"\n')
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(module)))

        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("invocation", ["file", "reference", "command"])
    def test_command_table_overlapping_its_module_accepts_an_agent_argument(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        invocation: str,
    ) -> None:
        home = tmp_path / "home"
        source = (
            '@command("devel review")\n'
            'program def review-main(agent: Agent = AgentCommand("noop")) -> unit =\n'
            "  print (case agent of\n"
            "    | AgentClaude(model, _) => model\n"
            '    | _ => "other")\n'
        )
        reference = "devel/review::review-main"
        module = write_installed_package(
            home,
            "devel",
            source=source,
            module_path="review",
            commands={"devel review": reference},
        )
        (home / ".agm" / "config.toml").write_text('[devel.review]\nagent = "claude/opus"\n')
        use_home(monkeypatch, home, tmp_path)

        if invocation == "file":
            exec_engine.run(replace(exec_args(), file=str(module)))
        else:
            exec_engine.run_registered(
                reference,
                args=exec_args(),
                package="devel" if invocation == "command" else None,
                command_path="devel review" if invocation == "command" else None,
            )

        captured = capsys.readouterr()
        assert captured.out == "opus\n"
        assert captured.err == ""

    def _install_dual_route_package(self, tmp_path: Path, table: str) -> tuple[Path, str]:
        """Install ``devel`` with ``agm devel review`` and a ``devel/review`` module parameter.

        The ``[devel.review]`` table is both the command's program route and the
        module's declaration route, and both declare an ``agent``.
        """
        home = tmp_path / "home"
        reference = "devel/main::review-main"
        module = write_installed_package(
            home,
            "devel",
            source=(
                "import devel/review\n"
                'program def review-main(agent: text = "arg") -> unit =\n'
                "  print agent\n"
                "  print devel/review::agent\n"
            ),
            commands={"devel review": reference},
        )
        (module.parent / "review.agl").write_text(
            '@param let agent: text = "mod"\n', encoding="utf-8"
        )
        (home / ".agm" / "config.toml").write_text(table)
        return home, reference

    def test_rejects_a_command_table_leaf_feeding_an_argument_and_a_module_parameter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, reference = self._install_dual_route_package(
            tmp_path, '[devel.review]\nagent = "x"\n'
        )
        use_home(monkeypatch, home, tmp_path)

        with pytest.raises(SystemExit):
            exec_engine.run_registered(
                reference, args=exec_args(), package="devel", command_path="devel review"
            )

    def test_a_leaf_addressing_one_parameter_still_applies(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, reference = self._install_dual_route_package(
            tmp_path, '[review]\nagent = "mod-route"\n\n[devel.other]\nagent = "x"\n'
        )
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run_registered(
            reference, args=exec_args(), package="devel", command_path="devel review"
        )

        assert capsys.readouterr().out == "arg\nmod-route\n"

    def test_the_argument_stays_configurable_through_its_module_suffix_table(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, reference = self._install_dual_route_package(
            tmp_path, '[main.review-main]\nagent = "arg-route"\n'
        )
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run_registered(
            reference, args=exec_args(), package="devel", command_path="devel review"
        )

        assert capsys.readouterr().out == "arg-route\nmod\n"

    def test_undeclared_command_table_key_is_reported(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home, module = self._install_registered(tmp_path, "[dv.review]\nbogus = 1\n")
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(module)))

        assert "bogus" in capsys.readouterr().err

    def test_loose_file_outside_a_package_keeps_its_stem_route(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A file that no selected package owns is still addressed by its stem."""
        home = tmp_path / "home"
        (home / ".agm").mkdir(parents=True)
        (home / ".agm" / "config.toml").write_text('[loose.main]\nlevel = "stem"\n')
        loose = tmp_path / "loose.agl"
        loose.write_text(self._SOURCE, encoding="utf-8")
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(loose)))

        assert capsys.readouterr().out == "stem\n"

    def test_loose_file_named_as_a_command_group_leaves_the_group_table_alone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``[dv]`` holds defaults of ``agm dv review``; it is also ``dv.agl``'s stem table."""
        home, _module = self._install_registered(tmp_path, '[dv]\nlevel = "group"\n')
        loose = tmp_path / "dv.agl"
        loose.write_text(self._SOURCE, encoding="utf-8")
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(loose)))

        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("unset\n", "")

    def test_package_entry_program_parameter_keeps_its_bare_cli_spelling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A package-owned entry's parameters are still spelled as the program's own.

        The entry module carries its package identity internally; that must not
        leak into the selected program's CLI surface.
        """
        home, module = self._install(tmp_path)
        use_home(monkeypatch, home, tmp_path)

        exec_engine.run(ExecArgs(file=str(module), argument_tokens=["--level", "bare"]))
        assert capsys.readouterr().out == "bare\n"


def _two_kinds_of_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, source: str, config: str
) -> Path:
    """Write *source* as the ``tools/main`` package module or a loose ``main.agl``.

    *config* is the config file, ``{module}`` standing for the file's table prefix.
    """
    home = tmp_path / "home"
    if kind == "package":
        entry = write_installed_package(home, "tools", source=source)
        module = "tools.main"
    else:
        (home / ".agm").mkdir(parents=True)
        entry = tmp_path / "main.agl"
        entry.write_text(source, encoding="utf-8")
        module = "main"
    (home / ".agm" / "config.toml").write_text(config.format(module=module))
    use_home(monkeypatch, home, tmp_path)
    return entry


@pytest.mark.parametrize("kind", ["package", "loose"])
def test_a_key_in_the_scope_table_enclosing_a_program_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    entry = _two_kinds_of_entry(
        tmp_path,
        monkeypatch,
        kind,
        "scope s\n\n  program def p(level: int = 0) -> unit = print level\nend s\n",
        "[{module}.s]\nstray = 1\n\n[{module}.s.p]\nlevel = 7\n",
    )

    exec_engine.run(ExecArgs(file=str(entry)))

    captured = capsys.readouterr()
    assert captured.out == "7\n"
    assert "'stray'" in captured.err
    assert "'level'" not in captured.err


class TestSiblingProgramTable:
    """Another program's table is validated as that program reads it, whichever one runs."""

    _SOURCE = (
        "@param let own: int = 1\n"
        "@param let quiet: bool = false\n"
        "program def main() -> unit = print 0\n"
        'program def other(@arg-pos depth: int = 1, mode: text = "m") -> unit = print own\n'
    )
    # Valid for `other`: an engine setting by either spelling, an argument, a module
    # parameter it reaches and one it does not. Not valid: the last two keys.
    _KEYS = (
        'timeout = "5m"\n"std.config.trace" = false\nmode = "x"\nown = 3\nquiet = true\n'
        "depth = 2\nstray = 1\n"
    )

    @pytest.mark.parametrize("kind", ["package", "loose"])
    def test_its_keys_warn_alike_for_the_sibling_and_for_the_program_itself(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kind: str,
    ) -> None:
        entry = _two_kinds_of_entry(
            tmp_path, monkeypatch, kind, self._SOURCE, f"[{{module}}.other]\n{self._KEYS}"
        )

        exec_engine.run(ExecArgs(file=str(entry), program="other"))
        own = capsys.readouterr()
        exec_engine.run(ExecArgs(file=str(entry), program="main"))
        sibling = capsys.readouterr()

        assert (own.out, sibling.out) == ("3\n", "0\n")
        assert sibling.err == own.err
        assert "'stray'" in own.err
        assert "'depth'" in own.err
        for valid in ("timeout", "trace", "mode", "own", "quiet"):
            assert f"config key '{valid}'" not in own.err
