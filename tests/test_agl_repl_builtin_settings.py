"""Cross-entry persistence of ``std/config`` engine settings in the REPL.

AgL exposes the engine settings as ``builtin var`` declarations in the
``std/config`` stdlib module.  A REPL user reads a setting with
``std/config::KEY`` and writes it with ``std/config::KEY := VALUE`` after an
``import std/config``.  These tests assert that such writes persist across REPL
entries with full parity for all keys:

* reading a setting in a later entry reflects the most recent earlier write, and
* the runtime-live effects (strict-json parsing, shell-exec timeout)
  carry forward to later entries.

Agents are always mocked — no real agent is ever run.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.runtime.host_settings import HostSettingsPolicy
from agnette.agl.runtime.request import AgentRequest, AgentResponse
from agnette.agl.semantics.values import (
    BoolValue,
    DecimalValue,
    IntValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.core.process import ProcessCaptureResult
from tests._agl_helpers import (
    agent_value,
    engine_config_values,
)
from tests._agl_helpers import (
    eval_ok as _ok,
)
from tests._agl_helpers import (
    read_config_result as _read_result,
)
from tests._agl_helpers import (
    record_variant as _variant,
)
from tests._agl_helpers import (
    repl_session as _session,
)
from tests._agl_helpers import (
    unopened_repl_session as _unopened_session,
)
from tests._process_helpers import process_result
from tests._repl_helpers import trace_records

_STDLIB_ROOT = Path(__file__).resolve().parents[1] / "packages" / "stdlib"


def _copy_core_and_option(directory: Path) -> None:
    """Copy standard-library dependencies required by a custom ``std/config``."""
    for source in (_STDLIB_ROOT / "src").iterdir():
        if source.is_file() and source.name != "config.agl":
            copyfile(source, directory / source.name)
    config_path = directory / "config.agl"
    config = config_path.read_text(encoding="utf-8")
    additions = ""
    if "builtin var timeout" not in config:
        additions += "builtin var timeout: Option[decimal] = Option[decimal]::None\n"
    if "builtin var agent" not in config:
        additions += 'builtin var agent: Agent = AgentCommand("runner")\n'
    if "builtin var sandbox" not in config:
        additions += "builtin var sandbox: AgentSandbox = Disabled\n"
    if "builtin var parse-error-retries" not in config:
        additions += "builtin var parse-error-retries: int = 4\n"
    if additions:
        # An existing ``import std/prelude::{Option, ...}`` line may not yet
        # name every symbol a freshly added default needs: extend it in place
        # rather than adding a second, conflicting import of the same names.
        if "std/prelude::{Option" in config:
            config = config.replace(
                "std/prelude::{Option, Agent}",
                "std/prelude::{Option, Agent, AgentSandbox}",
            )
            imports = ""
        else:
            imports = "import std/prelude::{Option, Agent, AgentSandbox}\n"
        config_path.write_text(imports + config + additions, encoding="utf-8")


class _FencedAgent:
    """A fake ``AgentFn`` returning a fenced-JSON reply (lenient-only)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, request: AgentRequest) -> AgentResponse:
        self.calls += 1
        return AgentResponse(content="```json\n42\n```")


def _live_exec_timeout(session: ReplSession) -> float | None:
    """Return the idle timeout the next entry's ``exec`` hands the process boundary."""
    observed: list[float | None] = []

    def shell(
        args: list[str], *, idle_timeout: float | None = None, **_: object
    ) -> ProcessCaptureResult:
        observed.append(idle_timeout)
        return process_result()

    with patch("agnette.core.process.run_capture_result", side_effect=shell):
        _ok(session, 'import std/exec::*\nexec("true")')
    (timeout,) = observed
    return timeout


def _read(session: ReplSession, key: str) -> Value:
    """Import-and-read *key*, returning the read value of a later-entry read."""
    value = _read_result(session, key).value
    assert value is not None
    return value


