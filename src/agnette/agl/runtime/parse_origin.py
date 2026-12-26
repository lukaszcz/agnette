"""Construction of ``std/value::ParseOrigin`` values for host input."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path

from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.agl.semantics.values import RecordValue, TextValue, Value
from agnette.core.origin import OriginKind
from agnette.util.unicode import require_scalar_text

# Stable across sibling custom readings, which may change the process directory.
reading_directory: ContextVar[Path | None] = ContextVar("reading_directory", default=None)

_MEMBERS: Mapping[OriginKind, str] = {
    OriginKind.ARGUMENT: "Argument",
    OriginKind.ENVIRONMENT: "Environment",
    OriginKind.CONFIG: "Config",
}


def parse_origin_value(
    kind: OriginKind, config_dir: Path | None, *, nominals: BuiltinNominals
) -> RecordValue:
    """Build the ``ParseOrigin`` member of a host value of *kind*.

    *config_dir* is the directory of the file that sets the value: required for
    ``CONFIG``, ignored otherwise.
    """
    fields: dict[str, Value] = {}
    if kind is OriginKind.CONFIG:
        assert config_dir is not None
        fields["dir"] = TextValue(require_scalar_text(str(config_dir)))
    nominal = nominals.resolve_member("ParseOrigin", _MEMBERS[kind])
    return RecordValue(nominal=nominal, fields=fields)
