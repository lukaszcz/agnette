"""Completion of arguments to sandboxed commands."""

from pathlib import Path

from tests._completion_helpers import shell_answers


def test_exec_completes_file_and_handles_missing_program(tmp_path: Path) -> None:
    answers = shell_answers(
        tmp_path,
        [(["exec"], "pro"), (["exec", "missing.agl"], "anything")],
        files={"program.agl": ""},
    )
    assert answers == [["program.agl"], []]


def test_run_completes_paths_after_command(tmp_path: Path) -> None:
    answers = shell_answers(tmp_path, [(["run", "echo"], "arg")], files={"argument.txt": ""})
    assert answers == [["argument.txt"]]
