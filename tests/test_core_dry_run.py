"""Tests for agnette.core.dry_run."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

import agnette.core.dry_run as dry_run


class TestFormatCommand:
    def test_simple_command(self) -> None:
        assert dry_run.format_command(["git", "status"]) == "git status"

    def test_quotes_parts_with_spaces(self) -> None:
        result = dry_run.format_command(["echo", "hello world"])
        assert result == "echo 'hello world'"

    def test_quotes_parts_with_special_chars(self) -> None:
        result = dry_run.format_command(["sh", "-c", "echo $VAR"])
        assert result == "sh -c 'echo $VAR'"

    def test_single_element(self) -> None:
        assert dry_run.format_command(["ls"]) == "ls"

    def test_empty_list(self) -> None:
        assert dry_run.format_command([]) == ""


class TestFormatCommandWithCwd:
    def test_no_cwd_returns_plain_command(self) -> None:
        result = dry_run.format_command_with_cwd(["git", "pull"])
        assert result == "git pull"

    def test_with_cwd_wraps_in_cd(self, tmp_path: Path) -> None:
        result = dry_run.format_command_with_cwd(["make"], cwd=tmp_path)
        assert result == f"(cd {tmp_path} && make)"

    def test_with_cwd_path_containing_spaces_is_shell_quoted(self, tmp_path: Path) -> None:
        # Use a fixed path with a known space so the assertion is deterministic.
        spaced = Path("/tmp/my project/src")
        result = dry_run.format_command_with_cwd(["make"], cwd=spaced)
        quoted = shlex.quote(str(spaced))
        assert result == f"(cd {quoted} && make)"

    def test_with_cwd_none_is_same_as_omitting_cwd(self) -> None:
        cmd = ["cargo", "build"]
        assert dry_run.format_command_with_cwd(cmd, cwd=None) == dry_run.format_command(cmd)


class TestPrintFunctions:
    def test_print_command_no_cwd(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run.print_command(["git", "fetch"])
        captured = capsys.readouterr()
        assert captured.out == "dry-run: git fetch\n"

    def test_print_command_with_cwd(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        dry_run.print_command(["make"], cwd=tmp_path)
        captured = capsys.readouterr()
        assert captured.out == f"dry-run: (cd {tmp_path} && make)\n"

    def test_print_operation(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run.print_operation("mkdir", "/some/path")
        captured = capsys.readouterr()
        assert captured.out == "dry-run: agm mkdir /some/path\n"

    def test_print_configuration(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run.print_configuration("worktree")
        captured = capsys.readouterr()
        assert captured.out == "dry-run: worktree configuration\n"

    def test_print_detail(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run.print_detail("branch", "main")
        captured = capsys.readouterr()
        assert captured.out == "dry-run:   branch: main\n"

    def test_print_labeled_command_no_cwd(self, capsys: pytest.CaptureFixture[str]) -> None:
        dry_run.print_labeled_command("setup", ["uv", "sync"])
        captured = capsys.readouterr()
        assert captured.out == "dry-run: command [setup]: uv sync\n"

    def test_print_labeled_command_with_cwd(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        dry_run.print_labeled_command("build", ["make"], cwd=tmp_path)
        captured = capsys.readouterr()
        assert captured.out == f"dry-run: command [build]: (cd {tmp_path} && make)\n"

    def test_print_status_marks_a_dry_runs_line_as_planned(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run.print_status("Fetching repo")
        dry_run.set_enabled(True)
        dry_run.print_status("Fetching repo")
        assert capsys.readouterr().out == "Fetching repo\ndry-run: Fetching repo\n"

    def test_print_result_reports_a_real_run_as_done(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run.print_result("removed it", "would remove it")
        assert capsys.readouterr().out == "removed it\n"

    def test_print_result_never_claims_a_dry_run_did_anything(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_run.set_enabled(True)
        dry_run.print_result("removed it")
        dry_run.print_result("removed it", "would remove it")
        assert capsys.readouterr().out == "dry-run: would remove it\n"
