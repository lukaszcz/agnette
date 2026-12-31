"""Shared TOML parsing and manipulation helpers.

:func:`parse_toml` is the one place a TOML document from outside is read: the
standard library's strict parser rejects every lone-surrogate escape, and every
float keeps its exact value. ``tomlkit`` is imported only to edit a document in
place, preserving its formatting (:func:`parse_toml_doc`).
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, cast

from agnette.util.decimal import parse_json_decimal
from agnette.util.env_refs import expand_env_refs

if TYPE_CHECKING:
    from tomlkit.items import Table
    from tomlkit.toml_document import TOMLDocument

TomlDict = dict[str, object]


class TomlError(ValueError):
    """TOML text that does not parse; ``str()`` is the located detail."""


#: TOML's non-finite float spellings, which stay ``float`` (exact already).
_NON_FINITE_FLOATS = frozenset({"inf", "+inf", "-inf", "nan", "+nan", "-nan"})


def _exact_float(text: str) -> float | Decimal:
    """The float spelled *text*: a ``Decimal``, or a non-finite ``float``.

    Mirrors ``json.loads(parse_float=...)``, which leaves ``NaN``/``Infinity``
    to its constant hook. Raises :exc:`TomlError` for an exponent no decimal can hold.
    """
    if text in _NON_FINITE_FLOATS:
        return float(text)
    try:
        return parse_json_decimal(text)
    except ValueError as exc:
        raise TomlError(f"unrepresentable number {text!r}") from exc


def parse_toml(text: str) -> TomlDict:
    """Parse *text* as TOML into plain data, reading every float exactly.

    Raises :exc:`TomlError` located by 1-based line and column.
    """
    try:
        return cast("TomlDict", tomllib.loads(text, parse_float=_exact_float))
    except tomllib.TOMLDecodeError as exc:
        detail = str(exc)
        raise TomlError(detail[:1].lower() + detail[1:]) from exc


def parse_toml_doc(text: str) -> TOMLDocument:
    """Parse *text* for an edit that preserves its formatting; raises like :func:`parse_toml`."""
    parse_toml(text)
    import tomlkit

    return tomlkit.parse(text)


def toml_dict(value: object) -> TomlDict:
    """Coerce *value* to a ``TomlDict``, returning an empty dict for non-dicts."""

    if isinstance(value, dict):
        return dict(value)
    return {}


def toml_value_text(value: object) -> str:
    """Spell the parsed TOML *value* for a message: a table as such, any other value as written."""
    if isinstance(value, dict):
        return "a table"
    if isinstance(value, list):
        return f"[{', '.join(map(toml_value_text, value))}]"
    if isinstance(value, bool):
        return str(value).lower()
    return repr(value) if isinstance(value, str) else str(value)


class TomlFileError(TomlError):
    """A TOML file that is not UTF-8 text or does not parse.

    ``str()`` is the parser's detail alone, for a caller that names the file itself;
    ``path`` serves a caller that does not.
    """

    def __init__(self, path: Path, detail: str) -> None:
        super().__init__(detail)
        self.path = path


def _load[T](path: Path, parse: Callable[[str], T]) -> T:
    """*parse* the text of the TOML file at *path*; raises :exc:`TomlFileError` or ``OSError``."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise TomlFileError(path, "file is not valid UTF-8 text") from exc
    try:
        return parse(text)
    except TomlError as exc:
        raise TomlFileError(path, str(exc)) from exc


def load_toml_doc(path: Path) -> TOMLDocument:
    """Parse the TOML file at *path* for an edit (:func:`parse_toml_doc`)."""
    return _load(path, parse_toml_doc)


def load_toml_file(path: Path) -> TomlDict:
    """Load the TOML file at *path* as plain data (:func:`parse_toml`)."""
    return _load(path, parse_toml)


def load_config_toml(path: Path, env: Mapping[str, str] | None = None) -> TomlDict:
    """Read, parse and expand the TOML file at *path* that holds configuration.

    The one loader of config values, whether of a ``config.toml`` or of a ``package.toml``'s
    ``[config]``. Environment references in string values, including array elements and values
    in nested tables but not keys, are expanded from *env*, by default the process environment
    (:func:`~agnette.util.env_refs.expand_env_refs`). An absent file is empty; any other
    failure raises like :func:`load_toml_file`.
    """
    if not path.is_file():
        return {}
    return toml_dict(_expand_strings(load_toml_file(path), os.environ if env is None else env))


def _expand_strings(value: object, variables: Mapping[str, str]) -> object:
    """Return the TOML *value* with every string value in it expanded from *variables*."""
    if isinstance(value, str):
        return expand_env_refs(value, variables)
    if isinstance(value, list):
        return [_expand_strings(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: _expand_strings(item, variables) for key, item in toml_dict(value).items()}
    return value


def _get_or_create_table(doc: TOMLDocument, table_name: str) -> Table:
    from tomlkit.items import Table

    if table_name not in doc:
        new_table = new_toml_table()
        doc.add(table_name, new_table)
        return new_table
    existing = doc[table_name]
    if not isinstance(existing, Table):
        raise TomlError(f"{table_name!r} is not a table")
    return existing


def set_toml_table_value(doc: TOMLDocument, table_name: str, key: str, value: str | bool) -> None:
    """Set *key* in table *table_name* of *doc*; raises :exc:`TomlError` if that is no table."""
    table = _get_or_create_table(doc, table_name)
    table[key] = value


def empty_toml_doc() -> TOMLDocument:
    import tomlkit

    return tomlkit.document()


def new_toml_table() -> Table:
    import tomlkit

    return tomlkit.table()


def dumps_toml(doc: TOMLDocument) -> str:
    import tomlkit

    return tomlkit.dumps(doc)