def _assert_setting(session: ReplSession, key: str, expected: object) -> None:
    """Assert ``std/config::key`` reads as *expected*.

    A scalar setting compares directly.  An ``Option``/``Agent`` setting is
    given as a ``(variant, field, payload)`` triple, compared against the
    value's terminal variant name (see :func:`_variant`) and that field.
    """
    result = _read_result(session, key)
    if isinstance(expected, tuple):
        variant, field_name, payload = expected
        assert isinstance(result.value, RecordValue)
        assert result.descriptors is not None
        assert _variant(result.value, result.descriptors) == variant
        assert result.value.fields[field_name] == payload
    else:
        assert result.value == expected


# ---------------------------------------------------------------------------
# Cross-entry persistence for each key
# ---------------------------------------------------------------------------


# Per key: a value a program writes, and what a later entry then reads.
_PERSISTED_WRITES: dict[str, tuple[str, object]] = {
    "strict-json": ("true", BoolValue(True)),
    "timeout": ("Some(45)", ("Some", "value", DecimalValue(Decimal("45")))),
    "trace": ("true", BoolValue(True)),
    "trace-file": ('Some("trace.jsonl")', ("Some", "value", TextValue("trace.jsonl"))),
    "agent": ('AgentCommand("scripted")', ("AgentCommand", "command", TextValue("scripted"))),
    "debug": ("true", BoolValue(True)),
    "parse-error-retries": ("7", IntValue(7)),
}


def _write(session: ReplSession, written: Mapping[str, str]) -> None:
    """Write each ``std/config`` setting of *written* in an entry of its own."""
    for key, value in written.items():
        _ok(session, f"std/config::{key} := {value}")


class TestCrossEntryPersistence:
    """A write in entry N is visible to a read two entries later (N+2)."""

    def test_writes_persist_two_entries_later(self) -> None:
        s = _session()
        _ok(s, "import std/config")
        _write(s, {key: written for key, (written, _) in _PERSISTED_WRITES.items()})
        _ok(s, "let unrelated = 1")
        for key, (_, expected) in _PERSISTED_WRITES.items():
            _assert_setting(s, key, expected)


# ---------------------------------------------------------------------------
# Runtime-live effect carry-forward
# ---------------------------------------------------------------------------


class TestRuntimeLiveEffectCarryForward:
    """The shell-exec timeout and strict-json parsing effects apply in later entries."""

    def test_timeout_write_retains_the_live_shell_exec_timeout(self) -> None:
        s = _session()
        _ok(s, "import std/config")
        _ok(s, "std/config::timeout := Some(45)")
        _ok(s, "let unrelated = 1")
        # The written timeout is retained as the live shell-exec timeout.
        assert _live_exec_timeout(s) == 45.0

    def test_strict_json_write_makes_later_ask_strict(self) -> None:
        agent = _FencedAgent()
        s = _session(agent_dispatcher=agent)
        # Confirm the fenced reply parses in the default (lenient) mode.
        r_lenient = _ok(s, 'let a: int = ask """how many"""')
        assert r_lenient.value == IntValue(42)

        _ok(s, "import std/config")
        _ok(s, "std/config::strict-json := true")
        _ok(s, "let unrelated = 1")
        # In strict mode the fenced reply is rejected in a later entry.
        result = s.eval_entry('let b: int = ask """how many"""')
        assert not result.ok
        assert result.error is not None
        assert "AgentParseError" in result.error.type_name


# ---------------------------------------------------------------------------
# Defaults and seeding
# ---------------------------------------------------------------------------


