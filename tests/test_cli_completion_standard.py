"""Shell completion of values of the standard ``path``, ``git::ref`` and ``duration`` types."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests._completion_helpers import complete_branch, shell_answers
from tests._git_helpers import clone_local_remote, git_run, init_repo


def _program(type_: str, default: str, *, prelude: str = "") -> str:
    """A program whose ``--branch`` and positional slot take a value of *type_*."""
    return f"""\
{prelude}program def main(@arg-named branch: {type_} = {default}) -> unit = ()
"""


_PATH = _program("path", '"x"')
_REF = _program("ref", '"HEAD"', prelude="import std/git::ref\n")
_DURATION = _program("duration", "1", prelude="import std/time::duration\n")

_TREE = {
    "src/api/routes.py": "",
    "src/app.py": "",
    "src/.env": "",
    "home/notes/a.txt": "",
}


@pytest.mark.parametrize(
    ("incomplete", "expected"),
    [
        ("src/a", ["src/api/", "src/app.py"]),
        ("src/api/", ["src/api/routes.py"]),
        ("src/", ["src/api/", "src/app.py"]),
        ("src/.", ["src/.env"]),
        ("~/", ["~/notes/"]),
        ("~/notes/", ["~/notes/a.txt"]),
        ("missing/a", []),
    ],
)
def test_a_path_completes_filesystem_entries(
    tmp_path: Path, incomplete: str, expected: list[str]
) -> None:
    assert complete_branch(tmp_path, _PATH, incomplete, files=_TREE) == expected


@pytest.mark.parametrize(
    ("type_", "default", "prelude"),
    [
        pytest.param("Option[path]", "None", "", id="option"),
        pytest.param("Optional[path]", "Default", "", id="optional"),
        pytest.param("Source", '"x"', "type Source = path\n", id="alias"),
    ],
)
def test_types_made_of_path_complete_alike(
    tmp_path: Path, type_: str, default: str, prelude: str
) -> None:
    source = _program(type_, default, prelude=prelude)

    assert complete_branch(tmp_path, source, "src/ap", files=_TREE) == ["src/api/", "src/app.py"]


def test_engine_settings_beside_a_program_complete_paths_and_durations(tmp_path: Path) -> None:
    slot = ["exec", "prog.agl"]

    found = shell_answers(
        tmp_path,
        [([*slot, "--trace-file"], "src/ap"), ([*slot, "--timeout"], "5")],
        files={"prog.agl": _PATH, **_TREE},
    )

    assert found == [["src/api/", "src/app.py"], ["5s", "5m", "5h"]]


@pytest.mark.parametrize(
    ("incomplete", "expected"),
    [
        ("5", ["5s", "5m", "5h"]),
        ("1.5", ["1.5s", "1.5m", "1.5h"]),
        ("5m", ["5m"]),
        ("", []),
        ("soon", []),
    ],
)
def test_a_duration_completes_units_after_a_number(
    tmp_path: Path, incomplete: str, expected: list[str]
) -> None:
    assert complete_branch(tmp_path, _DURATION, incomplete) == expected


def test_an_optional_duration_completes_alike(tmp_path: Path) -> None:
    source = _program("Option[duration]", "None", prelude="import std/time::duration\n")

    assert complete_branch(tmp_path, source, "2") == ["2s", "2m", "2h"]


def _repository_with_every_ref(tmp_path: Path) -> Path:
    """A clone, so with ``origin/HEAD``, having a branch and a tag of one name."""
    env = dict(os.environ)
    _, repo = clone_local_remote(tmp_path, env, branches=["topic"])
    for args in (["branch", "local"], ["branch", "v1"], ["tag", "v1"], ["tag", "-am", "x", "v2"]):
        git_run(repo, args, env)
    return repo


_REFS = ["HEAD", "local", "main", "heads/v1", "origin/main", "origin/topic", "tags/v1", "v2"]


def test_a_ref_completes_head_branches_and_tags(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)

    assert complete_branch(repo, _REF) == _REFS


def test_an_optional_ref_completes_alike(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)
    source = _program("Option[ref]", "None", prelude="import std/git::ref\n")

    assert complete_branch(repo, source, "origin/") == ["origin/main", "origin/topic"]


def test_an_empty_repository_has_only_head(tmp_path: Path) -> None:
    git_run(tmp_path, ["init", "-q"], dict(os.environ))

    assert complete_branch(tmp_path, _REF) == ["HEAD"]


def test_there_are_no_refs_outside_a_repository(tmp_path: Path) -> None:
    assert complete_branch(tmp_path, _REF) == []


def test_there_are_no_refs_without_git(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo", dict(os.environ))
    (tmp_path / "bin").mkdir()

    assert complete_branch(repo, _REF, environment={"PATH": str(tmp_path / "bin")}) == []
