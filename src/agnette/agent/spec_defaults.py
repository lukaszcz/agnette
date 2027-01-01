"""Configured defaults for agent specs: Pi provider, model, effort, sandbox, background wait.

Host policy applied when an agent is used, never when its AgL value is built;
``Session::default().agent`` alone reports the resolved spec it was opened with.
Each empty field of a native spec, in order (provider, model, ``thinking``),
takes its setting (``thinking`` reads ``effort``) from the most specific
``[agent.<cli>...]`` table on the path named by the already-resolved fields
before it that sets it. A setting of ``""`` stops the lookup and passes no flag.
``AgentCommand`` and non-empty fields are never touched. ``sandbox`` is the host
``AgentSandbox`` text of a resolved native spec (`configured_sandbox`), decoded by AgL hosts.
``background-wait`` bounds how long a Claude prompt run waits for its background subagents
(`prompt_env`).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypeAlias, cast

from agnette.agent.spec import (
    NATIVE_AGENT_SPECS,
    AgentClaude,
    AgentCommand,
    AgentSpec,
    NativeAgentSpec,
    model_fields,
    payload_items,
)
from agnette.config.general import ConfigKeyError
from agnette.core.parse import parse_positive_timeout
from agnette.core.toml import TomlDict, toml_dict

#: Maps the spec an agent value decodes to onto the spec actually dispatched.
AgentSpecResolver: TypeAlias = Callable[[AgentSpec], AgentSpec]

#: The config key supplying each spec field's default.
_SETTING_KEYS: Mapping[str, str] = MappingProxyType({"thinking": "effort"})

#: Text settings every ``[agent.<cli>...]`` table allows besides its CLI's name fields.
_TABLE_KEYS = frozenset({"effort", "sandbox"})

#: Text settings only one CLI's tables allow.
_CLI_TABLE_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {AgentClaude.CLI_NAME: frozenset({"background-wait"})}
)

#: How long ``claude -p`` waits, after its last turn, for background subagents before it
#: stops them and still exits successfully; ``0`` waits until they finish.
_CLAUDE_BACKGROUND_WAIT_VARIABLE = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"

#: Each CLI's name fields, outermost first; ``[agent.<cli>]`` nests one table level per field.
_CLI_NAME_FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {spec_cls.CLI_NAME: model_fields(spec_cls) for spec_cls in NATIVE_AGENT_SPECS}
)


class AgentConfigError(ConfigKeyError):
    """The ``[agent]`` config section is malformed at ``key``."""


@dataclass(frozen=True, slots=True)
class AgentConfig:
    """The validated ``[agent]`` section."""

    table: TomlDict

    @classmethod
    def from_merged(cls, merged: TomlDict) -> AgentConfig:
        """Validate the ``[agent]`` section of *merged* config, or raise `AgentConfigError`."""
        section = merged.get("agent", {})
        if not isinstance(section, dict):
            raise AgentConfigError(("agent",), f"expected a table holding {_cli_names()} tables")
        table = toml_dict(section)
        for cli, value in table.items():
            if cli not in _CLI_NAME_FIELDS:
                raise AgentConfigError(
                    ("agent", cli), f"not a known agent table; expected one of {_cli_names()}"
                )
            if not isinstance(value, dict):
                raise AgentConfigError(("agent", cli), "expected a table")
            _validate_table(toml_dict(value), ("agent", cli), _CLI_NAME_FIELDS[cli])
        return cls(table)

    def setting(self, cli: str, names: tuple[str, ...], key: str) -> str | None:
        """*key* of the most specific ``[agent.<cli>.<names prefix>]`` table setting it.

        Prefixes containing an empty name address no table; ``None`` when none sets *key*.
        """
        for depth in range(len(names), -1, -1):
            if not all(names[:depth]):
                continue
            table = self.table
            for name in (cli, *names[:depth]):
                table = toml_dict(table.get(name))
            value = table.get(key)
            if isinstance(value, str):
                return value
        return None

    def sandbox_settings(self) -> dict[tuple[str, ...], str]:
        """Every non-empty ``sandbox`` setting's text, by config key path."""
        settings: dict[tuple[str, ...], str] = {}

        def collect(table: TomlDict, path: tuple[str, ...]) -> None:
            for key, value in table.items():
                if isinstance(value, dict):
                    collect(toml_dict(value), (*path, key))
                elif key == "sandbox" and value:
                    settings[(*path, key)] = cast(str, value)

        collect(self.table, ("agent",))
        return settings


