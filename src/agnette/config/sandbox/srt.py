"""SRT sandbox settings resolution and merge helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from agnette.agm.project.layout import (
    project_config_dir,
    project_deps_dir,
    project_notes_dir,
    project_repo_dir,
    project_scripts_dir,
)
from agnette.config.home import agm_home_dir
from agnette.util.text import bounded

JsonDict = dict[str, object]

#: The policy lists `srt` takes no settings without, each empty: the base every file merges over.
_EMPTY_POLICIES: JsonDict = {
    "network": {"allowedDomains": [], "deniedDomains": []},
    "filesystem": {"denyRead": [], "allowWrite": [], "denyWrite": []},
}


def load_settings(path: Path) -> JsonDict:
    """Return the settings in *path*; ``ValueError`` unless it holds a JSON object."""
    with path.open("r", encoding="utf-8") as handle:
        raw: object = json.load(handle)
    if not isinstance(raw, dict):
        found = bounded(json.dumps(raw, ensure_ascii=False))
        raise ValueError(f"expected a JSON object, got {found}")
    return cast(JsonDict, raw)


def merge_settings_chain(settings_list: list[JsonDict]) -> JsonDict:
    """Merge checked settings, later over earlier; a policy list none of them has is empty."""
    merged = _EMPTY_POLICIES
    for settings in settings_list:
        merged = merge_settings(merged, settings)
    return merged


def _dedupe_list(items: list[object]) -> list[object]:
    unique: list[object] = []
    for item in items:
        if not any(item == existing for existing in unique):
            unique.append(item)
    return unique


def _remove_denied_values(
    section: JsonDict, local_section: JsonDict, *, allow_key: str, deny_key: str
) -> None:
    local_denied = local_section.get(deny_key)
    allowed = section.get(allow_key)
    if not isinstance(local_denied, list) or not isinstance(allowed, list):
        return
    local_denied_list = cast(list[object], local_denied)
    allowed_list = cast(list[object], allowed)
    denied = _dedupe_list(local_denied_list)
    section[allow_key] = [
        item for item in allowed_list if not any(item == value for value in denied)
    ]


def _merge_settings_section(
    home_data: JsonDict,
    local_data: JsonDict,
    section_name: str,
    deny_pairs: tuple[tuple[str, str], ...],
) -> JsonDict | None:
    if section_name not in local_data:
        return None

    local_section = cast(JsonDict, local_data[section_name])
    merged_section = dict(cast(JsonDict, home_data.get(section_name, {})))

    for key, value in local_section.items():
        existing = merged_section.get(key)
        if isinstance(existing, list) and isinstance(value, list):
            existing_list = cast(list[object], existing)
            value_list = cast(list[object], value)
            merged_section[key] = _dedupe_list([*existing_list, *value_list])
        elif isinstance(value, list):
            value_list = cast(list[object], value)
            merged_section[key] = _dedupe_list(value_list)
        else:
            merged_section[key] = value

    for allow_key, deny_key in deny_pairs:
        _remove_denied_values(merged_section, local_section, allow_key=allow_key, deny_key=deny_key)

    return merged_section


def merge_settings(home_data: JsonDict, local_data: JsonDict) -> JsonDict:
    """Return *home_data* overridden by the more specific *local_data*, both checked.

    ``network`` and ``filesystem`` merge by key: lists are joined without duplicates, and
    an entry *local_data* denies is dropped from the allow list paired with that deny list;
    other values are replaced. Any other top-level key is replaced whole where *local_data*
    sets it.
    """
    merged = {**home_data, **local_data}

    network = _merge_settings_section(
        home_data,
        local_data,
        "network",
        (("allowedDomains", "deniedDomains"),),
    )
    if network is not None:
        merged["network"] = network

    filesystem = _merge_settings_section(
        home_data,
        local_data,
        "filesystem",
        (("allowRead", "denyRead"), ("allowWrite", "denyWrite")),
    )
    if filesystem is not None:
        merged["filesystem"] = filesystem

    return merged


def patch_for_proj_dir(settings: JsonDict, proj_dir: Path) -> JsonDict:
    """Return *settings*, checked, with the project's shared directories writable.

    These are the notes, scripts and dependencies directories and the repository's ``.git``
    (which a worktree's git commands write to).
    """
    filesystem = dict(cast(JsonDict, settings.get("filesystem", {})))
    allow_write = list(cast(list[object], filesystem.get("allowWrite", [])))
    filesystem["allowWrite"] = allow_write
    for path in (
        project_notes_dir(proj_dir),
        project_scripts_dir(proj_dir),
        project_deps_dir(proj_dir),
        project_repo_dir(proj_dir) / ".git",
    ):
        path_str = str(path)
        if path_str not in allow_write:
            allow_write.append(path_str)
    return {**settings, "filesystem": filesystem}


def sandbox_settings_path(
    settings_dir: Path, command_name: str | None, alias_command_name: str | None = None
) -> Path:
    """Return the settings file for *command_name* (or its alias) in *settings_dir*.

    *command_name* and *alias_command_name* must already be normalized sandbox
    profile names (`agnette.sandbox.profile.profile_name`); this module never
    derives one itself, so it stays independent of the sandbox domain.
    ``command_name=None`` (an unknown/unsplittable command) skips the
    per-name probe entirely, leaving only the unqualified ``default.json``.
    """

    for candidate_name in [command_name, alias_command_name]:
        if candidate_name is None:
            continue
        command_settings = settings_dir / f"{candidate_name}.json"
        if command_settings.is_file():
            return command_settings
    return settings_dir / "default.json"


def sandbox_settings_candidates(
    *,
    cwd: Path,
    home: Path,
    proj_dir: Path | None,
    command_name: str | None,
    alias_command_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return the settings paths a request would consider, in order.

    *command_name* and *alias_command_name* must already be normalized
    sandbox profile names; see `sandbox_settings_path`.
    """

    candidates = [
        sandbox_settings_path(
            agm_home_dir(home=home, env=env) / "sandbox", command_name, alias_command_name
        )
    ]
    if proj_dir is not None:
        candidates.append(
            sandbox_settings_path(
                project_config_dir(proj_dir) / "sandbox", command_name, alias_command_name
            )
        )
    candidates.append(sandbox_settings_path(cwd / ".sandbox", command_name, alias_command_name))
    return candidates


def _normalize_path(path_pattern: str, cwd: Path) -> Path:
    if path_pattern == "~":
        normalized = Path.home()
    elif path_pattern.startswith("~/"):
        normalized = Path(path_pattern).expanduser()
    elif os.path.isabs(path_pattern):
        normalized = Path(path_pattern)
    else:
        normalized = cwd / path_pattern
    return normalized.resolve(strict=False)


def _first_missing_component(target: Path, cwd: Path) -> Path | None:
    try:
        relpath = target.relative_to(cwd)
    except ValueError:
        return None
    current = cwd
    for part in relpath.parts:
        current = current / part
        if not current.exists():
            return current
    return None


def track_bwrap_artifacts(data: JsonDict, cwd: Path) -> list[Path]:
    """Return the not-yet-existing paths *data*'s ``filesystem.denyWrite`` policy implies.

    Takes already-loaded and checked settings *data* rather than a path, so a caller that
    has already parsed the settings file (merging, patching) never re-reads
    or re-parses it.
    """

    mandatory_deny_paths = [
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
        ".claude/commands",
        ".claude/agents",
    ]
    if (cwd / ".git").is_dir():
        mandatory_deny_paths.extend([".git/hooks", ".git/config"])

    filesystem = cast(JsonDict, data.get("filesystem", {}))
    deny_write = [
        entry
        for entry in cast(list[object], filesystem.get("denyWrite", []))
        if isinstance(entry, str) and not any(ch in entry for ch in "*?[]")
    ]

    seen: set[Path] = set()
    tracked: list[Path] = []
    for candidate in [*mandatory_deny_paths, *deny_write]:
        normalized = _normalize_path(candidate, cwd)
        missing = _first_missing_component(normalized, cwd)
        if missing is None or missing in seen:
            continue
        seen.add(missing)
        tracked.append(missing)
    return tracked
