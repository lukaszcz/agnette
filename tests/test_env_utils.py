"""Tests for environment and installation helpers."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from agnette.core.env import (
    agm_installation_prefix,
    is_safe_shell_env_assignment_name,
    is_shell_identifier,
    load_config_dotenv_files,
    load_dotenv_file,
    load_dotenv_files,
    source_env_files,
)


def test_dotenv_interpolation_uses_accumulated_config_layers(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace = tmp_path / "workspace"
    project.mkdir()
    workspace.mkdir()
    (project / ".env").write_text("BASE=${SEED}/project\n")
    (project / ".env.local").write_text("LOCAL=${BASE}/local\n")
    (workspace / ".env").write_text("WORKSPACE=${LOCAL}/workspace\n")
    (workspace / ".env.local").write_text("RESULT=${WORKSPACE}/result\n")

    result = load_config_dotenv_files([project, workspace], env={"SEED": "/seed"})

    assert result["RESULT"] == "/seed/project/local/workspace/result"


def test_dotenv_interpolation_uses_only_supplied_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGM_TEST_BASE", "/ambient")
    monkeypatch.setenv("AGM_TEST_AMBIENT_ONLY", "ambient")
    dotenv = tmp_path / ".env"
    dotenv.write_text("RESULT=${AGM_TEST_BASE}/child\nABSENT=${AGM_TEST_AMBIENT_ONLY:-fallback}\n")
    supplied_env = {"AGM_TEST_BASE": "/explicit"}
    ambient_before = dict(os.environ)

    result = load_dotenv_files([dotenv], env=supplied_env)

    assert result == {
        "AGM_TEST_BASE": "/explicit",
        "RESULT": "/explicit/child",
        "ABSENT": "fallback",
    }
    assert supplied_env == {"AGM_TEST_BASE": "/explicit"}
    assert dict(os.environ) == ambient_before


def test_dotenv_interpolation_respects_assignment_order(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "BASE=first\nBEFORE=${BASE}\nBASE=${BASE}/second\nAFTER=${BASE}\n"
        "UNSET\nEMPTY=${UNSET:-fallback}\nMISSING=${AGM_TEST_NOT_DEFINED:-fallback}\n"
    )

    result = load_dotenv_files([dotenv], env={})

    assert result == {
        "BASE": "first/second",
        "BEFORE": "first",
        "AFTER": "first/second",
        "UNSET": "",
        "EMPTY": "",
        "MISSING": "fallback",
    }


def test_dotenv_interpolation_defaults_to_ambient_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGM_TEST_BASE", "/ambient")
    dotenv = tmp_path / ".env"
    dotenv.write_text("RESULT=${AGM_TEST_BASE}/child\n")

    assert load_dotenv_file(dotenv) == {"RESULT": "/ambient/child"}


def test_dotenv_invalid_statement_is_warned_about_by_file_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: blank lines before the statement were counted as its line."""
    dotenv = tmp_path / "settings.env"
    dotenv.write_text("# comment\nFIRST=1\n\n\nnot a statement\nLAST=2\n")

    assert load_dotenv_file(dotenv, {}) == {"FIRST": "1", "LAST": "2"}
    err = capsys.readouterr().err
    assert err.startswith("warning: ")
    assert "settings.env:5:" in err
    assert err.count("\n") == 1


def test_dotenv_file_that_is_not_utf8_is_one_error_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: a non-UTF-8 dotenv file ended in a UnicodeDecodeError traceback."""
    dotenv = tmp_path / "settings.env"
    dotenv.write_bytes(b"VALUE=\xff\n")

    with pytest.raises(SystemExit) as exc_info:
        load_dotenv_file(dotenv, {})

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ")
    assert "settings.env" in err
    assert err.count("\n") == 1


def test_dotenv_interpolation_prefers_the_given_environment_over_the_ambient_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit environment is the only one a dotenv reference resolves against."""
    monkeypatch.setenv("AGM_TEST_BASE", "/ambient")
    dotenv = tmp_path / ".env"
    dotenv.write_text("RESULT=${AGM_TEST_BASE}/child\n")

    assert load_dotenv_file(dotenv, {"AGM_TEST_BASE": "/given"}) == {"RESULT": "/given/child"}


def test_agm_installation_prefix_uses_running_executable_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    agm_executable = prefix / "bin" / "agm"
    agm_executable.parent.mkdir(parents=True)
    agm_executable.write_text("", encoding="utf-8")

    monkeypatch.setattr("agnette.core.env.sys.argv", [str(agm_executable), "config", "env"])

    assert agm_installation_prefix() == prefix


def test_agm_installation_prefix_uses_symlink_location_without_resolving_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    tool_executable = tmp_path / "uv-tools" / "agm"
    tool_executable.parent.mkdir(parents=True)
    tool_executable.write_text("", encoding="utf-8")
    agm_executable = prefix / "bin" / "agm"
    agm_executable.parent.mkdir(parents=True)
    agm_executable.symlink_to(tool_executable)
    monkeypatch.setattr("agnette.core.env.sys.argv", [str(agm_executable)])

    assert agm_installation_prefix() == prefix


