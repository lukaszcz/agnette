"""Pure package-store layout constants.

This is a leaf module with no imports from ``agnette.config`` or the rest of the
package domain, so configuration loading can depend on it without creating an
import cycle back into ``agnette.packages``. Every path here is computed from an
already-resolved AgM home; resolving that home (``AGM_HOME``, an installation
prefix, or the project-relative default) stays the responsibility of
``agnette.config.home.agm_home_dir``.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path

STORE_DIRNAME = "packages"
"""The package-store directory name directly beneath an AgM home."""

ACTIVATION_INDEX_FILENAME = "index.toml"
"""The activation-index file name directly beneath the package store."""

MODULE_TREE_DIRNAME = "src"
"""The directory holding a package's AgL module tree, directly beneath its root.

Fixed for every package, so a module id's leading segment names the package
while the rest of the id is a path beneath this directory.
"""

TEST_TREE_DIRNAME = "tests"
"""The directory holding a package's test modules, directly beneath its root.

A file in it has the module id ``<package>/tests/<path>``.
"""

RECORD_NAME = "RECORD"
"""The file listing an installed tree's other files and their digests, directly beneath its root."""


class StoreScope(Enum):
    """Which store a package comes from: AgM's global store or the current project's."""

    GLOBAL = "global"
    PROJECT = "project"


def store_root_path(agm_home: Path) -> Path:
    return agm_home / STORE_DIRNAME


def activation_index_path(agm_home: Path) -> Path:
    return store_root_path(agm_home) / ACTIVATION_INDEX_FILENAME
