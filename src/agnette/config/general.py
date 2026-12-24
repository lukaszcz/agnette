"""General TOML-backed AgM configuration helpers."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, NamedTuple, TypeVar

from agnette.agl.warnings import WarningLevel, warning_level_setting
from agnette.agm.project.layout import current_workspace, project_config_dir, workspace_config_dir
from agnette.config.context import context_cached
from agnette.config.home import agm_home_dir, agm_path_candidates
from agnette.core.env import resolve_env
from agnette.core.fs import mkdir, write_text
from agnette.core.path import display_path
from agnette.core.toml import (
    TomlDict,
    TomlError,
    dumps_toml,
    empty_toml_doc,
    load_config_toml,
    load_toml_doc,
    set_toml_table_value,
    toml_dict,
)
from agnette.util.text import one_of

#: The name of every config layer's file.
CONFIG_FILE_NAME = "config.toml"

_T = TypeVar("_T")
_K = TypeVar("_K")
_D = TypeVar("_D")


class ConfigFileError(ValueError):
    """A config file cannot be read, parsed, or written; the message names the file."""


class ConfigKeyError(ValueError):
    """An invalid configured value; ``str()`` is the reason alone.

    ``key`` is the dotted path of the offending key, its table's segments then its own,
    and ``file`` the config file setting it once known (:meth:`GeneralConfig.locate`),
    for :func:`agnette.config.claims.config_key_error_message` to name.
    """

    def __init__(self, key: tuple[str, ...], reason: str, *, file: Path | None = None) -> None:
        super().__init__(reason)
        self.key = key
        self.file = file


def invalid_config_value(key: tuple[str, ...], expected: str, value: object) -> ConfigKeyError:
    """Reject the configured *value* of *key*: expected *expected*, got *value*."""
    shown = str(value).lower() if isinstance(value, bool) else repr(value)
    return ConfigKeyError(key, f"expected {expected}, got {shown}")


def closed_table(
    value: object, path: tuple[str, ...], keys: Iterable[str], *, subtables: str | None = None
) -> TomlDict:
    """Return the config table *value* at *path*, which may set only *keys*.

    With *subtables* naming them, any table-valued key is allowed too. An absent
    table is empty; any other non-table, or an unknown key, raises :class:`ConfigKeyError`.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigKeyError(path, "expected a table")
    table = toml_dict(value)
    known = sorted(keys)
    expected = one_of([*known, *([] if subtables is None else [subtables])])
    for key, item in table.items():
        if key not in known and (subtables is None or not isinstance(item, dict)):
            raise ConfigKeyError((*path, key), f"unknown key; expected {expected}")
    return table


@contextmanager
def config_file_access(path: Path, action: str) -> Iterator[None]:
    """Raise a failure to *action* (``read`` or ``write``) *path* as :class:`ConfigFileError`."""
    try:
        yield
    except OSError as exc:
        raise ConfigFileError(
            f"cannot {action} config file {display_path(path)}: {exc.strerror or exc}"
        ) from exc
    except TomlError as exc:
        # Text that is not UTF-8 or does not parse as TOML.
        raise ConfigFileError(f"invalid config file {display_path(path)}: {exc}") from exc


class PathAnchor(NamedTuple):
    """Where a relative path value resolves: its defining directory, else *cwd*."""

    config_dir: Path
    cwd: Path


_MISSING = object()


def table_at(config: TomlDict, path: tuple[str, ...]) -> dict[str, object] | None:
    """Return the table at *path* in *config*, or ``None`` when absent or not a table."""
    current: object = config
    for segment in path:
        if not isinstance(current, dict):
            return None
        current = current.get(segment, _MISSING)
        if current is _MISSING:
            return None
    return current if isinstance(current, dict) else None


def defining_anchor(
    layers: Iterable[TomlDict], anchors: Iterable[PathAnchor | None], key: tuple[str, ...]
) -> PathAnchor | None:
    """Return the anchor of the most specific of *layers* setting *key*, when anchored."""
    *table, leaf = key
    pairs = tuple(zip(layers, anchors, strict=True))
    setting = (
        anchor for layer, anchor in reversed(pairs) if leaf in (table_at(layer, (*table,)) or {})
    )
    return next(setting, None)


