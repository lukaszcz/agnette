"""Tests for SRT sandbox settings loading, merging, patching, and artifact tracking."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Generator

import pytest

import agnette.core.dry_run as dry_run
from agnette.config.sandbox.srt import (
    JsonDict,
    json_dict,
    load_settings,
    merge_settings,
    merge_settings_chain,
    patch_for_proj_dir,
    sandbox_settings_candidates,
    sandbox_settings_path,
    track_bwrap_artifacts,
)

# ---------------------------------------------------------------------------
# Fixture: always reset dry-run state after each test
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_dry_run() -> Generator[None, None, None]:
    dry_run.set_enabled(False)
    yield
    dry_run.set_enabled(False)


# ===========================================================================
# agnette.config.sandbox.srt — json_dict
# ===========================================================================


@pytest.mark.parametrize("value", [None, "hello", 42, [1, 2, 3], True])
def test_json_dict_maps_a_non_object_to_an_empty_dict(value: object) -> None:
    assert json_dict(value) == {}


def test_json_dict_returns_an_object_unchanged() -> None:
    data: dict[str, object] = {"a": {"b": 1}}
    assert json_dict(data) is data


# ===========================================================================
# agnette.config.sandbox.srt — load_settings
# ===========================================================================


class TestLoadSettings:
    def test_loads_valid_json_dict(self, tmp_path: Path) -> None:
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps({"enabled": True, "network": {}}), encoding="utf-8")
        result = load_settings(settings_file)
        assert result == {"enabled": True, "network": {}}

    def test_returns_empty_dict_for_json_non_object(self, tmp_path: Path) -> None:
        settings_file = tmp_path / "settings.json"
        settings_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        result = load_settings(settings_file)
        assert result == {}

    def test_returns_empty_dict_for_json_null(self, tmp_path: Path) -> None:
        settings_file = tmp_path / "settings.json"
        settings_file.write_text("null", encoding="utf-8")
        result = load_settings(settings_file)
        assert result == {}

    def test_raises_on_invalid_json(self, tmp_path: Path) -> None:
        settings_file = tmp_path / "bad.json"
        settings_file.write_text("not json!", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            load_settings(settings_file)

    def test_raises_on_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_settings(tmp_path / "missing.json")


# ===========================================================================
# agnette.config.sandbox.srt — merge_settings
# ===========================================================================


class TestMergeSettings:
    def test_empty_dicts_produce_empty_result(self) -> None:
        assert merge_settings({}, {}) == {}

    def test_home_fields_are_preserved_when_local_is_empty(self) -> None:
        home: JsonDict = {"enabled": True, "extra": "value"}
        result = merge_settings(home, {})
        assert result["enabled"] is True
        assert result["extra"] == "value"

    def test_enabled_is_overridden_by_local(self) -> None:
        home: JsonDict = {"enabled": True}
        local: JsonDict = {"enabled": False}
        result = merge_settings(home, local)
        assert result["enabled"] is False

    def test_enabled_none_in_local_does_not_override(self) -> None:
        home: JsonDict = {"enabled": True}
        local: JsonDict = {"enabled": None}
        result = merge_settings(home, local)
        assert result["enabled"] is True

    def test_network_lists_are_merged_and_deduplicated(self) -> None:
        home: JsonDict = {
            "network": {"allowedDomains": ["a.com", "shared.com"], "allowedPorts": [80]}
        }
        local: JsonDict = {
            "network": {"allowedDomains": ["shared.com", "b.com"], "allowedPorts": [80, 443]}
        }
        result = merge_settings(home, local)
        network = result["network"]
        assert isinstance(network, dict)
        assert network["allowedDomains"] == ["a.com", "shared.com", "b.com"]
        assert network["allowedPorts"] == [80, 443]

    def test_later_denied_domains_remove_earlier_allowed_domains(self) -> None:
        home: JsonDict = {"network": {"allowedDomains": ["a.com", "b.com"]}}
        local: JsonDict = {"network": {"deniedDomains": ["a.com", "blocked.com"]}}
        result = merge_settings(home, local)
        network = result["network"]
        assert isinstance(network, dict)
        assert network["allowedDomains"] == ["b.com"]
        assert network["deniedDomains"] == ["a.com", "blocked.com"]

    def test_network_from_scratch_when_home_has_none(self) -> None:
        home: JsonDict = {}
        local: JsonDict = {"network": {"allowedDomains": ["x.com"]}}
        result = merge_settings(home, local)
        assert result["network"] == {"allowedDomains": ["x.com"]}

    def test_network_non_dict_in_local_is_ignored(self) -> None:
        home: JsonDict = {"network": {"key": "val"}}
        local: JsonDict = {"network": "not-a-dict"}
        result = merge_settings(home, local)
        assert result["network"] == {"key": "val"}

    def test_network_non_list_keys_override_earlier_values(self) -> None:
        home: JsonDict = {"network": {"mode": "restricted"}}
        local: JsonDict = {"network": {"mode": "open"}}
        result = merge_settings(home, local)
        assert result["network"] == {"mode": "open"}

    def test_filesystem_lists_are_merged_and_deduplicated(self) -> None:
        home: JsonDict = {"filesystem": {"allowWrite": ["/home", "/shared"], "denyWrite": ["/etc"]}}
        local: JsonDict = {
            "filesystem": {"allowWrite": ["/shared", "/local"], "denyWrite": ["/etc"]}
        }
        result = merge_settings(home, local)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        assert filesystem["allowWrite"] == ["/home", "/shared", "/local"]
        assert filesystem["denyWrite"] == ["/etc"]

    def test_later_filesystem_denies_remove_earlier_allows(self) -> None:
        home: JsonDict = {
            "filesystem": {"allowRead": ["/data", "/secrets"], "allowWrite": ["/work", "/tmp"]}
        }
        local: JsonDict = {"filesystem": {"denyRead": ["/secrets"], "denyWrite": ["/tmp"]}}
        result = merge_settings(home, local)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        assert filesystem["allowRead"] == ["/data"]
        assert filesystem["denyRead"] == ["/secrets"]
        assert filesystem["allowWrite"] == ["/work"]
        assert filesystem["denyWrite"] == ["/tmp"]

    def test_filesystem_from_scratch_when_home_has_none(self) -> None:
        home: JsonDict = {}
        local: JsonDict = {"filesystem": {"allowWrite": ["/work"]}}
        result = merge_settings(home, local)
        assert result["filesystem"] == {"allowWrite": ["/work"]}

    def test_ignore_violations_is_replaced_not_merged(self) -> None:
        home: JsonDict = {"ignoreViolations": {"read": True}}
        local: JsonDict = {"ignoreViolations": {"write": False}}
        result = merge_settings(home, local)
        assert result["ignoreViolations"] == {"write": False}

    def test_ignore_violations_not_overridden_if_not_dict_in_local(self) -> None:
        home: JsonDict = {"ignoreViolations": {"read": True}}
        local: JsonDict = {"ignoreViolations": "yes"}
        result = merge_settings(home, local)
        assert result["ignoreViolations"] == {"read": True}

    def test_enable_weaker_nested_sandbox_overridden_by_local(self) -> None:
        home: JsonDict = {"enableWeakerNestedSandbox": False}
        local: JsonDict = {"enableWeakerNestedSandbox": True}
        result = merge_settings(home, local)
        assert result["enableWeakerNestedSandbox"] is True

    def test_enable_weaker_nested_sandbox_none_in_local_not_overridden(self) -> None:
        home: JsonDict = {"enableWeakerNestedSandbox": True}
        local: JsonDict = {"enableWeakerNestedSandbox": None}
        result = merge_settings(home, local)
        assert result["enableWeakerNestedSandbox"] is True

    def test_enable_weaker_nested_sandbox_absent_in_local_not_overridden(self) -> None:
        home: JsonDict = {"enableWeakerNestedSandbox": False}
        local: JsonDict = {}
        result = merge_settings(home, local)
        assert result["enableWeakerNestedSandbox"] is False


# ===========================================================================
# agnette.config.sandbox.srt — merge_settings_chain
# ===========================================================================


class TestMergeSettingsChain:
    def test_empty_list_returns_empty_dict(self) -> None:
        assert merge_settings_chain([]) == {}

    def test_single_element_returned_as_is(self) -> None:
        data: JsonDict = {"enabled": True}
        result = merge_settings_chain([data])
        assert result == {"enabled": True}

    def test_two_elements_are_merged(self) -> None:
        first: JsonDict = {"enabled": True, "network": {"allowedDomains": ["a.com"]}}
        second: JsonDict = {"enabled": False}
        result = merge_settings_chain([first, second])
        assert result["enabled"] is False
        assert result["network"] == {"allowedDomains": ["a.com"]}

    def test_three_elements_are_left_folded(self) -> None:
        a: JsonDict = {"enabled": True}
        b: JsonDict = {"enabled": False}
        c: JsonDict = {"enabled": True}
        result = merge_settings_chain([a, b, c])
        assert result["enabled"] is True

    def test_later_filesystem_extends_earlier(self) -> None:
        a: JsonDict = {"filesystem": {"allowWrite": ["/a"]}}
        b: JsonDict = {"filesystem": {"allowWrite": ["/b"]}}
        result = merge_settings_chain([a, b])
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        assert filesystem["allowWrite"] == ["/a", "/b"]


# ===========================================================================
# agnette.config.sandbox.srt — patch_for_proj_dir
# ===========================================================================


class TestPatchForProjDir:
    def test_adds_notes_scripts_deps_and_git_dirs(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        settings: JsonDict = {}
        result = patch_for_proj_dir(settings, proj_dir)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        allow_write = filesystem["allowWrite"]
        assert isinstance(allow_write, list)
        assert str(proj_dir / "notes") in allow_write
        assert str(proj_dir / "scripts") in allow_write
        assert str(proj_dir / "deps") in allow_write
        assert str(proj_dir / "repo" / ".git") in allow_write

    def test_preserves_existing_allow_write_entries(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        settings: JsonDict = {"filesystem": {"allowWrite": ["/existing"]}}
        result = patch_for_proj_dir(settings, proj_dir)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        allow_write = filesystem["allowWrite"]
        assert "/existing" in allow_write
        assert str(proj_dir / "notes") in allow_write

    def test_does_not_duplicate_existing_entries(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        notes_str = str(proj_dir / "notes")
        settings: JsonDict = {"filesystem": {"allowWrite": [notes_str]}}
        result = patch_for_proj_dir(settings, proj_dir)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        allow_write = filesystem["allowWrite"]
        assert allow_write.count(notes_str) == 1

    def test_non_list_allow_write_is_replaced(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        settings: JsonDict = {"filesystem": {"allowWrite": "not-a-list"}}
        result = patch_for_proj_dir(settings, proj_dir)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        allow_write = filesystem["allowWrite"]
        assert isinstance(allow_write, list)
        assert str(proj_dir / "notes") in allow_write

    def test_creates_filesystem_key_if_absent(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        settings: JsonDict = {"enabled": True}
        result = patch_for_proj_dir(settings, proj_dir)
        assert "filesystem" in result

    def test_returns_new_top_level_dict(self, tmp_path: Path) -> None:
        # patch_for_proj_dir returns a new top-level dict (shallow copy), not the same object
        proj_dir = tmp_path / "project"
        (proj_dir / "repo").mkdir(parents=True)
        settings: JsonDict = {"filesystem": {"allowWrite": ["/original"]}}
        result = patch_for_proj_dir(settings, proj_dir)
        assert result is not settings

    def test_workspace_project_uses_repo_subdir(self, tmp_path: Path) -> None:
        proj_dir = tmp_path / "workspace"
        (proj_dir / "repo").mkdir(parents=True)
        result = patch_for_proj_dir({}, proj_dir)
        filesystem = result["filesystem"]
        assert isinstance(filesystem, dict)
        allow_write = filesystem["allowWrite"]
        assert str(proj_dir / "repo" / ".git") in allow_write


# ===========================================================================
# agnette.config.sandbox.srt — sandbox_settings_path
# ===========================================================================


class TestSandboxSettingsPath:
    def test_returns_command_json_if_exists(self, tmp_path: Path) -> None:
        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        cmd_file = settings_dir / "claude.json"
        cmd_file.write_text("{}", encoding="utf-8")
        result = sandbox_settings_path(settings_dir, "claude")
        assert result == cmd_file

    def test_returns_alias_json_if_command_json_missing(self, tmp_path: Path) -> None:
        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        alias_file = settings_dir / "claude.json"
        alias_file.write_text("{}", encoding="utf-8")
        result = sandbox_settings_path(settings_dir, "code", alias_command_name="claude")
        assert result == alias_file

    def test_returns_default_json_if_no_match(self, tmp_path: Path) -> None:
        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        result = sandbox_settings_path(settings_dir, "unknown")
        assert result == settings_dir / "default.json"

    def test_command_json_takes_precedence_over_alias(self, tmp_path: Path) -> None:
        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        cmd_file = settings_dir / "code.json"
        cmd_file.write_text("{}", encoding="utf-8")
        alias_file = settings_dir / "claude.json"
        alias_file.write_text("{}", encoding="utf-8")
        result = sandbox_settings_path(settings_dir, "code", alias_command_name="claude")
        assert result == cmd_file

    def test_none_alias_is_skipped(self, tmp_path: Path) -> None:
        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        result = sandbox_settings_path(settings_dir, "unknown", alias_command_name=None)
        assert result == settings_dir / "default.json"

    def test_takes_command_name_verbatim_without_normalizing_it(self, tmp_path: Path) -> None:
        """`sandbox_settings_path` requires an already-normalized name (the caller applies
        `agnette.sandbox.profile.profile_name`); it never derives one from a path itself."""

        settings_dir = tmp_path / "sandbox"
        settings_dir.mkdir()
        cmd_file = settings_dir / "node.json"
        cmd_file.write_text("{}", encoding="utf-8")
        result = sandbox_settings_path(settings_dir, "not-normalized-node")
        assert result != cmd_file
        assert result == settings_dir / "default.json"


# ===========================================================================
# agnette.config.sandbox.srt — sandbox_settings_candidates
# ===========================================================================


class TestSandboxSettingsCandidates:
    def test_lists_home_then_cwd_settings_without_a_project(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        cwd = tmp_path / "work"
        home_sandbox = home / ".agm" / "sandbox"
        home_sandbox.mkdir(parents=True)
        (home_sandbox / "echo.json").write_text("{}", encoding="utf-8")
        candidates = sandbox_settings_candidates(
            cwd=cwd, home=home, proj_dir=None, command_name="echo", env={}
        )
        assert candidates == [home_sandbox / "echo.json", cwd / ".sandbox" / "default.json"]

    def test_lists_the_project_settings_between_home_and_cwd(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        cwd = tmp_path / "work"
        proj_dir = tmp_path / "project"
        candidates = sandbox_settings_candidates(
            cwd=cwd, home=home, proj_dir=proj_dir, command_name="echo", env={}
        )
        assert candidates == [
            home / ".agm" / "sandbox" / "default.json",
            proj_dir / "config" / "sandbox" / "default.json",
            cwd / ".sandbox" / "default.json",
        ]


# ===========================================================================
# agnette.config.sandbox.srt — track_bwrap_artifacts
# ===========================================================================

_MANDATORY_ARTIFACTS = [
    ".gitconfig",
    ".gitmodules",
    ".bashrc",
    ".bash_profile",
    ".zshrc",
    ".zprofile",
    ".profile",
    ".ripgreprc",
    ".mcp.json",
    ".vscode",
    ".idea",
    ".claude",
]


class TestTrackBwrapArtifacts:
    """`track_bwrap_artifacts` lists the first missing component of each denied path in cwd."""

    @pytest.fixture
    def cwd(self, tmp_path: Path) -> Path:
        cwd = tmp_path.resolve() / "work"
        cwd.mkdir()
        return cwd

    def test_tracks_the_mandatory_deny_paths(self, cwd: Path) -> None:
        assert track_bwrap_artifacts({}, cwd) == [cwd / name for name in _MANDATORY_ARTIFACTS]

    def test_tracks_git_hooks_and_config_in_a_git_checkout(self, cwd: Path) -> None:
        (cwd / ".git").mkdir()
        assert track_bwrap_artifacts({}, cwd) == [
            *(cwd / name for name in _MANDATORY_ARTIFACTS),
            cwd / ".git" / "hooks",
            cwd / ".git" / "config",
        ]

    def test_skips_existing_paths(self, cwd: Path) -> None:
        (cwd / ".gitconfig").write_text("", encoding="utf-8")
        (cwd / ".claude").mkdir()
        assert track_bwrap_artifacts({}, cwd) == [
            *(cwd / name for name in _MANDATORY_ARTIFACTS if name not in {".gitconfig", ".claude"}),
            cwd / ".claude" / "commands",
            cwd / ".claude" / "agents",
        ]

    def test_tracks_deny_write_entries_in_cwd(
        self, cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(cwd))
        (cwd / "a").mkdir()
        deny_write: list[object] = [
            "rel",
            "a/b/c",
            "sub/../other",
            "~/from-home",
            "~",
            str(cwd / "abs"),
            "/outside/cwd",
            "*.txt",
            "dir/**",
            "file?",
            "[ab]",
            7,
            ".gitconfig",
            "rel",
        ]
        data: JsonDict = {"filesystem": {"denyWrite": deny_write}}
        assert track_bwrap_artifacts(data, cwd)[len(_MANDATORY_ARTIFACTS) :] == [
            cwd / "rel",
            cwd / "a" / "b",
            cwd / "other",
            cwd / "from-home",
            cwd / "abs",
        ]

    @pytest.mark.parametrize("data", [{"filesystem": []}, {"filesystem": {"denyWrite": "x"}}])
    def test_ignores_malformed_deny_write(self, cwd: Path, data: JsonDict) -> None:
        assert track_bwrap_artifacts(data, cwd) == [cwd / name for name in _MANDATORY_ARTIFACTS]
