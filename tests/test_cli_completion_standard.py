"""Shell completion of values of the standard ``path``, ``git::ref`` and ``duration`` types."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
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


def _answers_of(
    tmp_path: Path,
    programs: Mapping[str, str],
    expected: Mapping[tuple[str, str], list[str]],
    files: Mapping[str, str],
) -> dict[tuple[str, str], list[str]]:
    """Complete ``--branch`` of one of *programs*, by name, for each query of *expected*."""
    answers = shell_answers(
        tmp_path,
        [(["exec", f"{name}.agl", "--branch"], word) for name, word in expected],
        files={**files, **{f"{name}.agl": source for name, source in programs.items()}},
    )
    return dict(zip(expected, answers, strict=True))


def test_paths_and_types_made_of_them_complete_filesystem_entries(tmp_path: Path) -> None:
    programs = {
        "plain": _PATH,
        "option": _program("Option[path]", "None"),
        "optional": _program("Optional[path]", "Default"),
        "alias": _program("Source", '"x"', prelude="type Source = path\n"),
    }
    expected = {
        ("plain", "src/a"): ["src/api/", "src/app.py"],
        ("plain", "src/api/"): ["src/api/routes.py"],
        ("plain", "src/"): ["src/api/", "src/app.py"],
        ("plain", "src/."): ["src/.env"],
        ("plain", "~/"): ["~/notes/"],
        ("plain", "~/notes/"): ["~/notes/a.txt"],
        ("plain", "missing/a"): [],
        ("option", "src/ap"): ["src/api/", "src/app.py"],
        ("optional", "src/ap"): ["src/api/", "src/app.py"],
        ("alias", "src/ap"): ["src/api/", "src/app.py"],
    }

    assert _answers_of(tmp_path, programs, expected, _TREE) == expected


def test_engine_settings_beside_a_program_complete_paths_and_durations(tmp_path: Path) -> None:
    slot = ["exec", "prog.agl"]

    found = shell_answers(
        tmp_path,
        [([*slot, "--trace-file"], "src/ap"), ([*slot, "--timeout"], "5")],
        files={"prog.agl": _PATH, **_TREE},
    )

    assert found == [["src/api/", "src/app.py"], ["5s", "5m", "5h"]]


def test_a_duration_completes_units_after_a_number(tmp_path: Path) -> None:
    programs = {
        "plain": _DURATION,
        "option": _program("Option[duration]", "None", prelude="import std/time::duration\n"),
    }
    expected = {
        ("plain", "5"): ["5s", "5m", "5h"],
        ("plain", "1.5"): ["1.5s", "1.5m", "1.5h"],
        ("plain", "5m"): ["5m"],
        ("plain", ""): [],
        ("plain", "soon"): [],
        ("option", "2"): ["2s", "2m", "2h"],
    }

    assert _answers_of(tmp_path, programs, expected, {}) == expected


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
    programs = {
        "plain": _REF,
        "option": _program("Option[ref]", "None", prelude="import std/git::ref\n"),
    }
    expected = {
        ("plain", ""): _REFS,
        ("option", "origin/"): ["origin/main", "origin/topic"],
    }

    assert _answers_of(repo, programs, expected, {}) == expected


def test_ref_completion_preserves_tags_named_like_a_revision(tmp_path: Path) -> None:
    repo = _repository_with_every_ref(tmp_path)
    env = dict(os.environ)

    def commit_of(revision: str) -> str:
        return subprocess.check_output(
            ["git", "rev-parse", f"{revision}^{{commit}}"], cwd=repo, env=env, text=True
        ).strip()

    first = commit_of("HEAD")
    git_run(repo, ["tag", "@"], env)
    git_run(repo, ["commit", "--allow-empty", "-qm", "second"], env)
    git_run(repo, ["tag", first], env)
    assert (commit_of("refs/tags/@"), commit_of(f"refs/tags/{first}")) == (first, commit_of("HEAD"))

    candidates = complete_branch(repo, _REF)

    assert {"refs/tags/@", f"refs/tags/{first}"} <= set(candidates)
    assert not {"@", first} & set(candidates)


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