@dataclass(frozen=True)
class GeneralConfig:
    """Path-normalized general configuration and its precedence-ordered layers.

    ``layers`` run from least to most specific and retain the provenance that
    qualified AgL config lookup needs when equivalent table aliases differ
    between files. ``merged`` preserves the ordinary key-wise view consumed by
    existing general-config readers. ``anchors`` holds each layer's
    :class:`PathAnchor` (``None``: values stay as written) so a value read
    from a layer later, once its type is known to be a path, anchors to its
    defining file.
    """

    layers: tuple[TomlDict, ...]
    merged: TomlDict
    anchors: tuple[PathAnchor | None, ...]

    @classmethod
    def from_layers(
        cls, layers: Iterable[TomlDict], anchors: Iterable[PathAnchor | None]
    ) -> GeneralConfig:
        """Build a config view from normalized layers in precedence order.

        *anchors* run parallel to *layers*.
        """

        ordered_layers = tuple(layers)
        merged: TomlDict = {}
        for layer in ordered_layers:
            merged = _merge_config(merged, layer)
        return cls(layers=ordered_layers, merged=merged, anchors=tuple(anchors))

    def locate(self, error: ConfigKeyError) -> ConfigKeyError:
        """Return *error*, naming the most specific file that sets its key."""
        anchor = defining_anchor(self.layers, self.anchors, error.key)
        error.file = None if anchor is None else anchor.config_dir / CONFIG_FILE_NAME
        return error


#: The config table holding engine settings and execution options.
EXEC_CONFIG_SECTION = "exec"


def _merge_config(base: TomlDict, override: TomlDict) -> TomlDict:
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_config(toml_dict(existing), toml_dict(value))
            continue
        merged[key] = value
    return merged


def _workspace_branch(proj_dir: Path, cwd: Path, env: Mapping[str, str] | None) -> str | None:
    """Return the branch of the current branch workspace, fixed for the process at first use.

    One invocation reads its config layers several times, and finding the workspace runs git.
    """

    def find() -> str | None:
        workspace = current_workspace(proj_dir, cwd=cwd, env=None if env is None else dict(env))
        return None if workspace is None else workspace.branch

    variables = resolve_env(env)
    located_by = tuple(map(variables.get, ("REPO_DIR", "PROJ_DIR", "AGM_HOME", "HOME")))
    return context_cached(("workspace-branch", proj_dir, cwd, located_by), None, find)