class TestDefaultsAndSeeding:
    """A session that never writes ``std/config`` reads the engine defaults."""

    def test_host_seeds_override_declared_defaults_and_survive_reset(
        self, declared_defaults_stdlib: Path
    ) -> None:
        """A reset restores a host seed, even a false one, and a declared default, together."""
        s = _session(
            stdlib_root=declared_defaults_stdlib,
            engine_base=engine_config_values({"strict-json": False, "timeout": "5s"}),
        )

        _ok(s, "import std/config")
        assert _read(s, "strict-json") == BoolValue(False)
        _ok(s, "let unrelated = 1")
        assert _read(s, "strict-json") == BoolValue(False)

        _write(
            s, {"strict-json": "true", "timeout": "Some(9)", "trace-file": 'Some("written.jsonl")'}
        )
        assert _read(s, "strict-json") == BoolValue(True)

        s.reset()

        assert _live_exec_timeout(s) == 5.0
        _ok(s, "import std/config")
        assert _read(s, "strict-json") == BoolValue(False)
        _assert_setting(s, "trace-file", ("Some", "value", TextValue("declared.jsonl")))

    def test_unwritten_agent_declaration_survives_later_entries(self) -> None:
        """An unseeded, unwritten ``agent`` keeps its declared value.

        ``std/config`` is linked once, so only the first entry carries its
        ``builtin var`` initializer; later entries must read the value the
        session carried forward rather than losing it or inventing one.
        """
        s = _session()
        _ok(s, "import std/config")
        _ok(s, "let unrelated = 1")

        result = _read_result(s, "agent")

        assert isinstance(result.value, RecordValue)
        assert result.descriptors is not None
        assert _variant(result.value, result.descriptors) == "AgentPi"

    def test_host_timeout_seed_round_trips_without_disabling_live_timeout(self) -> None:
        """The host seed is synthesized from the driver argument, and survives a source write."""
        seeded = ("Some", "value", DecimalValue(Decimal("0.0000001")))
        s = _session(shell_exec_timeout=0.0000001)
        _ok(s, "import std/config")
        _assert_setting(s, "timeout", seeded)
        _ok(s, "std/config::timeout := std/config::timeout")
        assert _live_exec_timeout(s) == 0.0000001

        _ok(s, "std/config::timeout := Some(99)")
        s.reset()
        _ok(s, "import std/config")
        _assert_setting(s, "timeout", seeded)
        assert _live_exec_timeout(s) == 0.0000001


