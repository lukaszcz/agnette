"""Shared access to every shipped standard-library module's parse."""

from __future__ import annotations

from functools import cache

from agnette.agl.modules.ids import ModuleId
from agnette.agl.modules.loader import LoadedModule
from agnette.packages.layout import MODULE_TREE_DIRNAME
from tests._agl_helpers import REPO_STDLIB_ROOT, agl_roots
from tests.agl.module_graph import load_graph

STDLIB_MODULES_DIR = REPO_STDLIB_ROOT / MODULE_TREE_DIRNAME


@cache
def stdlib_modules() -> dict[str, LoadedModule]:
    """Every ``std/<name>`` module keyed by name, parsed through the shared module cache."""
    names = sorted(path.stem for path in STDLIB_MODULES_DIR.glob("*.agl"))
    graph = load_graph(
        "".join(f"import std/{name}\n" for name in names) + "()\n",
        entry_path=None,
        roots=agl_roots(),
    )
    return {name: graph.modules[ModuleId.from_path(f"std/{name}")] for name in names}
