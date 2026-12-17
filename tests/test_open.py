"""Tests for the parent-branch resolution behind ``agm workspace open``."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agm.project.layout import parent_config_branch
from tests._git_helpers import init_repo


@pytest.mark.parametrize(
    ("repo_branch", "parent", "expected"),
    [
        ("main", "feature-a", "feature-a"),
        ("develop", "feature-x", "feature-x"),
        # No parent, or the main checkout's own branch, means the main workspace.
        ("main", None, None),
        ("develop", None, None),
        ("main", "main", None),
        ("develop", "develop", None),
    ],
)
def test_parent_config_branch_names_a_branch_workspace_parent(
    tmp_path: Path, env: dict[str, str], repo_branch: str, parent: str | None, expected: str | None
) -> None:
    project_dir = tmp_path / "proj"
    init_repo(project_dir / "repo", env, branch=repo_branch)

    assert parent_config_branch(project_dir, parent) == expected
