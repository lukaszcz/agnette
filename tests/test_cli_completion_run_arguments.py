"""Completion of arguments to sandboxed commands."""

from pathlib import Path

from tests._completion_helpers import shell_answers


def test_run_completes_paths_after_command(tmp_path: Path) -> None:
    answers = shell_answers(tmp_path, [(["run", "echo"], "arg")], files={"argument.txt": ""})
    assert answers == [["argument.txt"]]