def _cli_names() -> str:
    return ", ".join(sorted(_CLI_NAME_FIELDS))


def _table_form(cli: str) -> str:
    """The table headers *cli* accepts, e.g. ``[agent.pi[.PROVIDER[.MODEL]]]``."""
    fields = _CLI_NAME_FIELDS[cli]
    names = "".join(f"[.{field.upper()}" for field in fields) + "]" * len(fields)
    return f"[agent.{cli}{names}]"


def _validate_table(table: TomlDict, path: tuple[str, ...], name_fields: tuple[str, ...]) -> None:
    """Allow the CLI's text settings and *name_fields* settings; one name table per field."""
    allowed = _TABLE_KEYS.union(_CLI_TABLE_KEYS.get(path[1], ()), name_fields)
    for key, value in table.items():
        key_path = (*path, key)
        if isinstance(value, dict):
            if not name_fields:
                raise AgentConfigError(
                    key_path, f"nests too deeply; expected {_table_form(path[1])}"
                )
            _validate_table(toml_dict(value), key_path, name_fields[1:])
        elif key not in allowed:
            raise AgentConfigError(
                key_path, f"not a known setting; expected one of {', '.join(sorted(allowed))}"
            )
        elif not isinstance(value, str):
            raise AgentConfigError(key_path, "expected text")
        elif key == "background-wait" and value:
            try:
                parse_positive_timeout(value)
            except ValueError as exc:
                raise AgentConfigError(key_path, str(exc)) from exc


def with_configured_defaults(spec: AgentSpec, config: AgentConfig) -> AgentSpec:
    """*spec* with each empty field filled from its configured default, outermost first."""
    if isinstance(spec, AgentCommand):
        return spec
    values = payload_items(spec)
    fields = (*model_fields(type(spec)), "thinking")
    for depth, field in enumerate(fields):
        if values[field]:
            continue
        names = tuple(values[name] for name in fields[:depth])
        setting = config.setting(spec.CLI_NAME, names, _SETTING_KEYS.get(field, field))
        if setting is not None:
            values[field] = setting
    return type(spec)(**values)


def configured_sandbox(spec: AgentSpec, config: AgentConfig) -> str | None:
    """The ``sandbox`` text of the most specific table on resolved *spec*'s names.

    ``None`` for ``AgentCommand``, or when no table sets it or the most specific one sets ``""``.
    """
    if isinstance(spec, AgentCommand):
        return None
    return _spec_setting(spec, config, "sandbox")


def _spec_setting(spec: NativeAgentSpec, config: AgentConfig, key: str) -> str | None:
    """*key* of the most specific table on resolved *spec*'s names; ``None`` for ``""``."""
    values = payload_items(spec)
    names = tuple(values[name] for name in model_fields(type(spec)))
    return config.setting(spec.CLI_NAME, names, key) or None


def prompt_env(spec: AgentSpec, env: dict[str, str], config: AgentConfig | None) -> dict[str, str]:
    """The environment of a non-interactive run of resolved *spec*, from the caller's *env*.

    Claude waits for its background subagents without limit, unless ``background-wait``
    in *config* sets one; a value *env* already has wins.
    """
    if not isinstance(spec, AgentClaude):
        return env
    wait = None if config is None else _spec_setting(spec, config, "background-wait")
    milliseconds = 0 if wait is None else math.ceil(parse_positive_timeout(wait) * 1000)
    return {_CLAUDE_BACKGROUND_WAIT_VARIABLE: str(milliseconds), **env}


def configured_defaults_resolver(merged: TomlDict) -> AgentSpecResolver:
    """The `with_configured_defaults` resolver for *merged* config; raises `AgentConfigError`."""
    config = AgentConfig.from_merged(merged)
    return lambda spec: with_configured_defaults(spec, config)
