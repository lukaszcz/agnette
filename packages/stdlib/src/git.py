"""Git completion host boundary."""

from pathlib import Path

from agl import array

from agnette.core.process import run_capture_result

__all__ = ["ref_names"]


def ref_names(repo: str, args: list[str]) -> object:
    """List valid UTF-8 ref names without inventing replacements for invalid bytes."""
    result = run_capture_result(["git", *args], cwd=Path(repo))
    if result.returncode != 0:
        return array([])
    names = ["HEAD"]
    for line in result.stdout.data.split(b"\n"):
        if line:
            try:
                names.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                continue
    return array(names)
