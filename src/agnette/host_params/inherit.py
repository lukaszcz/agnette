"""``@inherit``: parameter defaults taken from other commands' configured values."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property

from agnette.agl.ir.static_keys import HostParamKey
from agnette.config.claims import ConfiguredValue
from agnette.config.general import GeneralConfig
from agnette.config.qualified_keys import (
    ConfigRoute,
    known_route_tables,
    resolve_manifest_leaf,
    resolve_route_leaf,
)
from agnette.packages.command_registry import (
    CommandRegistry,
    ProgramTarget,
    split_command_address,
    unsplit_address_reason,
)

__all__ = [
    "InheritRequest",
    "InheritScope",
    "InheritedConfigValue",
    "resolve_inherited_values",
]


class InheritScope:
    """The command registry ``@inherit`` addresses resolve in.

    The registry is built on first use: completing development checkouts' command
    tables scans their source, which a program without ``@inherit`` never needs.
    """

    def __init__(self, build_registry: Callable[[], CommandRegistry]) -> None:
        self._build_registry = build_registry

    @cached_property
    def registry(self) -> CommandRegistry:
        return self._build_registry()


@dataclass(frozen=True, slots=True)
class InheritRequest:
    """One parameter's ``@inherit`` addresses, in written order, and its display *label*."""

    label: str
    addresses: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class InheritedConfigValue:
    """The configured value of the first address that yielded one, with that address."""

    configured: ConfiguredValue
    address: str


def _target_value(
    config: GeneralConfig,
    target: ProgramTarget,
    leaf: str,
    command_tables: frozenset[tuple[str, ...]],
    command_routes: frozenset[tuple[str, ...]],
) -> ConfiguredValue | None:
    """Return *leaf*'s configured value for *target*: its program route, else its manifest.

    The target's CLI, environment, ``@config``, ``@inherit`` and declaration
    routes never contribute, so inheritance is not transitive. Nor does the
    inheriting program: only registered command tables (*command_routes*) are routes.
    """
    route = ConfigRoute(target.module_segments, target.declaration_path, target.command_paths)
    found = resolve_route_leaf(config, route, leaf, command_routes)
    if found is None and target.package.manifest.config:
        found = resolve_manifest_leaf(
            target.package.config(),
            route,
            leaf,
            target.package.root,
            command_tables,
        )
    return found


def resolve_inherited_values(
    config: GeneralConfig,
    requests: Mapping[HostParamKey, InheritRequest],
    scope: InheritScope,
) -> dict[HostParamKey, InheritedConfigValue]:
    """Resolve each request's first address that yields a configured value.

    An address is split at the longest prefix registered as a command or alias
    path in *scope*; one with no such prefix draws a warning and contributes
    nothing. Every unregistered address warns, though one already yielded a value.
    """
    if not any(request.addresses for request in requests.values()):
        return {}
    command_tables = frozenset(scope.registry)
    command_routes = known_route_tables((), command_tables)
    resolved: dict[HostParamKey, InheritedConfigValue] = {}
    for key, request in requests.items():
        for address in request.addresses:
            split = split_command_address(address, scope.registry)
            if split is None:
                reason = unsplit_address_reason(address, scope.registry, "a package registers")
                print(
                    f"warning: ignoring the @inherit address of parameter {request.label}: "
                    f"'{address}' {reason}",
                    file=sys.stderr,
                )
                continue
            if key in resolved:
                continue
            target, leaf = split
            found = _target_value(config, target, leaf, command_tables, command_routes)
            if found is not None:
                resolved[key] = InheritedConfigValue(found, address)
    return resolved
