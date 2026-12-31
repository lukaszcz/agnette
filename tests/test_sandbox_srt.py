"""Tests for the SRT sandbox backend's full-preparation integration.

`tests/test_sandbox_prepare.py` covers the `SrtBackend`/`prepare()` contract in
isolation; these tests exercise the same settings-merge, project-write-patch,
and `NODE_USE_ENV_PROXY` behaviour end to end through `prepare()`'s public
surface, simulating a caller that runs the prepared command and then closes it
-- the shape `commands/run.py` and future agent/`exec` callers use.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from agnette.config.general import CommandSetting, RunConfig
from agnette.sandbox.prepare import prepare
from agnette.sandbox.request import SandboxRequest, SandboxSpec
from tests._sandbox_helpers import complete_settings, settings_path_of


def _run_config() -> RunConfig:
    return RunConfig(
        alias=CommandSetting(default=None, overrides={}),
        memory=CommandSetting(default=None, overrides={}),
        swap=CommandSetting(default=None, overrides={}),
        pty=CommandSetting(default=True, overrides={}),
    )


def test_prepare_merges_patches_and_cleans_tracked_artifacts(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    proj_dir = tmp_path / "project"
    home_sandbox = home / ".agm" / "sandbox"
    local_sandbox = work / ".sandbox"
    tracked_dir = work / ".claude"
    tracked_file = work / ".gitconfig"

    home_sandbox.mkdir(parents=True)
    work.mkdir()
    (proj_dir / "repo").mkdir(parents=True)
    local_sandbox.mkdir(parents=True)

    (home_sandbox / "echo.json").write_text(
        json.dumps(complete_settings({"filesystem": {"allowWrite": ["/home-write"]}}))
    )
    (local_sandbox / "echo.json").write_text(
        json.dumps({"network": {"allowedDomains": ["example.com"]}})
    )

    request = SandboxRequest(
        command=["echo", "hi"],
        cwd=work,
        config_cwd=work,
        env={"HOME": str(home), "PATH": "/bin"},
        home=home,
        proj_dir=proj_dir,
        spec=SandboxSpec(profile_name="echo", memory=None, swap=None, patch=True),
    )
    with patch("shutil.which", return_value="/usr/bin/srt"):
        prepared = prepare(request, run_config=_run_config())

    try:
        assert prepared.env == {"HOME": str(home), "PATH": "/bin", "NODE_USE_ENV_PROXY": "1"}
        assert prepared.argv[:1] == ["srt"]
        assert prepared.argv[-3:] == ["--", "echo", "hi"]

        settings_path = settings_path_of(prepared)
        settings = json.loads(settings_path.read_text())
        assert settings["network"]["allowedDomains"] == ["example.com"]
        assert settings["filesystem"]["allowWrite"] == [
            "/home-write",
            str(proj_dir / "notes"),
            str(proj_dir / "scripts"),
            str(proj_dir / "deps"),
            str(proj_dir / "repo" / ".git"),
        ]

        # Simulate the command running and leaving the tracked bwrap artifacts behind.
        tracked_dir.mkdir()
        tracked_file.write_text("")
    finally:
        prepared.close()

    assert not tracked_dir.exists()
    assert not tracked_file.exists()
