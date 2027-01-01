"""Canonical schema of AgM's AgL engine config keys.

Pure data leaf (no ``agm`` imports) shared by the config layer — which reads
these keys from ``[exec]`` and qualified program TOML tables — AgL semantics,
which maps each key to a concrete type, deep IR validation, and the AgL
evaluator/REPL, which route a key's write by its consuming side. Keeping the
catalog here lets all consumers depend on one definition without coupling.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class EngineKeyKind(Enum):
    """Value kind of an engine config key.

    The AgL semantics layer maps each kind to a concrete AgL type; the config
    layer only reads key names, so the kind is opaque to it.
    """

    BOOL = "bool"
    INT = "int"
    TEXT = "text"
    OPTION_TEXT = "option_text"
    OPTION_PATH = "option_path"
    OPTION_DURATION = "option_duration"
    AGENT = "agent"
    AGENT_SANDBOX = "agent_sandbox"


#: The kinds whose value is an optional string.
TEXT_OPTION_KINDS: frozenset[EngineKeyKind] = frozenset(
    (EngineKeyKind.OPTION_TEXT, EngineKeyKind.OPTION_PATH)
)

#: The kinds whose value is optional, which configuration gives as optional text.
OPTION_KINDS: frozenset[EngineKeyKind] = TEXT_OPTION_KINDS | {EngineKeyKind.OPTION_DURATION}


class EngineKeyConsumer(Enum):
    """Which side of the host boundary owns an engine key's live value.

    ``RUNTIME_LIVE``
        The AgL evaluator backs the key with a live interpreter field (the
        strict-json mode, the shell timeout), so a write takes effect
        inside the evaluator itself.
    ``HOST_CONSUMED``
        The key has no interpreter field; its value lives in a register for the
        host to read on demand.
    """

    RUNTIME_LIVE = "runtime_live"
    HOST_CONSUMED = "host_consumed"


@dataclass(frozen=True, slots=True)
class EngineKeySpec:
    """One engine key: its shape, host default, and relations.

    ``has_default`` distinguishes an absent host default from an ``Option`` default
    whose value is ``None``.

    ``register`` names a host register several keys share: a write to any of
    them repoints the same store, and the register's own on/off switch is the
    key whose ``name`` is that register. ``enables_register`` marks a key whose
    ``Some`` value implies the switch is on.
    ``non_negative`` marks an ``INT`` key whose negative value every surface rejects.
    """

    name: str
    kind: EngineKeyKind
    consumer: EngineKeyConsumer
    default: bool | int | None = None
    has_default: bool = True
    register: str | None = None
    enables_register: bool = False
    non_negative: bool = False
    doc: str = ""
    metavar: str | None = None


#: The register backing the trace destination, named after its on/off switch.
TRACE_REGISTER = "trace"

# Ordered catalog of every engine key.  This is the one place a key is declared;
# every projection below is derived from it.
ENGINE_KEYS: tuple[EngineKeySpec, ...] = (
    EngineKeySpec(
        "trace",
        EngineKeyKind.BOOL,
        EngineKeyConsumer.HOST_CONSUMED,
        default=False,
        register=TRACE_REGISTER,
        doc="Enable or disable trace logging.",
    ),
    EngineKeySpec(
        "strict-json",
        EngineKeyKind.BOOL,
        EngineKeyConsumer.RUNTIME_LIVE,
        default=False,
        doc="Strict or lenient agent JSON parsing.",
    ),
    EngineKeySpec(
        "agent",
        EngineKeyKind.AGENT,
        EngineKeyConsumer.HOST_CONSUMED,
        has_default=False,
        doc="Default agent (Agent value or command).",
        metavar="AGENT",
    ),
    EngineKeySpec(
        "sandbox",
        EngineKeyKind.AGENT_SANDBOX,
        EngineKeyConsumer.HOST_CONSUMED,
        has_default=False,
        doc="Default agent sandbox (AgentSandbox).",
        metavar="SANDBOX",
    ),
    EngineKeySpec(
        "trace-file",
        EngineKeyKind.OPTION_PATH,
        EngineKeyConsumer.HOST_CONSUMED,
        default=None,
        register=TRACE_REGISTER,
        enables_register=True,
        doc="Write the JSONL trace to PATH.",
    ),
    EngineKeySpec(
        "timeout",
        EngineKeyKind.OPTION_DURATION,
        EngineKeyConsumer.RUNTIME_LIVE,
        default=None,
        doc="Shell-command/agent idle timeout, or none.",
        metavar="DURATION",
    ),
    EngineKeySpec(
        "debug",
        EngineKeyKind.BOOL,
        EngineKeyConsumer.HOST_CONSUMED,
        default=False,
        doc="Debug mode.",
    ),
    EngineKeySpec(
        "parse-error-retries",
        EngineKeyKind.INT,
        EngineKeyConsumer.HOST_CONSUMED,
        default=4,
        non_negative=True,
        doc="Default parse-error-retries for ask.",
        metavar="N",
    ),
)

# Ordered projection for consumers that only need name -> value kind.
ENGINE_KEY_KINDS: tuple[tuple[str, EngineKeyKind], ...] = tuple(
    (spec.name, spec.kind) for spec in ENGINE_KEYS
)

TEXT_OPTION_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.kind in TEXT_OPTION_KINDS
)

OPTION_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.kind in OPTION_KINDS
)

# Closed set shared by configuration, AgL semantics, and deep IR validation.
ENGINE_KEY_NAMES: frozenset[str] = frozenset(spec.name for spec in ENGINE_KEYS)


def engine_keys_for(consumer: EngineKeyConsumer) -> frozenset[str]:
    return frozenset(spec.name for spec in ENGINE_KEYS if spec.consumer is consumer)


# Keys whose write applies a live effect inside the AgL evaluator.
RUNTIME_LIVE_ENGINE_KEYS: frozenset[str] = engine_keys_for(EngineKeyConsumer.RUNTIME_LIVE)

HOST_CONSUMED_ENGINE_KEYS: frozenset[str] = engine_keys_for(EngineKeyConsumer.HOST_CONSUMED)

# Keys whose values name ``builtin`` declarations' members: they decode over the standard
# declarations, which honors their attributes.
DECLARATION_VALUED_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name
    for spec in ENGINE_KEYS
    if spec.kind in (EngineKeyKind.AGENT, EngineKeyKind.AGENT_SANDBOX)
)

ENGINE_REGISTERS: tuple[str, ...] = tuple(
    sorted({spec.register for spec in ENGINE_KEYS if spec.register is not None})
)


def engine_keys_for_register(register: str) -> frozenset[str]:
    return frozenset(spec.name for spec in ENGINE_KEYS if spec.register == register)


#: The key pair backing the trace destination. A write to either repoints the
#: same trace store; see ``IrInterpreter._reconfigure_host_service``.
TRACE_ENGINE_KEYS: frozenset[str] = engine_keys_for_register(TRACE_REGISTER)

#: Keys whose ``Some`` value turns their register on; the register's own switch turns it off.
REGISTER_ENABLING_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.enables_register
)

_TRACE_ENABLING_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.register == TRACE_REGISTER and spec.enables_register
)

#: Keys whose text is a filesystem path, read as ``std/path`` reads one.
PATH_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.kind is EngineKeyKind.OPTION_PATH
)

NON_NEGATIVE_ENGINE_KEYS: frozenset[str] = frozenset(
    spec.name for spec in ENGINE_KEYS if spec.non_negative
)


def trace_write_implies_enabled(key: str, value_is_some: bool) -> bool:
    """Return whether a trace-register write also enables trace logging.

    A ``Some`` write to a key marked ``enables_register`` supplies a trace
    destination and therefore implies the ``trace`` switch is on.
    """
    return value_is_some and key in _TRACE_ENABLING_KEYS
