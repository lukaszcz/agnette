"""AgM configuration reader for AgL module roots.

Each configured root path retains the *origin directory* — the directory of
the config file that declared it — so the assembler can resolve relative paths
against the right base.

Config schema (in any of the layered ``config.toml`` files):

    [modules]
    lib_root = "~/.agm/lib"   # optional; overrides the AGM_HOME-relative default
    roots = [                  # optional; additional search roots
        "/absolute/path",
        "relative/to/config",
    ]

Layering follows the same order as all other AgM config:
    install-prefix and AgM home config.toml  →  project config/config.toml  →  cwd/.agm/config.toml

For ``lib_root``, later layers override earlier ones (last-write-wins).
For ``roots``, entries from *all* layers are accumulated (union).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agnette.config.general import config_file_candidates, load_config_file
from agnette.config.home import agm_home_dir, expand_env_root
from agnette.core.env import resolve_env
from agnette.core.toml import toml_dict
from agnette.packages.stdlib import StdlibResolutionError as StdlibResolutionError
from agnette.packages.stdlib import StdlibSelection, select_std_package
from agnette.packages.stdlib import StdlibVersionMismatchError as StdlibVersionMismatchError
from agnette.packages.store import global_store
from agnette.util.interp import interp_preserving


@dataclass(frozen=True)
class ModuleRootsConfig:
    """Resolved module-roots configuration from all config layers.

    Attributes
    ----------
    lib_root:
        The configured global library root as ``(raw_path_str, origin_dir)``,
        or ``None`` if no config file sets ``[modules] lib_root``.  Use
        :func:`resolve_lib_root` to convert this into a resolved ``Path``
        (applying ``~`` expansion and resolving relative paths against
        *origin_dir*).  Relative *raw_path_str* values that start with ``~``
        must be expanded before the is-absolute check.
    extra:
        Additional configured roots as ``(raw_path_str, origin_dir)`` pairs,
        accumulated across all config layers.  Relative paths resolve against
        their respective *origin_dir*.
    """

    lib_root: tuple[str, Path] | None
    extra: tuple[tuple[str, Path], ...]


def load_module_roots(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path,
) -> ModuleRootsConfig:
    """Read module-root configuration from all AgM config layers.

    Visits each config file in layering order (install prefix → home → project → cwd).  For
    ``[modules] lib_root``, later files override earlier ones.  For
    ``[modules] roots``, entries from all files are accumulated.

    Each path retains the directory of the config file that declared it as its
    *origin_dir*, enabling the assembler to resolve relative paths correctly.
    """
    lib_root: tuple[str, Path] | None = None
    extra: list[tuple[str, Path]] = []

    for config_path in config_file_candidates(home=home, proj_dir=proj_dir, cwd=cwd):
        if not config_path.is_file():
            continue
        origin_dir = config_path.parent
        raw = load_config_file(config_path)
        modules_section = raw.get("modules")
        if not isinstance(modules_section, dict):
            continue
        table = toml_dict(modules_section)

        lib_root_raw = table.get("lib_root")
        if isinstance(lib_root_raw, str) and lib_root_raw.strip():
            lib_root = (interp_preserving(lib_root_raw, os.environ)[0], origin_dir)

        roots_raw = table.get("roots")
        if isinstance(roots_raw, list):
            for item in roots_raw:
                if isinstance(item, str) and item.strip():
                    extra.append((interp_preserving(item, os.environ)[0], origin_dir))

    return ModuleRootsConfig(lib_root=lib_root, extra=tuple(extra))


def resolve_lib_root(
    mr_config: ModuleRootsConfig,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the ``lib_root`` from config into an absolute ``Path``.

    Expands ``~`` via :func:`os.path.expanduser` before checking whether the
    path is absolute, so a configured value like ``"~/mylib"`` is treated as
    absolute (rooted at the user's home directory) rather than relative to the
    config file's directory.

    Parameters
    ----------
    mr_config:
        The loaded module-roots configuration.

    Returns
    -------
    Path
        Resolved ``lib_root`` path (not yet canonicalized; ``assemble_roots``
        applies ``expanduser`` + ``resolve`` on its own paths).  When no
        ``lib_root`` is configured, returns the default AgM home ``lib``
        directory, honouring ``AGM_HOME`` when *home* is supplied (or when the
        process environment is consulted with the implicit ``Path.home()``).
    """
    if mr_config.lib_root is not None:
        raw_str, origin_dir = mr_config.lib_root
        raw_path = Path(os.path.expanduser(raw_str))
        return raw_path if raw_path.is_absolute() else origin_dir / raw_path
    default_home = Path.home() if home is None else home
    return agm_home_dir(home=default_home, env=env) / "lib"


def select_stdlib_root(
    *, home: Path, env: Mapping[str, str] | None = None, anchor: Path | None = None
) -> StdlibSelection:
    """Select the AgL standard library: its module root and whether it is installed.

    ``AGM_STDLIB`` is an unchecked escape hatch for synthetic and in-progress
    trees, and is never installed. Otherwise this delegates to the package
    domain, which prefers a development ``std`` checkout whose modules contain
    *anchor* (the entry file or the working directory), then an active
    immutable store ``std`` package matching the running AgM version and the
    shipped files, then the shipped standard library.
    """
    override = resolve_env(env).get("AGM_STDLIB")
    if override is not None and override.strip():
        return StdlibSelection(expand_env_root(override), installed=False)
    return select_std_package(global_store(home=home, env=env), anchor=anchor)