def test_agm_installation_prefix_ignores_a_different_agm_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A development build reports its own prefix, never an installed one on PATH."""

    venv_prefix = tmp_path / "worktree" / ".venv"
    venv_executable = venv_prefix / "bin" / "agm"
    venv_executable.parent.mkdir(parents=True)
    venv_executable.write_text("", encoding="utf-8")
    installed_executable = tmp_path / "installed" / "bin" / "agm"
    installed_executable.parent.mkdir(parents=True)
    installed_executable.write_text("", encoding="utf-8")

    monkeypatch.setattr("agnette.core.env.sys.argv", [str(venv_executable)])
    monkeypatch.setattr(shutil, "which", lambda _name, **_kwargs: str(installed_executable))

    assert agm_installation_prefix() == venv_prefix


def test_agm_installation_prefix_returns_none_without_an_executable_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agnette.core.env.sys.argv", [""])

    assert agm_installation_prefix() is None


def test_agm_installation_prefix_returns_none_for_a_script_outside_a_bin_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A script run from a source tree has no installation prefix at all.

    Treating its grandparent as a prefix would invent a runtime tree — and an
    AgM home — beside an arbitrary directory.
    """
    script = tmp_path / "repo" / "tools" / "install_agm_config.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")

    monkeypatch.setattr("agnette.core.env.sys.argv", [str(script)])

    assert agm_installation_prefix() is None


def test_agm_installation_prefix_returns_none_for_an_executable_beside_its_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "prefix" / "agm"
    executable.parent.mkdir(parents=True)
    executable.write_text("", encoding="utf-8")

    monkeypatch.setattr("agnette.core.env.sys.argv", [str(executable)])

    assert agm_installation_prefix() is None


def test_agm_installation_prefix_accepts_a_relative_bin_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``bin`` check reads the invocation path, however it was spelled."""
    prefix = tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "agm").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr("agnette.core.env.sys.argv", ["prefix/bin/agm"])

    assert agm_installation_prefix() == prefix


def test_is_shell_identifier_accepts_shell_variable_names() -> None:
    assert is_shell_identifier("NAME")
    assert is_shell_identifier("_NAME_2")


def test_is_shell_identifier_rejects_non_assignable_names() -> None:
    assert not is_shell_identifier("BAD-NAME")
    assert not is_shell_identifier("1_BAD")
    assert not is_shell_identifier("")


def test_is_safe_shell_env_assignment_name_rejects_shell_managed_and_invalid_names() -> None:
    assert not is_safe_shell_env_assignment_name("PWD")
    assert not is_safe_shell_env_assignment_name("BAD-NAME")
    assert is_safe_shell_env_assignment_name("PROJECT_ENV")


def test_source_env_files_lets_a_later_file_override_an_earlier_one(tmp_path: Path) -> None:
    """Files are sourced in the order given, so the last assignment wins."""
    first = tmp_path / "first.sh"
    first.write_text("export AGM_TEST_ORDER=first\nexport AGM_TEST_ONLY_FIRST=yes\n")
    second = tmp_path / "second.sh"
    second.write_text("export AGM_TEST_ORDER=second\n")

    forwards = source_env_files([first, second], env={})
    backwards = source_env_files([second, first], env={})

    assert forwards["AGM_TEST_ORDER"] == "second"
    assert forwards["AGM_TEST_ONLY_FIRST"] == "yes"
    assert backwards["AGM_TEST_ORDER"] == "first"


def test_source_env_files_shares_shell_state_between_files(tmp_path: Path) -> None:
    """A single shell sources every file, so a later file sees earlier shell variables."""
    first = tmp_path / "first.sh"
    first.write_text("AGM_TEST_SHELL_LOCAL=shared\n")
    second = tmp_path / "second.sh"
    second.write_text('export AGM_TEST_DERIVED="$AGM_TEST_SHELL_LOCAL"\n')

    result = source_env_files([first, second], env={})

    assert result["AGM_TEST_DERIVED"] == "shared"


def test_source_env_files_skips_a_missing_file_between_existing_ones(tmp_path: Path) -> None:
    first = tmp_path / "first.sh"
    first.write_text("export AGM_TEST_FIRST=1\nexport AGM_TEST_ORDER=first\n")
    last = tmp_path / "last.sh"
    last.write_text("export AGM_TEST_LAST=1\nexport AGM_TEST_ORDER=last\n")

    result = source_env_files([first, tmp_path / "absent.sh", last], env={})

    assert result["AGM_TEST_FIRST"] == "1"
    assert result["AGM_TEST_LAST"] == "1"
    assert result["AGM_TEST_ORDER"] == "last"


class TestSourceEnvFiles:
    def test_exits_on_nonzero_returncode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failing file is named even when it printed nothing itself."""
        env_file = tmp_path / "bad.sh"
        env_file.write_text("exit 42\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            source_env_files([env_file])
        assert exc_info.value.code == 42
        assert str(env_file) in capsys.readouterr().err

    def test_bash_diagnostics_precede_the_error_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("echo from-the-script >&2\nfalse\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            source_env_files([env_file], env={})
        lines = capsys.readouterr().err.splitlines()
        assert lines[0] == "from-the-script"
        assert str(env_file) in lines[-1]

    def test_an_absent_bash_is_reported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("export A=1\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc_info:
            source_env_files([env_file], env={"PATH": str(tmp_path)})
        assert exc_info.value.code == 1
        assert capsys.readouterr().err.startswith("error: ")

    def test_ignores_stdout_from_sourced_files(self, tmp_path: Path) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text(
            f'printf "%s\\n" "{tmp_path}"\nexport VALUE=from-env\n',
            encoding="utf-8",
        )

        result = source_env_files([env_file], env={})

        assert result["VALUE"] == "from-env"
        assert all(str(tmp_path) not in key for key in result)
        assert str(tmp_path) not in result.values()

    def test_a_failing_files_output_is_a_diagnostic_on_stderr(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env_file = tmp_path / "env.sh"
        env_file.write_text("echo printed-out\nfalse\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            source_env_files([env_file], env={})
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.splitlines()[0] == "printed-out"
