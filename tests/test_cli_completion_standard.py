"""Shell completion of values of the standard ``path``, ``git::ref`` and ``duration`` types."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from agnette.packages.layout import MODULE_TREE_DIRNAME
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


def test_ref_completion_preserves_tag_named_at(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)
    env = dict(os.environ)
    git_run(repo, ["tag", "@"], env)
    git_run(repo, ["commit", "--allow-empty", "-qm", "new head"], env)

    candidates = complete_branch(repo, _REF)
    assert "refs/tags/@" in candidates
    assert "@" not in candidates
    tag = subprocess.check_output(["git", "rev-parse", "refs/tags/@"], cwd=repo, env=env)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env)
    assert tag != head


def test_ref_completion_preserves_hash_named_tag(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)
    env = dict(os.environ)
    first = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    git_run(repo, ["commit", "--allow-empty", "-qm", "second"], env)
    git_run(repo, ["tag", first], env)

    candidates = complete_branch(repo, _REF)
    assert f"refs/tags/{first}" in candidates
    assert first not in candidates
    assert (
        subprocess.check_output(
            ["git", "rev-parse", f"refs/tags/{first}^{{commit}}"], cwd=repo, text=True
        ).strip()
        != first
    )


@pytest.mark.skipif(os.name == "nt", reason="non-UTF-8 ref names require POSIX byte arguments")
def test_ref_completion_omits_invalid_utf8_without_losing_valid_refs(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)
    subprocess.run(
        [b"git", b"-C", os.fsencode(repo), b"update-ref", b"refs/heads/bad-\xff", b"HEAD"],
        check=True,
    )
    git_run(repo, ["branch", "valid-\ufffd"], dict(os.environ))
    git_run(repo, ["pack-refs", "--all"], dict(os.environ))

    assert complete_branch(repo, _REF) == [*_REFS[:4], "valid-\ufffd", *_REFS[4:]]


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


_RAISING = 'raise RuntimeError("cannot be imported")\n'
_EXTERN = "extern def f() -> int\n"
_UNMET = (
    '[package]\nname = "lib"\nversion = "1.0.0"\n'
    '[python]\ndependencies = ["agnette-test-absent-distribution>=1"]\n'
)


@pytest.mark.parametrize(
    ("program", "files"),
    [
        pytest.param("prog.agl", {"prog.agl": _EXTERN + _PATH, "prog.py": _RAISING}, id="own"),
        pytest.param(
            "prog.agl",
            {
                "prog.agl": "import helper\n" + _PATH,
                "helper.agl": _EXTERN,
                "helper.py": _RAISING,
            },
            id="imported",
        ),
        pytest.param(
            f"lib/{MODULE_TREE_DIRNAME}/prog.agl",
            {
                "lib/package.toml": _UNMET,
                f"lib/{MODULE_TREE_DIRNAME}/prog.agl": _EXTERN + _PATH,
                f"lib/{MODULE_TREE_DIRNAME}/prog.py": "def f() -> int:\n    return 1\n",
            },
            id="unmet-requirement",
        ),
    ],
)
def test_companions_the_instance_cannot_reach_do_not_matter(
    tmp_path: Path, program: str, files: dict[str, str]
) -> None:
    found = shell_answers(
        tmp_path,
        [(["exec", program, "--branch"], "src/ap")],
        files={**_TREE, **files},
    )

    assert found == [["src/api/", "src/app.py"]]


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "prog.agl": """\
record Branch
  name: text

extern def known() -> array[text]

instance Complete[Branch]
  def completions(prefix) = known()

program def main(@arg-named branch: Branch = Branch("x")) -> unit = ()
""",
                "prog.py": "from agl import array\n\ndef known():\n    return array(['main'])\n",
            },
            id="of-the-program",
        ),
        pytest.param(
            {
                "prog.agl": "import branch::Branch\n"
                + _EXTERN
                + 'program def main(@arg-named branch: Branch = Branch("x")) -> unit = ()\n',
                "prog.py": _RAISING,
                "branch.agl": """\
import names::known

record Branch
  name: text

instance Complete[Branch]
  def completions(prefix) = known()
""",
                "names.agl": "extern def known() -> array[text]\n",
                "names.py": "from agl import array\n\ndef known():\n    return array(['main'])\n",
            },
            id="imported-by-its-module",
        ),
    ],
)
def test_an_instance_has_the_companions_it_can_reach(tmp_path: Path, files: dict[str, str]) -> None:
    found = shell_answers(tmp_path, [(["exec", "prog.agl", "--branch"], "")], files=files)

    assert found == [["main"]]
