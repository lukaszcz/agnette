"""Tests for general config and sandbox utility helpers."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

import agnette.vcs.git as git_helpers
from agnette.agl.runtime.arguments import option_none_raw
from agnette.config.general import (
    ConfigFileError,
    ConfigKeyError,
    load_merged_config,
    load_run_config,
    save_repl_setting,
)
from agnette.config.module_roots import load_module_roots
from agnette.config.sandbox.srt import sandbox_settings_candidates
from agnette.core.origin import OriginKind, ValueOrigin
from tests._git_helpers import add_linked_worktree, init_repo


def test_load_run_config_merges_global_and_local_sections(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".agm").mkdir()
    (home / ".agm" / "config.toml").write_text(
        "\n".join(
            [
                "[run]",
                'memory = "20G"',
                'swap = "1G"',
                "pty = false",
                "",
                "[run.echo]",
                'alias = "printf"',
                'memory = "10G"',
                'swap = "2G"',
                "pty = true",
                "",
                "[run.keep]",
                'alias = "cat"',
                "",
            ]
        )
    )

    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        "\n".join(
            [
                "[run.echo]",
                'alias = "cat"',
                'memory = "5G"',
                'swap = "512M"',
                "",
                "[run.local]",
                'alias = "sed"',
                "",
            ]
        )
    )

    config = load_run_config(home=home, proj_dir=project, cwd=tmp_path / "work")

    assert config.alias_for("echo") == "cat"
    assert config.alias_for("keep") == "cat"
    assert config.alias_for("local") == "sed"
    assert config.alias_for("missing") is None
    assert config.memory_limit_for("echo") == "5G"
    assert config.memory_limit_for("keep") == "20G"
    assert config.memory_limit_for("local") == "20G"
    assert config.memory_limit_for("missing") == "20G"
    assert config.swap_limit_for("echo") == "512M"
    assert config.swap_limit_for("keep") == "1G"
    assert config.swap_limit_for("local") == "1G"
    assert config.swap_limit_for("missing") == "1G"
    assert config.pty_for("echo") is True
    assert config.pty_for("keep") is False
    assert config.pty_for("missing") is False


def test_load_run_config_treats_empty_text_settings_as_absent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text(
        '[run]\nmemory = ""\nswap = ""\n[run.echo]\nalias = ""\nmemory = ""\n',
        encoding="utf-8",
    )

    config = load_run_config(home=home, proj_dir=None, cwd=tmp_path / "work")

    assert config.alias_for("echo") is None
    assert config.memory_limit_for("echo") is None
    assert config.swap_limit_for("echo") is None


def test_load_run_config_enables_pty_by_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    config = load_run_config(home=home, proj_dir=None, cwd=tmp_path / "work")

    assert config.pty_for("anything") is True


def test_load_run_config_prefers_dot_agm_config_after_project_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')

    work = tmp_path / "work"
    (work / ".agm").mkdir(parents=True)
    (work / ".agm" / "config.toml").write_text('[run.echo]\nalias = "cat"\n')

    config = load_run_config(home=home, proj_dir=project, cwd=work)

    assert config.alias_for("echo") == "cat"


def test_load_run_config_prefers_home_over_install_prefix(
    tmp_path: Path, installed_agm_prefix: Callable[[Path], None]
) -> None:
    prefix = tmp_path / "prefix"
    (prefix / ".agm").mkdir(parents=True)
    (prefix / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')

    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "cat"\n')

    installed_agm_prefix(prefix)

    config = load_run_config(home=home, proj_dir=None, cwd=tmp_path / "work")

    assert config.alias_for("echo") == "cat"


def test_load_run_config_falls_back_to_home_when_install_prefix_is_missing(
    tmp_path: Path, installed_agm_prefix: Callable[[Path], None]
) -> None:
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text('[run.echo]\nalias = "printf"\n')

    installed_agm_prefix(tmp_path / "prefix")

    config = load_run_config(home=home, proj_dir=None, cwd=tmp_path / "work")

    assert config.alias_for("echo") == "printf"


def test_load_run_config_prefers_dot_agm_memory_after_project_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(
        '[run]\nmemory = "10G"\nswap = "2G"\n[run.echo]\nmemory = "5G"\nswap = "1G"\n'
    )

    work = tmp_path / "work"
    (work / ".agm").mkdir(parents=True)
    (work / ".agm" / "config.toml").write_text('[run.echo]\nmemory = "2G"\nswap = "256M"\n')

    config = load_run_config(home=home, proj_dir=project, cwd=work)

    assert config.memory_limit_for("echo") == "2G"
    assert config.memory_limit_for("other") == "10G"
    assert config.swap_limit_for("echo") == "256M"
    assert config.swap_limit_for("other") == "2G"


# --- The workspace config layer ---


def _memory_config(directory: Path, **limits: str) -> None:
    """Write ``[run.<command>] memory`` *limits* to the config file of *directory*."""
    directory.mkdir(parents=True, exist_ok=True)
    tables = (f'[run.{command}]\nmemory = "{limit}"\n' for command, limit in limits.items())
    (directory / "config.toml").write_text("".join(tables), encoding="utf-8")


def _workspace_project(tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path]:
    """Return a project and its ``feat/x`` workspace, both configured."""
    project = tmp_path / "project"
    repo = init_repo(project / "repo", env)
    workspace = add_linked_worktree(
        repo, project / "worktrees" / "feat" / "x", env, branch="feat/x"
    )
    _memory_config(project / "config", a="1G", b="1G", c="1G")
    _memory_config(project / "config" / "worktrees" / "feat" / "x", b="2G", c="2G")
    return project, workspace


def test_workspace_config_layers_between_the_project_and_the_invocation_directory(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    monkeypatch.setenv("REPO_DIR", str(workspace))
    cwd = tmp_path / "work"
    _memory_config(cwd / ".agm", c="3G")

    config = load_run_config(home=tmp_path / "home", proj_dir=project, cwd=cwd)

    assert [config.memory_limit_for(command) for command in "abc"] == ["1G", "2G", "3G"]


def test_each_config_layer_gives_its_values_the_directory_of_its_file(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agnette.agl.runtime.engine_config import engine_setting_params, split_engine_values
    from agnette.config.general import load_general_config
    from agnette.host_params.config import resolve_declaration_route_values

    project, workspace = _workspace_project(tmp_path, env)
    monkeypatch.setenv("REPO_DIR", str(workspace))
    home = tmp_path / "home"
    layers = {
        "trace-file": home / ".agm",
        "timeout": project / "config",
        "strict-json": project / "config" / "worktrees" / "feat" / "x",
    }
    settings = {"trace-file": '"t.log"', "timeout": '"1s"', "strict-json": "true"}
    for name, config_dir in layers.items():
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text(f"[exec]\n{name} = {settings[name]}\n")

    config = load_general_config(home=home, proj_dir=project, cwd=workspace, env=env)
    values = resolve_declaration_route_values(config, engine_setting_params())

    assert {key[2]: item.origin for key, item in split_engine_values(values)[1].items()} == {
        name: ValueOrigin(None, OriginKind.CONFIG, config_dir)
        for name, config_dir in layers.items()
    }


def test_workspace_config_applies_only_in_its_workspace(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project, _workspace = _workspace_project(tmp_path, env)

    config = load_run_config(home=tmp_path / "home", proj_dir=project, cwd=project / "repo")

    assert config.memory_limit_for("b") == "1G"


def test_workspace_config_follows_repo_dir(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    monkeypatch.setenv("REPO_DIR", str(workspace))

    config = load_run_config(home=tmp_path / "home", proj_dir=project, cwd=project / "repo")

    assert config.memory_limit_for("b") == "2G"


def test_repeated_config_reads_resolve_the_workspace_once(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    run_capture = git_helpers.run_capture
    calls: list[list[str]] = []

    def counting(
        cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        calls.append(cmd)
        return run_capture(cmd, cwd=cwd, env=env)

    monkeypatch.setattr(git_helpers, "run_capture", counting)

    def limit() -> str | None:
        config = load_run_config(home=tmp_path / "home", proj_dir=project, cwd=workspace)
        return config.memory_limit_for("b")

    assert limit() == "2G"
    assert calls
    calls.clear()
    assert limit() == "2G"
    assert calls == []


def test_workspace_config_is_omitted_without_an_invocation_directory(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    monkeypatch.setenv("REPO_DIR", str(workspace))

    merged = load_merged_config(home=tmp_path / "home", proj_dir=project, cwd=None)

    assert merged == {"run": {command: {"memory": "1G"} for command in "abc"}}


def test_an_invalid_workspace_setting_names_the_workspace_file(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    config_file = project / "config" / "worktrees" / "feat" / "x" / "config.toml"
    config_file.write_text("[run]\nmemory = 3\n", encoding="utf-8")

    with pytest.raises(ConfigKeyError) as caught:
        load_run_config(home=tmp_path / "home", proj_dir=project, cwd=workspace)

    assert caught.value.file == config_file


def test_a_workspace_without_commits_uses_its_config(tmp_path: Path, env: dict[str, str]) -> None:
    project, workspace = _workspace_project(tmp_path, env)
    subprocess.run(["git", "switch", "-q", "--orphan", "new"], cwd=workspace, env=env, check=True)
    _memory_config(project / "config" / "worktrees" / "new", b="4G")

    config = load_run_config(home=tmp_path / "home", proj_dir=project, cwd=workspace)

    assert config.memory_limit_for("b") == "4G"


# --- Path resolution and env var expansion in config file paths ---


def test_sandbox_settings_candidates_fall_back_to_alias_command(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".agm" / "sandbox").mkdir(parents=True)
    (home / ".agm" / "sandbox" / "printf.json").write_text("{}")

    project = tmp_path / "project"
    (project / "config" / "sandbox").mkdir(parents=True)
    (project / "config" / "sandbox" / "default.json").write_text("{}")

    work = tmp_path / "work"
    (work / ".sandbox").mkdir(parents=True)
    (work / ".sandbox" / "default.json").write_text("{}")

    candidates = sandbox_settings_candidates(
        cwd=work,
        home=home,
        proj_dir=project,
        command_name="echo",
        alias_command_name="printf",
    )

    assert candidates == [
        home / ".agm" / "sandbox" / "printf.json",
        project / "config" / "sandbox" / "default.json",
        work / ".sandbox" / "default.json",
    ]


def _exec_values(home: Path, cwd: Path) -> dict[str, object]:
    """Resolve the ``[exec]`` engine settings of the config under *home* by name."""
    from agnette.agl.runtime.arguments import OptionSome
    from agnette.agl.runtime.engine_config import engine_setting_params, split_engine_values
    from agnette.config.general import load_general_config
    from agnette.host_params.config import resolve_declaration_route_values

    config = load_general_config(home=home, proj_dir=None, cwd=cwd)
    values = resolve_declaration_route_values(config, engine_setting_params())
    raw = {key[2]: item.value for key, item in split_engine_values(values)[1].items()}
    return {
        name: value.value if isinstance(value, OptionSome) else value for name, value in raw.items()
    }


def test_an_escaped_reference_in_a_config_path_stays_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROMPT_DIR", "expanded")
    home = tmp_path / "home"
    config_dir = home / ".agm"
    config_dir.mkdir(parents=True)
    (config_dir / "$PROMPT_DIR").mkdir()
    (config_dir / "$PROMPT_DIR" / "prompt.md").write_text("prompt")
    (config_dir / "config.toml").write_text(
        'version = 1\n[exec]\ntrace-file = "\\\\$PROMPT_DIR/prompt.md"\n'
        '[program]\ntrace-file = "program.log"\n',
        encoding="utf-8",
    )

    merged = load_merged_config(home=home, proj_dir=None, cwd=tmp_path)

    exec_values = _exec_values(home, tmp_path)
    assert exec_values["trace-file"] == str(config_dir / "$PROMPT_DIR" / "prompt.md")
    assert merged["program"]["trace-file"] == "program.log"


def test_config_strings_expand_defined_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROJ_DIR", "/proj")
    monkeypatch.delenv("UNDEFINED_DIR", raising=False)
    config_dir = tmp_path / ".agm"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[review.main]\n"
        'file = "$PROJ_DIR/notes/plans/*.md"\n'
        'files = ["${PROJ_DIR}/a", { b = "$PROJ_DIR/b" }]\n'
        'missing = "$UNDEFINED_DIR/a"\n'
        "literal = '\\$PROJ_DIR'\n"
        "count = 3\n",
        encoding="utf-8",
    )

    merged = load_merged_config(home=tmp_path / "home", proj_dir=None, cwd=tmp_path)

    assert merged["review"] == {
        "main": {
            "file": "/proj/notes/plans/*.md",
            "files": ["/proj/a", {"b": "/proj/b"}],
            "missing": "$UNDEFINED_DIR/a",
            "literal": "$PROJ_DIR",
            "count": 3,
        }
    }


def test_config_expansion_uses_the_given_environment(tmp_path: Path) -> None:
    config_dir = tmp_path / ".agm"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[a]\nb = "$GIVEN_VALUE"\n', encoding="utf-8")

    merged = load_merged_config(
        home=tmp_path / "home", proj_dir=None, cwd=tmp_path, env={"GIVEN_VALUE": "given"}
    )

    assert merged["a"] == {"b": "given"}


def test_every_path_valued_engine_key_anchors_when_read_from_the_exec_section(
    tmp_path: Path,
) -> None:
    """The declaration route anchors the catalog's path keys; program tables anchor once typed."""
    from agnette.config.engine_keys import ENGINE_KEYS, EngineKeyKind

    path_keys = [spec.name for spec in ENGINE_KEYS if spec.kind is EngineKeyKind.OPTION_PATH]

    home = tmp_path / "home"
    config_dir = home / ".agm"
    config_dir.mkdir(parents=True)
    lines: list[str] = []
    for section in ("exec", "program"):
        lines.append(f"[{section}]")
        lines.extend(f'{key} = "{section}-{key}.log"' for key in path_keys)
    (config_dir / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    merged = load_merged_config(home=home, proj_dir=None, cwd=tmp_path)

    exec_values = _exec_values(home, tmp_path)
    for key in path_keys:
        assert exec_values[key] == str(tmp_path / f"exec-{key}.log")
        assert merged["program"][key] == f"program-{key}.log"


def test_a_blank_path_value_is_not_anchored(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text('[exec]\ntrace-file = "  "\n', encoding="utf-8")

    assert _exec_values(home, tmp_path)["trace-file"] == option_none_raw()


@pytest.mark.parametrize(
    ("home_entry", "project_entry", "expected"),
    [
        ('workflow = "claude"\n', '[workflow]\ncommand = "codex"\n', {"command": "codex"}),
        ('[workflow]\ncommand = "codex"\n', 'workflow = "claude"\n', "claude"),
    ],
    ids=["scalar-to-table", "table-to-scalar"],
)
def test_a_later_layer_replaces_a_key_whose_kind_changed(
    tmp_path: Path, home_entry: str, project_entry: str, expected: object
) -> None:
    """Layers merge table into table; any other shape change is a plain override."""
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text(f"version = 1\n{home_entry}", encoding="utf-8")

    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.toml").write_text(project_entry, encoding="utf-8")

    merged = load_merged_config(home=home, proj_dir=project, cwd=tmp_path)

    assert merged["workflow"] == expected


def test_percent_holes_in_config_paths_are_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_SUBDIR", "logs")
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text(
        '[exec]\ntrace-file = "/%{LOG_SUBDIR}/agm.log"\n[modules]\nroots = ["%{LOG_SUBDIR}"]\n',
        encoding="utf-8",
    )

    assert _exec_values(home, tmp_path)["trace-file"] == "/%{LOG_SUBDIR}/agm.log"
    roots = load_module_roots(home=home, proj_dir=None, cwd=tmp_path)
    assert [raw for raw, _ in roots.extra] == ["%{LOG_SUBDIR}"]


def test_a_path_keeps_a_reference_to_an_undefined_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGM_TEST_UNSET_DIR", raising=False)
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text(
        '[exec]\ntrace-file = "$AGM_TEST_UNSET_DIR/agm.log"\n', encoding="utf-8"
    )

    assert _exec_values(home, tmp_path)["trace-file"] == str(
        tmp_path / "$AGM_TEST_UNSET_DIR" / "agm.log"
    )


def test_exec_trace_file_expands_tilde_and_environment_variables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_dir = tmp_path / "user-home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("LOG_SUBDIR", "logs")

    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text('[exec]\ntrace-file = "~/$LOG_SUBDIR/agm.log"\n')

    cwd = tmp_path / "work"
    cwd.mkdir()

    assert _exec_values(home, cwd)["trace-file"] == str(home_dir / "logs" / "agm.log")


def test_config_loads_from_a_removed_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "home" / ".agm"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[run]\nmemory = "8G"\n', encoding="utf-8")
    removed = tmp_path / "removed"
    removed.mkdir()
    monkeypatch.chdir(removed)
    removed.rmdir()

    config = load_run_config(home=tmp_path / "home", proj_dir=None, cwd=removed)

    assert config.memory.default == "8G"


class TestConfigFileErrors:
    """A config file that cannot be loaded or saved is reported naming the file."""

    def _config(self, tmp_path: Path, content: bytes) -> Path:
        config = tmp_path / ".agm" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(content)
        return config

    @pytest.mark.parametrize("content", [b"[exec\n", b"\xff\xfe", b"x = 1e99999999999999999999\n"])
    def test_a_malformed_file_names_itself(self, tmp_path: Path, content: bytes) -> None:
        config = self._config(tmp_path, content)

        with pytest.raises(ConfigFileError, match="config.toml") as raised:
            load_merged_config(home=tmp_path, proj_dir=None, cwd=None)
        with pytest.raises(ConfigFileError):
            load_module_roots(home=tmp_path, proj_dir=None, cwd=tmp_path / "elsewhere")

        assert str(config) in str(raised.value)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable files")
    def test_an_unreadable_file_names_itself(self, tmp_path: Path) -> None:
        config = self._config(tmp_path, b"")
        config.chmod(0)

        with pytest.raises(ConfigFileError) as raised:
            load_merged_config(home=tmp_path, proj_dir=None, cwd=None)

        assert str(config) in str(raised.value)

    def test_a_setting_that_cannot_be_written_names_the_file(self, tmp_path: Path) -> None:
        # The AgM home is a file, so its config.toml can be neither read nor created.
        home = tmp_path / "home"
        home.mkdir()
        (home / ".agm").write_text("", encoding="utf-8")

        with pytest.raises(ConfigFileError) as raised:
            save_repl_setting("theme", "dark", home=home)

        assert str(home / ".agm" / "config.toml") in str(raised.value)

    def test_a_setting_under_a_non_table_repl_key_is_a_config_file_error(
        self, tmp_path: Path
    ) -> None:
        # The REPL reports a ConfigFileError and keeps running; any other error ends it.
        config = self._config(tmp_path, b'repl = "x"\n')

        with pytest.raises(ConfigFileError) as raised:
            save_repl_setting("echo", True, home=tmp_path)

        assert str(config) in str(raised.value)
        assert config.read_bytes() == b'repl = "x"\n'


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ("[run]\nmemory = 4096\n", ("run", "memory")),
        ("[run]\nswap = true\n", ("run", "swap")),
        ('[run]\npty = "yes"\n', ("run", "pty")),
        ("[run.echo]\nalias = 1\n", ("run", "echo", "alias")),
        ('[run.echo]\npty = "no"\n', ("run", "echo", "pty")),
        ("run = 1\n", ("run",)),
        ("[run]\nbogus = 1\n", ("run", "bogus")),
        ('[run]\nalias = "x"\n', ("run", "alias")),
        ("[run.echo]\nbogus = 1\n", ("run", "echo", "bogus")),
    ],
)
def test_load_run_config_rejects_a_wrong_typed_or_unknown_key_naming_its_file(
    tmp_path: Path, toml: str, key: tuple[str, ...]
) -> None:
    home = tmp_path / "home"
    (home / ".agm").mkdir(parents=True)
    (home / ".agm" / "config.toml").write_text('[run]\nmemory = "1G"\n')
    work = tmp_path / "work"
    (work / ".agm").mkdir(parents=True)
    (work / ".agm" / "config.toml").write_text(toml)

    with pytest.raises(ConfigKeyError) as raised:
        load_run_config(home=home, proj_dir=None, cwd=work)

    assert raised.value.key == key
    assert raised.value.file == work / ".agm" / "config.toml"
