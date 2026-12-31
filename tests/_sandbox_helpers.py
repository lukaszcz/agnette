"""Shared sandbox test helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from agnette.config.sandbox.srt import merge_settings
from agnette.sandbox.request import PreparedSandboxCommand

#: The least settings a sandboxed command runs with: every list `srt` requires, empty.
MINIMAL_SETTINGS: dict[str, object] = {
    "network": {"allowedDomains": [], "deniedDomains": []},
    "filesystem": {"denyRead": [], "allowWrite": [], "denyWrite": []},
}
MINIMAL_SETTINGS_JSON = json.dumps(MINIMAL_SETTINGS)


def complete_settings(data: Mapping[str, object]) -> dict[str, object]:
    """Return *data* with the lists `srt` requires added, empty, where it has none."""
    return merge_settings(MINIMAL_SETTINGS, dict(data))


def settings_path_of(prepared: PreparedSandboxCommand) -> Path:
    """Return the SRT settings file named in a sandboxed *prepared*'s argv."""
    argv = prepared.argv
    return Path(argv[argv.index("--settings") + 1])
