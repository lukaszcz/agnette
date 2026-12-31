"""What each SRT sandbox setting takes, checked before `srt` reads the settings.

`srt` may report settings it finds invalid and then run the command without any of their
rules, so a bad value must never reach it. The tables cover the settings `srt` reads from a
file; one they do not know may be of another version, and is only warned of. A form that only
some versions take, such as a port in a domain, passes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, TypeAlias, cast

from agnette.util.text import bounded, close_names, name_clause, quoted

__all__ = ["check_settings", "missing_settings"]


@dataclass(frozen=True, slots=True)
class _Value:
    """A value checked whole: what is expected, and whether a value is that."""

    expected: str
    accepts: Callable[[object], bool]


@dataclass(frozen=True, slots=True)
class _ArrayOf:
    item: _Value
    may_be_empty: bool = True


@dataclass(frozen=True, slots=True)
class _MapOf:
    """An object of any keys, each with a value of *item*."""

    item: _ArrayOf


@dataclass(frozen=True, slots=True)
class _Section:
    """An object of the settings *keys* names, not valid without the *required* ones."""

    keys: Mapping[str, _Schema]
    required: tuple[str, ...] = ()


_Schema: TypeAlias = "_Value | _ArrayOf | _MapOf | _Section"


def _integer(low: int, high: int) -> _Value:
    return _Value(
        f"an integer from {low} to {high}",
        lambda value: type(value) is int and low <= value <= high,
    )


_PORT_SUFFIX = re.compile(r":(\d{1,5})\Z")
_IPV6 = re.compile(r"\[[0-9A-Fa-f:.]+\]")


def _is_domain(value: object, *, any_host: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    port = _PORT_SUFFIX.search(value)
    if port is not None and not 1 <= int(port[1]) <= 65535:
        return False
    host = _PORT_SUFFIX.sub("", value)
    if host == "localhost" or (any_host and host == "*") or _IPV6.fullmatch(host):
        return True
    name = host.removeprefix("*.")
    return "." in name and name == name.strip(".") and not re.search(r"[*/:]", name)


def _is_path(value: object) -> bool:
    if isinstance(value, dict):
        entry = cast(dict[str, object], value)
        return entry.keys() == {"path", "literal"} and (
            entry["literal"] is True and isinstance(entry["path"], str) and entry["path"] != ""
        )
    return isinstance(value, str) and value != ""


_FLAG = _Value("true or false", lambda value: isinstance(value, bool))
_TEXT = _Value("a string", lambda value: isinstance(value, str))
_FILLED_TEXT = _Value("a non-empty string", lambda value: isinstance(value, str) and value != "")
_OBJECT = _Value("an object", lambda value: isinstance(value, dict))
_ARRAY = _Value("an array", lambda value: isinstance(value, list))
_PORT = _integer(1, 65535)
_TEXTS = _ArrayOf(_TEXT)
_DOMAIN_FORM = "a domain such as 'example.com' or '*.example.com', without a scheme or path"
_DOMAINS = _ArrayOf(_Value(_DOMAIN_FORM, _is_domain))
_DENIED_DOMAINS = _ArrayOf(_Value(_DOMAIN_FORM, lambda value: _is_domain(value, any_host=True)))
_PATHS = _ArrayOf(_Value("a non-empty path", _is_path))

_NETWORK: Final[Mapping[str, _Schema]] = {
    "allowedDomains": _DOMAINS,
    "deniedDomains": _DENIED_DOMAINS,
    "deniedDomainReasons": _OBJECT,
    "default": _TEXT,
    "strictAllowlist": _FLAG,
    "deniedResolvedAddresses": _TEXTS,
    "allowUnixSockets": _TEXTS,
    "allowAllUnixSockets": _FLAG,
    "allowLocalBinding": _FLAG,
    "allowLocalPorts": _ArrayOf(_PORT),
    "allowMachLookup": _TEXTS,
    "httpProxyPort": _PORT,
    "socksProxyPort": _PORT,
    "mitmProxy": _Section(
        {
            "socketPath": _FILLED_TEXT,
            "domains": _ArrayOf(_DOMAINS.item, may_be_empty=False),
        },
        required=("socketPath", "domains"),
    ),
    "parentProxy": _Section({"http": _TEXT, "https": _TEXT, "noProxy": _TEXT}),
    "allowPlaintextHeaderSet": _FLAG,
    "stripResponseHeaders": _TEXTS,
    "refuseOpaqueTunnels": _FLAG,
    "requireHostMatch": _FLAG,
    "ambiguousRequestTarget": _TEXT,
    "tlsTerminate": _OBJECT,
    "allowRead": _ARRAY,
    "allowWrite": _ARRAY,
    "askRead": _ARRAY,
    "askWrite": _ARRAY,
    "denyRead": _ARRAY,
    "denyWrite": _ARRAY,
}

_FILESYSTEM: Final[Mapping[str, _Schema]] = {
    "denyRead": _PATHS,
    "allowRead": _PATHS,
    "allowWrite": _PATHS,
    "denyWrite": _PATHS,
    "allowGitConfig": _FLAG,
    "default": _TEXT,
    "disabled": _FLAG,
}

_KEYS: Final[Mapping[str, _Schema]] = {
    "network": _Section(_NETWORK, required=("allowedDomains", "deniedDomains")),
    "filesystem": _Section(_FILESYSTEM, required=("denyRead", "allowWrite", "denyWrite")),
    "default": _TEXT,
    "credentials": _OBJECT,
    "ignoreViolations": _MapOf(_TEXTS),
    "enableWeakerNestedSandbox": _FLAG,
    "enableWeakerNetworkIsolation": _FLAG,
    "allowNestedUserNamespaces": _FLAG,
    "allowAppleEvents": _FLAG,
    "allowPty": _FLAG,
    "mandatoryDenySearchDepth": _integer(1, 10),
    "ripgrep": _Section({"command": _TEXT, "args": _TEXTS, "argv0": _TEXT}, required=("command",)),
    "seccomp": _Section({"bpfPath": _TEXT, "applyPath": _TEXT, "argv0": _TEXT}),
    "bwrapPath": _TEXT,
    "socatPath": _TEXT,
    "javaAgentJarPath": _TEXT,
    "git": _OBJECT,
    "windows": _OBJECT,
}

_SETTINGS: Final = _Section(_KEYS, required=("network", "filesystem"))


def check_settings(settings: Mapping[str, object]) -> list[str]:
    """Return what to warn of in *settings*, one file's; ``ValueError`` for its bad values."""
    problems: list[str] = []
    warnings: list[str] = []
    _check(settings, _SETTINGS, "", problems, warnings)
    if problems:
        raise ValueError("; ".join(problems))
    return warnings


