"""Parse persistence over the shared AgL artifact storage envelope.

Validates a parsed module by source content, node-id base, and default-stdlib
flag, and a parsed entry by source content, label, and inline wrap, beyond the
storage envelope's code-fingerprint identity (``agnette.agl.artifact_storage``).
A syntax-only unpickler restricts restored objects to the AST's dataclasses and
enums.
"""

from __future__ import annotations

import io
import pickle
from dataclasses import is_dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

from agnette.agl.artifact_storage import artifact_entry, read_payload, write_payload

if TYPE_CHECKING:
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.modules.loader import LoadedModule, ParsedEntryModule


_SYNTAX_CLASSES: dict[tuple[str, str], type[object]] | None = None


def _syntax_classes() -> dict[tuple[str, str], type[object]]:
    """Allow only the data classes and scalar constructors a parsed module uses."""
    global _SYNTAX_CLASSES
    if _SYNTAX_CLASSES is not None:
        return _SYNTAX_CLASSES
    from agnette.agl import builtin_traits
    from agnette.agl.modules.ids import ModuleId
    from agnette.agl.modules.loader import LoadedModule, ParsedEntryModule
    from agnette.agl.syntax import advisories, nodes, spans, types

    class_type = cast(type[object], type)
    classes: list[type[object]] = [
        LoadedModule,
        ParsedEntryModule,
        ModuleId,
        type(Path()),
        Decimal,
    ]
    for module in (advisories, nodes, spans, types, builtin_traits):
        for value in cast(dict[str, object], vars(module)).values():
            if isinstance(value, class_type):
                cls = cast(type[object], value)
                if is_dataclass(cls) or issubclass(cls, Enum):
                    classes.append(cls)
    _SYNTAX_CLASSES = {(cls.__module__, cls.__name__): cls for cls in classes}
    return _SYNTAX_CLASSES


class _SyntaxUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> type[object]:
        try:
            return _syntax_classes()[module, name]
        except KeyError as exc:
            raise pickle.UnpicklingError("not a syntax data class") from exc


def _module_key(module_id: ModuleId, path: Path, start_id: int, default_stdlib: bool) -> bytes:
    return repr((str(path), module_id.segments, start_id, default_stdlib)).encode()


def _entry_key(label: str, inline_code: bool) -> bytes:
    return repr(("entry", label, inline_code)).encode()


def _restore(key: bytes, source: str) -> object:
    """The value stored under *key* for *source*; ``None`` when absent or stale."""
    entry, identity = artifact_entry(key, "cache", validator=source.encode())
    payload = read_payload(entry, identity)
    if payload is None:
        return None
    return cast(object, _SyntaxUnpickler(io.BytesIO(payload)).load())


def _store(key: bytes, source: str, value: object) -> None:
    entry, identity = artifact_entry(key, "cache", validator=source.encode())
    write_payload(entry, identity, pickle.dumps(value, protocol=5))


_UNREADABLE = (OSError, EOFError, pickle.UnpicklingError, ValueError, TypeError, AttributeError)


def load(
    module_id: ModuleId, path: Path, source: str, start_id: int, default_stdlib: bool
) -> tuple[LoadedModule, int] | None:
    """Read a compatible artifact; an absent or damaged cache is a miss."""
    from agnette.agl.modules.loader import LoadedModule

    try:
        value = _restore(_module_key(module_id, path, start_id, default_stdlib), source)
        if not isinstance(value, tuple) or len(value) != 2:
            return None
        module, next_id = cast(tuple[object, object], value)
        if not isinstance(module, LoadedModule) or not isinstance(next_id, int):
            return None
        if module.companion_path is not None and not module.companion_path.is_file():
            return None
        return module, next_id
    except _UNREADABLE:
        return None


def save(module: LoadedModule, next_id: int, *, start_id: int, default_stdlib: bool) -> None:
    """Atomically replace an entry; cache I/O must never prevent compilation."""
    try:
        path = cast(Path, module.path)
        key = _module_key(module.module_id, path, start_id, default_stdlib)
        _store(key, module.source_text, (module, next_id))
    except OSError:
        pass


def load_entry(label: str, inline_code: bool, source: str) -> ParsedEntryModule | None:
    """Read the parse of entry *source* labelled *label*; an absent or damaged cache is a miss."""
    from agnette.agl.modules.loader import ParsedEntryModule

    try:
        value = _restore(_entry_key(label, inline_code), source)
    except _UNREADABLE:
        return None
    return value if isinstance(value, ParsedEntryModule) else None


def save_entry(parsed: ParsedEntryModule, label: str, inline_code: bool, source: str) -> None:
    """Atomically replace an entry's parse; cache I/O must never prevent compilation."""
    try:
        _store(_entry_key(label, inline_code), source, parsed)
    except OSError:
        pass
