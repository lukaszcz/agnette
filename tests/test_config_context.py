from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agnette.config.context import current_config_context


def test_current_config_context_uses_explicit_proj_dir(tmp_path: Path, env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    project = tmp_path / "project"
    repo_dir = project / "repo"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True)

    context = current_config_context(
        cwd=tmp_path,
        env={**env, "PROJ_DIR": str(project)},
    )

    assert context.home == home
    assert context.proj_dir == project
    assert context.cwd == tmp_path


def test_current_config_context_uses_explicit_proj_dir_pointing_to_agm(
    tmp_path: Path, env: dict[str, str]
) -> None:
    """When PROJ_DIR points to .agm (embedded layout), context uses it as project dir."""
    home = Path(env["HOME"])
    project = tmp_path / "project"
    agm_dir = project / ".agm"
    agm_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=project, env=env, check=True)

    context = current_config_context(
        cwd=tmp_path,
        env={**env, "PROJ_DIR": str(agm_dir)},
    )

    assert context.home == home
    assert context.proj_dir == agm_dir
    assert context.cwd == tmp_path


def _split_project(root: Path, env: dict[str, str]) -> Path:
    project = root / "project"
    (project / "repo" / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=project / "repo", env=env, check=True)
    return project


def test_current_config_context_discovers_the_project_of_its_cwd(
    tmp_path: Path, env: dict[str, str]
) -> None:
    project = _split_project(tmp_path, env)

    context = current_config_context(cwd=project / "repo" / "sub", env=env)

    assert context.proj_dir == project


def test_current_config_context_has_no_project_outside_one(
    tmp_path: Path, env: dict[str, str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()

    context = current_config_context(cwd=outside, env=env)

    assert context.proj_dir is None


def test_current_config_context_resolves_implicit_cwd(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _split_project(tmp_path, env)
    link = tmp_path / "link"
    link.symlink_to(project / "repo" / "sub", target_is_directory=True)
    monkeypatch.chdir(link)

    context = current_config_context(env=env)

    assert context.cwd == project / "repo" / "sub"
    assert context.proj_dir == project
