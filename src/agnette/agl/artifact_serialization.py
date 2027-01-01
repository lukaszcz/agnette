"""Data-only persistence for compiler artifacts, with current-source anchors."""

from __future__ import annotations

import io
import pickle
import sys
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import cast

from immutables import Map

from agnette.agl.artifact_storage import artifact_entry, read_payload, write_payload
from agnette.agl.self_validation import self_validation_enabled

# Every class an artifact holds must pass `_Reader.find_class`: a dataclass or enum of a data
# layer below, or a table class. In particular, no `NamedTuple`s (not dataclasses) in cached data.
# A rejected class or a pickling failure is a cache miss, except under self-validation, where it
# raises so that a gap in these allowlists cannot hide as a silent miss.

# These mutable compiler tables contain data, never host callbacks. All other
# permitted globals must be dataclasses or enums in the compiler's data layers.
_TABLE_CLASSES = frozenset(
    {
        ("agnette.agl.semantics.type_table", "TypeTable"),
        ("agnette.agl.semantics.persistent", "PersistentDict"),
        ("agnette.agl.typecheck.env", "TypeEnvironment"),
    }
)
_DATA_MODULES = (
    "agnette.agl.syntax.",
    "agnette.agl.scope.",
    "agnette.agl.semantics.",
    "agnette.agl.typecheck.",
    "agnette.agl.matchcompile.",
    "agnette.agl.ir.",
)
_DATA_LEAVES = frozenset(
    {
        "agnette.agl.modules.ids",
        "agnette.agl.modules.loader",
        "agnette.agl.compiled_entry",
        "agnette.agl.entry_cache",
        "agnette.agl.runtime.types",
        "agnette.agl.builtin_traits",
        "agnette.agl.diagnostics",
        "agnette.agl.attributes",
        "agnette.agl.zones",
        "agnette.agl.lower.module",
    }
)
_SCALARS: dict[tuple[str, str], type[object]] = {
    (cls.__module__, cls.__name__): cls for cls in (type(Path()), Decimal, dict, Map)
}


def _is_dataclass(value: object) -> bool:
    """:func:`dataclasses.is_dataclass`, leaving pending methods of the class pending."""
    return hasattr(value, "__dataclass_params__")


class _RejectedClass(pickle.UnpicklingError):
    """An artifact named a class that is not compiler data."""


class _Writer(pickle.Pickler):
    def __init__(self, stream: io.BytesIO, anchors: tuple[object, ...]) -> None:
        super().__init__(stream, protocol=5)
        self.anchors = {id(value): index for index, value in enumerate(anchors)}

    def persistent_id(self, obj: object) -> int | None:
        return self.anchors.get(id(obj))

    def reducer_override(self, obj: object) -> object:
        if isinstance(obj, MappingProxyType):
            return dict, (dict(cast(MappingProxyType[object, object], obj)),)
        return cast(object, NotImplemented)


class _Reader(pickle.Unpickler):
    def __init__(self, stream: io.BytesIO, anchors: tuple[object, ...]) -> None:
        super().__init__(stream)
        self.anchors = anchors

    def persistent_load(self, pid: object) -> object:
        if not isinstance(pid, int) or not 0 <= pid < len(self.anchors):
            raise pickle.UnpicklingError("invalid source anchor")
        return self.anchors[pid]

    def find_class(self, module: str, name: str) -> object:
        scalar = _SCALARS.get((module, name))
        if scalar is not None:
            return scalar
        # Never import a module named by disk contents. Compilation has already
        # imported the data layers needed by the stage being restored.
        value = cast(object, getattr(sys.modules.get(module), name, None))
        if isinstance(value, cast(type[object], type)) and (
            (module, name) in _TABLE_CLASSES
            or (
                (module.startswith(_DATA_MODULES) or module in _DATA_LEAVES)
                and (_is_dataclass(value) or issubclass(cast(type[object], value), Enum))
            )
        ):
            return value
        raise _RejectedClass(f"not compiler data: {module}.{name}")


def load(key: bytes, kind: str, anchors: tuple[object, ...] = ()) -> object:
    """Restore a compatible artifact using this compilation's source objects."""
    try:
        payload = read_payload(*artifact_entry(key, kind))
        if payload is None:
            return None
        return cast(object, _Reader(io.BytesIO(payload), anchors).load())
    except _RejectedClass:
        if self_validation_enabled():
            raise
        return None
    except (OSError, EOFError, pickle.UnpicklingError, ValueError, TypeError, AttributeError):
        return None


def save(key: bytes, kind: str, value: object, anchors: tuple[object, ...] = ()) -> None:
    """Persist compiler data; unsupported or unavailable storage is a miss."""
    try:
        stream = io.BytesIO()
        _Writer(stream, anchors).dump(value)
        write_payload(*artifact_entry(key, kind), stream.getvalue())
    except (pickle.PicklingError, TypeError, AttributeError):
        if self_validation_enabled():
            raise
