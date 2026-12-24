"""Shared helpers for tests that build ``GeneralConfig`` views by hand."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from agnette.config.general import GeneralConfig, PathAnchor
from agnette.core.toml import toml_dict

#: The anchor of a config built in memory.
MEMORY_ANCHOR = PathAnchor(Path("/memory-config"), Path("/memory-cwd"))


def memory_config(*layers: Mapping[str, object]) -> GeneralConfig:
    """Return a config of *layers*, lowest precedence first, each anchored at ``MEMORY_ANCHOR``."""
    return GeneralConfig.from_layers(
        (toml_dict(layer) for layer in layers), (MEMORY_ANCHOR,) * len(layers)
    )
