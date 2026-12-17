"""Tests for Agnette's release-version contract."""

from __future__ import annotations

import re
from importlib.metadata import version

from click.testing import CliRunner
from typer.main import get_command

import agnette.agm.cli as cli
from agnette.packages.manifest import load_manifest
from agnette.stdlib_locator import shipped_stdlib_root
from agnette.version import AGM_VERSION


def test_agm_version_has_plain_semver_shape() -> None:
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", AGM_VERSION)


def test_release_metadata_matches_runtime_version() -> None:
    assert version("agnette") == AGM_VERSION


def test_shipped_standard_library_matches_runtime_version() -> None:
    manifest = load_manifest(shipped_stdlib_root() / "package.toml")

    assert str(manifest.version) == AGM_VERSION


def test_bare_version_option_displays_agm_and_agl_stdlib_versions() -> None:
    manifest = load_manifest(shipped_stdlib_root() / "package.toml")

    result = CliRunner().invoke(get_command(cli.app), ["--version"], prog_name="agm")

    assert result.exit_code == 0
    agm_line, stdlib_line = result.stdout.splitlines()
    assert agm_line.endswith(f" {AGM_VERSION}")
    assert stdlib_line.endswith(f" {manifest.version}")