def config_file_candidates(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Config files from least to most specific: install prefix, AgM home, project,
    current branch workspace, *cwd*.

    A *cwd* of ``None`` omits the workspace and invocation-directory layers.
    """
    candidates = agm_path_candidates(home=home, relative_path=Path(CONFIG_FILE_NAME), env=env)
    if proj_dir is not None:
        config_dir = project_config_dir(proj_dir)
        candidates.append(config_dir / CONFIG_FILE_NAME)
        if cwd is not None:
            branch = _workspace_branch(proj_dir, cwd, env)
            if branch is not None:
                candidates.append(workspace_config_dir(proj_dir, branch) / CONFIG_FILE_NAME)
    if cwd is not None:
        candidates.append(cwd / ".agm" / CONFIG_FILE_NAME)
    return candidates


@dataclass(frozen=True)
class CommandSetting(Generic[_T]):
    """One ``[run]`` setting: a default plus its per-command overrides."""

    default: _T
    overrides: Mapping[str, _T]

    def for_command(self, command_name: str) -> _T:
        return self.overrides.get(command_name, self.default)


@dataclass(frozen=True)
class RunConfig:
    """Resolved run-command configuration: one shape per ``[run]`` setting."""

    alias: CommandSetting[str | None]
    memory: CommandSetting[str | None]
    swap: CommandSetting[str | None]
    pty: CommandSetting[bool]

    def alias_for(self, command_name: str) -> str | None:
        return self.alias.for_command(command_name)

    def memory_limit_for(self, command_name: str | None) -> str | None:
        if command_name is None:
            return self.memory.default
        return self.memory.for_command(command_name)

    def swap_limit_for(self, command_name: str | None) -> str | None:
        return self.swap.default if command_name is None else self.swap.for_command(command_name)

    def pty_for(self, command_name: str) -> bool:
        return self.pty.for_command(command_name)


def _anchor_path(value: str, config_dir: Path, cwd: Path) -> str:
    """Expand a leading ``~`` in, and anchor, the path *value*.

    A relative path resolves against *config_dir* when it exists there, else
    against *cwd*. A blank value is not a usable path and is not anchored.
    """
    if not value.strip():
        return value
    expanded = os.path.expanduser(value)
    path = Path(expanded)
    if path.is_absolute():
        return expanded
    config_resolved = (config_dir / path).resolve()
    return str(config_resolved if config_resolved.exists() else (cwd / path).resolve())


def anchor_path_value(value: object, anchor: PathAnchor | None) -> object:
    """Return *value*, a configured path, anchored at *anchor* (:func:`_anchor_path`).

    For a value whose type is only known to be a path once its declaring parameter
    is known; a value that is no text, or has no *anchor*, is returned as written.
    """
    if anchor is None or not isinstance(value, str):
        return value
    return _anchor_path(value, anchor.config_dir, anchor.cwd)


def load_config_layers(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> list[tuple[Path, TomlDict]]:
    """Load each file of :func:`config_file_candidates` that sets anything, in that order.

    An unreadable or malformed file raises :class:`ConfigFileError`.
    """
    layers: list[tuple[Path, TomlDict]] = []
    for path in config_file_candidates(home=home, proj_dir=proj_dir, cwd=cwd, env=env):
        with config_file_access(path, "read"):
            layer = load_config_toml(path, env)
        if layer:
            layers.append((path, layer))
    return layers


def load_general_config(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> GeneralConfig:
    """Load config layers and their conventional merged view.

    Each layer's :class:`PathAnchor` anchors the paths read from it; without a *cwd*
    (see :func:`config_file_candidates`) a relative path resolves against its own
    config directory alone. Raises like :func:`load_config_layers`.
    """

    layers = load_config_layers(home=home, proj_dir=proj_dir, cwd=cwd, env=env)
    return GeneralConfig.from_layers(
        (layer for _, layer in layers),
        (PathAnchor(path.parent, path.parent if cwd is None else cwd) for path, _ in layers),
    )


def load_merged_config(
    *,
    home: Path,
    proj_dir: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> TomlDict:
    """Load the conventional merged config view.

    Kept for readers that do not need per-file provenance. Qualified config
    consumers must use :func:`load_general_config` and retain its layers.
    """

    return load_general_config(home=home, proj_dir=proj_dir, cwd=cwd, env=env).merged


_EXPECTED_KINDS: dict[type, str] = {str: "text", bool: "true or false"}


def _setting_value(table: TomlDict, path: tuple[str, ...], key: str, kind: type[_K]) -> _K | None:
    """Return ``table[key]``, a *kind* value, treating empty text as absent.

    *path* is *table*'s own key path. Raises :class:`ConfigKeyError` for a value of another kind.
    """
    value = table.get(key)
    if value is None or (isinstance(value, str) and not value):
        return None
    if not isinstance(value, kind):
        raise invalid_config_value((*path, key), _EXPECTED_KINDS[kind], value)
    return value


def _command_setting(
    run_table: TomlDict,
    key: str,
    kind: type[_K],
    *,
    default: _D,
    global_key: bool = True,
) -> CommandSetting[_K | _D]:
    """Load one ``[run]`` setting from its bare key and its per-command tables.

    The default is ``[run].<key>`` when *global_key*, falling back to
    *default*; ``[run.<command>].<key>`` overrides it for that command.
    """
    resolved: _K | _D = default
    if global_key:
        global_value = _setting_value(run_table, (_RUN_SECTION,), key, kind)
        if global_value is not None:
            resolved = global_value
    overrides: dict[str, _K | _D] = {}
    for command_name, command_config in run_table.items():
        value = _setting_value(toml_dict(command_config), (_RUN_SECTION, command_name), key, kind)
        if value is not None:
            overrides[command_name] = value
    return CommandSetting(default=resolved, overrides=overrides)


_RUN_SECTION = "run"
_REPL_SECTION = "repl"


def _located(read: Callable[[TomlDict], _T], *, home: Path, proj_dir: Path | None, cwd: Path) -> _T:
    """Apply *read* to the merged config layers, naming the file of a :class:`ConfigKeyError`."""
    config = load_general_config(home=home, proj_dir=proj_dir, cwd=cwd)
    try:
        return read(config.merged)
    except ConfigKeyError as exc:
        raise config.locate(exc) from None


def load_run_config(*, home: Path, proj_dir: Path | None, cwd: Path) -> RunConfig:
    """Load ``[run]`` configuration; a wrong-typed value raises :class:`ConfigKeyError`."""
    return _located(_run_config_from_merged, home=home, proj_dir=proj_dir, cwd=cwd)


def default_run_config() -> RunConfig:
    """Return the run configuration of an empty ``[run]``."""
    return _run_config_from_merged({})


#: The keys ``[run]`` may set; ``[run.<command>]`` may also set ``alias``.
_RUN_KEYS = ("memory", "swap", "pty")


def _run_config_from_merged(merged: TomlDict) -> RunConfig:
    run_table = closed_table(
        merged.get(_RUN_SECTION), (_RUN_SECTION,), _RUN_KEYS, subtables="command tables"
    )
    for command_name, command_config in run_table.items():
        if isinstance(command_config, dict):
            closed_table(command_config, (_RUN_SECTION, command_name), (*_RUN_KEYS, "alias"))
    return RunConfig(
        # A bare ``[run] alias`` would rename every command, so alias is
        # per-command only.
        alias=_command_setting(run_table, "alias", str, default=None, global_key=False),
        memory=_command_setting(run_table, "memory", str, default=None),
        swap=_command_setting(run_table, "swap", str, default=None),
        pty=_command_setting(run_table, "pty", bool, default=True),
    )


_ECHO_KEY = "echo"
_MAX_CALL_DEPTH_KEY = "max-call-depth"
#: The ``[exec]`` keys that are execution options rather than engine settings.
EXEC_OPTION_KEYS: tuple[str, ...] = (_ECHO_KEY, _MAX_CALL_DEPTH_KEY)


@dataclass(frozen=True)
class ExecOptions:
    """The ``[exec]`` options that are not engine settings."""

    # Echo streamed agent output on the host's stderr channel.
    echo: bool
    # Optional recursion call-depth override (None = use the canonical default).
    max_call_depth: int | None


def exec_options_from_merged(merged: TomlDict) -> ExecOptions:
    """Read the non-engine ``[exec]`` options of an already-merged config dict.

    Raises :class:`ConfigKeyError` when ``echo`` is no boolean or
    ``max-call-depth`` no positive integer. An engine setting is validated where it
    is decoded, with every other host parameter, so a malformed one does not surface here.
    """
    exec_table = toml_dict(merged.get(EXEC_CONFIG_SECTION))
    echo = exec_table.get(_ECHO_KEY, False)
    if not isinstance(echo, bool):
        raise invalid_config_value((EXEC_CONFIG_SECTION, _ECHO_KEY), "true or false", echo)
    depth = exec_table.get(_MAX_CALL_DEPTH_KEY)
    if depth is not None and (not isinstance(depth, int) or isinstance(depth, bool) or depth <= 0):
        raise invalid_config_value(
            (EXEC_CONFIG_SECTION, _MAX_CALL_DEPTH_KEY), "a positive integer", depth
        )
    return ExecOptions(echo=echo, max_call_depth=depth)


def warning_levels_from_merged(merged: TomlDict) -> dict[str, WarningLevel]:
    """Read the ``[warnings]`` table of *merged*: static-warning levels by name.

    Layers have merged key by key already. An unknown warning name, or a level
    other than ``allow``/``warn``/``deny``, raises :class:`ConfigKeyError`.
    """
    table = merged.get("warnings", {})
    if not isinstance(table, dict):
        raise ConfigKeyError(("warnings",), "expected a table of warning names to levels")
    levels: dict[str, WarningLevel] = {}
    for name, value in table.items():
        try:
            levels[name] = warning_level_setting(name, value)
        except ValueError as exc:
            raise ConfigKeyError(("warnings", name), str(exc)) from exc
    return levels


@dataclass(frozen=True)
class ReplConfig:
    """Resolved REPL configuration."""

    theme: str
    echo: bool = True
    echo_unit: bool = False


_REPL_THEMES = ("dark", "light", "auto")
_REPL_KEYS = ("theme", "echo", "echo-unit")


def load_repl_config(*, home: Path, proj_dir: Path | None, cwd: Path) -> ReplConfig:
    """Load ``[repl]`` configuration; an invalid value raises :class:`ConfigKeyError`."""
    return _located(_repl_config_from_merged, home=home, proj_dir=proj_dir, cwd=cwd)


def _repl_config_from_merged(merged: TomlDict) -> ReplConfig:
    section = closed_table(merged.get(_REPL_SECTION), (_REPL_SECTION,), _REPL_KEYS)
    theme = section.get("theme", "auto")
    if not isinstance(theme, str) or theme not in _REPL_THEMES:
        raise invalid_config_value((_REPL_SECTION, "theme"), "'dark', 'light' or 'auto'", theme)
    path = (_REPL_SECTION,)
    echo = _setting_value(section, path, "echo", bool)
    echo_unit = _setting_value(section, path, "echo-unit", bool)
    return ReplConfig(
        theme=theme,
        echo=True if echo is None else echo,
        echo_unit=bool(echo_unit),
    )


def save_repl_setting(key: str, value: str | bool, *, home: Path) -> None:
    """Persist one ``[repl]`` setting (``theme``, ``echo``, ``echo-unit``, …) to config.toml.

    Single generic save path for every REPL setting: writes the raw TOML
    value as-is (a ``bool`` round-trips as a TOML boolean, a ``str`` as a TOML
    string), always to the home-level ``config.toml``. A file that cannot be
    read or written, or whose ``repl`` is not a table, raises :class:`ConfigFileError`.
    """
    path = agm_home_dir(home=home) / CONFIG_FILE_NAME
    with config_file_access(path, "read"):
        doc = load_toml_doc(path) if path.is_file() else empty_toml_doc()
        set_toml_table_value(doc, "repl", key, value)
    with config_file_access(path, "write"):
        mkdir(path.parent)
        write_text(path, dumps_toml(doc), encoding="utf-8")
