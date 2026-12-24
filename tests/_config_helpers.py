"""Shared helpers for tests that build ``GeneralConfig`` views by hand."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from agnette.config.general import GeneralConfig
from agnette.core.toml import toml_dict

#: The directory of a config built in memory.
MEMORY_DIR = Path("/memory-config")


def memory_config(*layers: Mapping[str, object]) -> GeneralConfig:
    """Return a config of *layers*, lowest precedence first, each in ``MEMORY_DIR``."""
    return GeneralConfig.from_layers(
        (toml_dict(layer) for layer in layers), (MEMORY_DIR,) * len(layers)
    )