@pytest.fixture(scope="module")
def declared_defaults_stdlib(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A standard library whose ``std/config`` declares a distinct default per key.

    Built once and never written to afterwards, so every test that opens a
    session over it reads the same declarations and reuses the same checked
    bootstrap image.  Each test still gets its own session, so no session
    state crosses between them.
    """
    stdlib_root = tmp_path_factory.mktemp("declared-defaults") / "stdlib"
    config_path = stdlib_root / "src" / "config.agl"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "import std/prelude::*\n"
        'builtin var agent: Agent = AgentCommand("declared")\n'
        "builtin var strict-json: bool = true\n"
        "builtin var timeout: Option[decimal] = Option[decimal]::Some(2)\n"
        "builtin var trace: bool = true\n"
        'builtin var trace-file: Option[text] = Option[text]::Some("declared.jsonl")\n'
        "builtin var debug: bool = true\n"
        "builtin var parse-error-retries: int = 9\n",
        encoding="utf-8",
    )
    _copy_core_and_option(config_path.parent)
    return stdlib_root


# Per key: what a program writes over the host seed, and what a reset restores.
_HOST_SEED_PRECEDENCE: dict[str, tuple[str, object]] = {
    "timeout": ("Some(99)", ("Some", "value", DecimalValue(Decimal("3")))),
    "trace": ("false", BoolValue(True)),
    "trace-file": ('Some("written.jsonl")', ("Some", "value", TextValue("host.jsonl"))),
    "agent": ('AgentCommand("written")', ("AgentCommand", "command", TextValue("host"))),
    "debug": ("false", BoolValue(True)),
    "parse-error-retries": ("8", IntValue(3)),
}


class TestResetHostSeedPrecedence:
    """A host-seeded key's ``:reset`` restores the host seed, discarding a source write.

    ``strict-json`` (including a falsy ``False`` host seed) and the seed
    synthesized from a driver argument are pinned in :class:`TestDefaultsAndSeeding`.
    """

    def test_host_seeds_survive_source_writes(self) -> None:
        seeds = engine_config_values(
            {
                "timeout": "3s",
                "trace": True,
                "trace-file": "host.jsonl",
                "debug": True,
                "parse-error-retries": 3,
            }
        )
        seeds["agent"] = agent_value("AgentCommand", command="host")
        s = _session(engine_base=seeds)
        _ok(s, "import std/config")
        _write(s, {key: written for key, (written, _) in _HOST_SEED_PRECEDENCE.items()})
        s.reset()
        _ok(s, "import std/config")
        for key, (_, expected) in _HOST_SEED_PRECEDENCE.items():
            _assert_setting(s, key, expected)


class TestSeedGovernsRuntimeEffectOverDriverArgument:
    """A disagreeing seed governs what an entry actually does, not just what it reads.

    ``strict-json`` reaches the session through both the typed ``engine_base``
    seed mapping and a raw constructor argument. The seed wins, and this test
    observes that where a user does: the JSON parsing mode an ``ask`` reply is
    held to. It first pins the disagreeing argument's own effect on a session
    that has no seed, so the seeded case demonstrably discriminates between the
    two channels.
    """

    def test_lenient_seed_keeps_a_fenced_reply_parseable_despite_a_strict_json_argument(
        self,
    ) -> None:
        # No seed: the argument alone makes the fenced reply unparseable.
        argument_only = _session(
            stdlib_root=_STDLIB_ROOT,
            agent_dispatcher=_FencedAgent(),
            default_strict_json=True,
        )
        strict_result = argument_only.eval_entry('let a: int = ask """how many"""')
        assert not strict_result.ok
        assert strict_result.error is not None
        assert "AgentParseError" in strict_result.error.type_name

        # The same argument, now contradicted by a lenient seed: the reply parses.
        s = _session(
            stdlib_root=_STDLIB_ROOT,
            agent_dispatcher=_FencedAgent(),
            default_strict_json=True,
            engine_base=engine_config_values({"strict-json": False}),
        )
        assert _ok(s, 'let a: int = ask """how many"""').value == IntValue(42)


# Per key: what a program writes over the declared default, and what a reset restores.
_DECLARED_DEFAULT_PRECEDENCE: dict[str, tuple[str, object]] = {
    "strict-json": ("false", BoolValue(True)),
    "timeout": ("Some(99)", ("Some", "value", DecimalValue(Decimal("2")))),
    "trace": ("false", BoolValue(True)),
    "trace-file": ('Some("written.jsonl")', ("Some", "value", TextValue("declared.jsonl"))),
    "agent": ('AgentCommand("written")', ("AgentCommand", "command", TextValue("declared"))),
    "debug": ("false", BoolValue(True)),
    "parse-error-retries": ("8", IntValue(9)),
}


class TestResetDeclaredDefaultPrecedence:
    """An unseeded key's ``:reset`` restores ``std/config``'s declared default.

    Each case writes a value that differs from BOTH the declared default and
    any host-side floor, so a wrong precedence (falling through to a host
    floor instead of the declaration) would be caught.
    """

    def test_declared_defaults_survive_source_writes(self, declared_defaults_stdlib: Path) -> None:
        """A reset also reapplies the strict-json parsing and exec timeout of later entries."""
        s = _session(stdlib_root=declared_defaults_stdlib, agent_dispatcher=_FencedAgent())
        _ok(s, "import std/config")
        assert _read(s, "strict-json") == BoolValue(True)
        _write(s, {key: written for key, (written, _) in _DECLARED_DEFAULT_PRECEDENCE.items()})
        assert _live_exec_timeout(s) == 99.0
        assert _ok(s, 'let lenient: int = ask """how many"""').value == IntValue(42)

        s.reset()

        assert _live_exec_timeout(s) == 2.0
        result = s.eval_entry('let strict: int = ask """how many"""')
        assert result.error is not None
        assert "AgentParseError" in result.error.type_name
        _ok(s, "import std/config")
        for key, (_, expected) in _DECLARED_DEFAULT_PRECEDENCE.items():
            _assert_setting(s, key, expected)


class TestResetSeedWinsOverDriverArgument:
    """``:reset`` restores the seed value, not the ``ReplSession`` driver argument.

    ``strict-json`` and ``timeout`` reach the session twice: once as an explicit
    seed value and once as a driver argument (``default_strict_json`` /
    ``shell_exec_timeout``) that is only a fallback for an unseeded key.  The
    hosting command derives both from the same resolved configuration, so they
    agree there; these tests deliberately make them disagree to pin which one
    ``:reset`` restores.  The seed must win, so that a reset session's live
    interpreter setting agrees with the register a later entry reads.
    """

    def test_strict_json_seed_wins_over_the_driver_argument(self) -> None:
        s = _session(
            stdlib_root=_STDLIB_ROOT,
            default_strict_json=True,
            engine_base=engine_config_values({"strict-json": False}),
        )
        _ok(s, "import std/config")
        assert _read(s, "strict-json") == BoolValue(False)
        _ok(s, "std/config::strict-json := true")
        s.reset()
        _ok(s, "import std/config")
        assert _read(s, "strict-json") == BoolValue(False)

    def test_timeout_seed_wins_over_the_driver_argument(self) -> None:
        s = _session(shell_exec_timeout=30.0, engine_base=engine_config_values({"timeout": "5s"}))
        assert _live_exec_timeout(s) == 5.0
        _ok(s, "import std/config")
        _ok(s, "std/config::timeout := Some(99)")
        s.reset()
        assert _live_exec_timeout(s) == 5.0
        _ok(s, "import std/config")
        _assert_setting(s, "timeout", ("Some", "value", DecimalValue(Decimal("5"))))

    def test_timeout_seeded_as_none_disables_the_timeout_across_reset(self) -> None:
        # An empty ``Option`` is an explicit "no timeout" control, so it must
        # not fall back to the ``shell_exec_timeout`` driver argument.
        s = _session(
            stdlib_root=_STDLIB_ROOT,
            shell_exec_timeout=30.0,
            engine_base=engine_config_values({"timeout": None}),
        )
        _ok(s, "import std/config")
        assert _live_exec_timeout(s) is None
        _ok(s, "std/config::timeout := Some(99)")
        s.reset()
        assert _live_exec_timeout(s) is None
        _ok(s, "import std/config")
        result = _read_result(s, "timeout")
        assert isinstance(result.value, RecordValue)
        assert result.descriptors is not None
        assert _variant(result.value, result.descriptors) == "None"


# ---------------------------------------------------------------------------
# Partial-failure discipline
# ---------------------------------------------------------------------------


class TestPartialFailureDiscipline:
    """Setting writes completed before a runtime failure remain persistent."""

    def test_runtime_live_write_before_failure_persists(self) -> None:
        s = _session()
        _ok(s, "import std/config")
        result = s.eval_entry("std/config::strict-json := true\nlet z: decimal = 1 / 0")
        assert not result.ok
        assert _read(s, "strict-json") == BoolValue(True)


class TestLiveHostReconfiguration:
    def test_info_show_reconfigures_trace_immediately(self, tmp_path: Path) -> None:
        trace_path = tmp_path / "trace.jsonl"
        policy = HostSettingsPolicy(
            resolve_trace_path=lambda enabled, trace_file: (
                Path(trace_file) if enabled or trace_file is not None else None
            ),
        )
        s = _session(host_settings_policy=policy)
        _ok(s, "import std/config")
        _ok(s, "record Thing\n  n: int\nlet item = Thing(n = 1)")
        _ok(
            s,
            f'''instance Show[Thing]
  def show(self) =
    std/config::trace-file := Some("{trace_path}")
    "shown"''',
        )
        assert s.info_of("item") is not None
        assert trace_path.exists()

    def test_trace_file_write_repoints_later_repl_entries_until_reset(self, tmp_path: Path) -> None:
        trace_path = tmp_path / "trace.jsonl"
        policy = HostSettingsPolicy(
            resolve_trace_path=lambda enabled, trace_file: (
                Path(trace_file) if enabled or trace_file is not None else None
            ),
        )
        first_path = tmp_path / "first.jsonl"
        s = _session(
            host_settings_policy=policy,
            trace_path=first_path,
            engine_base=engine_config_values({"trace-file": str(first_path)}),
        )
        _ok(s, "import std/config")
        _ok(s, f'std/config::trace-file := Some("{trace_path}")')
        before = trace_records(first_path)
        _ok(s, 'print "later"')

        kinds = [record["kind"] for record in trace_records(trace_path)]
        assert kinds[-3:] == ["run_start", "print", "run_end"]
        assert trace_records(first_path) == before

        s.reset()
        written = trace_records(trace_path)
        _ok(s, 'print "after"')
        assert trace_records(trace_path) == written
        assert [record["kind"] for record in trace_records(first_path)[len(before) :]] == [
            "run_start",
            "print",
            "run_end",
        ]

    def test_trace_false_settles_into_no_trace_for_later_entries(self, tmp_path: Path) -> None:
        """A deliberate ``trace := false`` keeps later entries untraced."""
        trace_path = tmp_path / "trace.jsonl"
        policy = HostSettingsPolicy(
            resolve_trace_path=lambda enabled, trace_file: (
                (Path(trace_file) if trace_file is not None else trace_path) if enabled else None
            ),
        )
        s = _session(host_settings_policy=policy, trace_path=trace_path)
        _ok(s, "import std/config")
        _ok(s, "std/config::trace := true")
        _ok(s, 'print "traced"')
        _ok(s, "std/config::trace := false")

        _ok(s, 'print "untraced"')
        text = trace_path.read_text(encoding="utf-8")
        assert '"rendered": "traced"' in text
        assert "untraced" not in text


# ---------------------------------------------------------------------------
# Host-supplied agent seed (--agent / [exec] agent)
# ---------------------------------------------------------------------------


class TestAgentSeedThreading:
    """A decoded ``agent`` seed behaves like any other typed engine seed.

    ``--agent``/``[exec] agent`` decode into the same typed
    ``Value`` seed every other engine key uses (see
    ``cli_support.engine_seeds``), so these tests seed ``engine_base``
    directly.
    """

    def test_seed_persists_until_a_source_write_overrides_it(self) -> None:
        s = _unopened_session(
            engine_base={"agent": agent_value("AgentCommand", command="overridden")}
        )
        _ok(s, "import std/config")
        _assert_setting(s, "agent", ("AgentCommand", "command", TextValue("overridden")))
        initial = _read_result(s, "agent")
        assert isinstance(initial.value, RecordValue)
        assert initial.descriptors is not None
        assert initial.descriptors.nominals[initial.value.nominal].display_name == (
            "Agent::AgentCommand"
        )

        _ok(s, "let unrelated = 1")
        _assert_setting(s, "agent", ("AgentCommand", "command", TextValue("overridden")))

        _ok(s, 'std/config::agent := AgentClaude("haiku", "low")')
        _assert_setting(s, "agent", ("AgentClaude", "model", TextValue("haiku")))

    def test_malformed_command_text_is_rejected_at_the_first_entry(self) -> None:
        """A well-typed seed whose command text does not shell-split fails eagerly.

        A typed seed carries no source text to type-check -- it is validated
        the moment the first entry's interpreter is constructed, whether or
        not that entry ever imports ``std/config`` (mirrors
        ``tests/test_agl_pipeline_parse_entry.py``'s
        ``TestMalformedAgentCommandAtConstruction``).
        """
        s = ReplSession(
            stdlib_root=_STDLIB_ROOT,
            default_stdlib=False,
            engine_base={"agent": agent_value("AgentCommand", command="nonexistent-bin -p 'oops")},
        )

        result = s.eval_entry("1 + 1")
        assert not result.ok
        assert result.diagnostics
        assert result.error is None