def missing_settings(settings: Mapping[str, object]) -> list[str]:
    """Return the required keys that *settings*, checked and merged, lack."""
    return _missing(settings, _SETTINGS, "")


def _missing(value: Mapping[str, object], section: _Section, path: str) -> list[str]:
    missing: list[str] = []
    for key, schema in section.keys.items():
        if key not in value and key not in section.required:
            continue
        if isinstance(schema, _Section):
            inner = cast(Mapping[str, object], value.get(key, {}))
            missing.extend(_missing(inner, schema, f"{path}{key}."))
        elif key not in value:
            missing.append(f"{path}{key}")
    return missing


def _check(
    value: object, schema: _Schema, path: str, problems: list[str], warnings: list[str]
) -> None:
    def reject(expected: str) -> None:
        got = bounded(json.dumps(value, ensure_ascii=False))
        problems.append(f"'{path}': expected {expected}, got {got}")

    if isinstance(schema, _Value):
        if not schema.accepts(value):
            reject(schema.expected)
    elif isinstance(schema, _ArrayOf):
        if not isinstance(value, list):
            reject("an array")
        elif not value and not schema.may_be_empty:
            reject("a non-empty array")
        else:
            for index, item in enumerate(cast(list[object], value)):
                _check(item, schema.item, f"{path}[{index}]", problems, warnings)
    elif not isinstance(value, dict):
        reject("an object")
    else:
        for key, item in cast(dict[str, object], value).items():
            inner = f"{path}.{key}" if path else key
            if isinstance(schema, _MapOf):
                _check(item, schema.item, inner, problems, warnings)
            elif key in schema.keys:
                _check(item, schema.keys[key], inner, problems, warnings)
            else:
                hint = name_clause(key, close_names(key, schema.keys), "")
                warnings.append(
                    f"unknown key {quoted(inner)}, which srt may ignore"
                    + (f"; {hint}" if hint else "")
                )
