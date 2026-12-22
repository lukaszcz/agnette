"""Effects refused by a host session given a ``TestContext``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import NoReturn

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.pipeline import RunError, exception_value_to_run_error
from agnette.agl.runtime import test_context, test_sessions
from agnette.agl.runtime.externs import ExternRegistry
from agnette.agl.runtime.host_session import HostSession
from agnette.agl.semantics.exceptions import AglRaise
from agnette.core.record_log import read_records
from tests._agl_helpers import prepare_inline_code
from tests._http_helpers import install as install_http
from tests.agl.ir_harness import write_companion_file
from tests.agl.isolated_runner import run_callable


class _Untouchable:
    """A process or transport factory that fails the test on any use."""

    def __call__(self, *args: object, **kwargs: object) -> NoReturn:
        pytest.fail("a backend process was started in a test")


def _run(
    source: str, log: Path, *, testing: bool = True, entry_path: Path | None = None
) -> RunError | None:
    """Run *source* on a test's host session and return its uncaught exception, if any."""
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    prepared = prepare_inline_code(source, entry_path=entry_path)
    discovery = driver.discover_programs(prepared)
    [entry] = [program for program in discovery.programs if program.module.is_entry]
    preflight = driver.preflight_arguments(prepared, entry, compiled=discovery.compiled)
    executable = preflight.executable
    assert executable is not None, preflight.result.diagnostics
    host = HostSession(
        test_sessions.TestSessionHost(),
        fallback_debug=lambda: False,
        tests=test_context.TestContext(log) if testing else None,
    )
    # Companions as the driver wires them, which only its own interpreter run does.
    descriptors = ValueDescriptors.from_program(executable)
    registry = ExternRegistry()
    registry.set_nominals(
        dict(descriptors.nominals),
        functions=descriptors.functions,
        exception_field_encodes=descriptors.exception_field_encodes,
    )
    for module_id, companion in prepared.companion_paths.items():
        if companion is not None:
            registry.load_companion(module_id, companion)
    interpreter = IrInterpreter(executable, host=host, extern_registry=registry)
    with host.owned():
        try:
            interpreter.run(program_symbol=executable.program_symbols[entry.node_id])
        except AglRaise as raised:
            return exception_value_to_run_error(
                raised.exc,
                nominals=executable.nominals,
                exception_field_encodes=executable.exception_field_encodes,
            )
    return None


def _records(log: Path) -> list[dict[str, object]]:
    return [json.loads(record) for record in read_records(log)]


@pytest.fixture
def no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", _Untouchable())
    install_http(monkeypatch, [])


_AGENT_EFFECTS = {
    "ask": ("", 'ask("hi")'),
    "typed_ask": ("", 'ask::[int]("hi")'),
    "unit_ask": ("", 'ask::[unit]("hi")'),
    "agent_ask": ("", 'AgentClaude("sonnet").ask("hi")'),
    "default_session_ask": ("", 'Session::default().ask("hi")'),
    "opened_session_ask": ("", 'Session::open(AgentClaude("sonnet")).ask("hi")'),
    "session_chat": ("", 'Session::default().chat("hi")'),
    "agent_chat": ("", 'AgentClaude("sonnet").chat("hi")'),
    "std_agent_chat": ("import std/agent\n", 'std/agent::chat("hi")'),
}
_HTTP_EFFECTS = {
    "get": ("import std/http\n", 'http::get("https://example.invalid/")'),
    "try_get": ("import std/http\n", 'http::try-get("https://example.invalid/")'),
    "client_download": (
        "import std/http\n",
        'http::client().download("https://example.invalid/", "out")',
    ),
}
_EFFECTS = [
    pytest.param(kind, imports, call, id=name)
    for kind, effects in (("agent", _AGENT_EFFECTS), ("http", _HTTP_EFFECTS))
    for name, (imports, call) in effects.items()
]


@pytest.mark.usefixtures("no_backend")
@pytest.mark.parametrize(("kind", "imports", "call"), _EFFECTS)
def test_an_effect_is_refused_and_recorded(
    kind: str, imports: str, call: str, tmp_path: Path
) -> None:
    log = tmp_path / "blocked"

    error = _run(f"{imports}print 1\nlet _ = {call}\n", log)

    assert error is not None
    assert error.type_name == "BlockedEffectError"
    [record] = _records(log)
    assert record["kind"] == kind
    assert record["message"] == error.fields["message"]
    location = record["location"]
    assert isinstance(location, dict)
    assert location["line"] == imports.count("\n") + 2


@pytest.mark.usefixtures("no_backend")
@pytest.mark.parametrize(("kind", "imports", "call"), _EFFECTS)
def test_a_caught_refusal_is_still_recorded(
    kind: str, imports: str, call: str, tmp_path: Path
) -> None:
    log = tmp_path / "blocked"
    source = f"""{imports}def attempt() -> unit =
  try
    let _ = {call}
  catch BlockedEffectError =>
    print "caught"

attempt()
attempt()
"""

    assert _run(source, log) is None

    assert [record["kind"] for record in _records(log)] == [kind, kind]


@pytest.mark.usefixtures("no_backend")
def test_a_refusal_inside_a_standard_function_is_located_at_the_users_call(tmp_path: Path) -> None:
    log = tmp_path / "blocked"
    source = """import std/http
import std/test::raised

def fetch() -> http::Response = http::get("https://example.invalid/")

let caught = raised(fetch)
print "%{caught is BlockedEffectError}"
"""

    assert _run(source, log) is None

    [record] = _records(log)
    location = record["location"]
    assert isinstance(location, dict)
    assert location["line"] == 4


@pytest.mark.usefixtures("no_backend")
def test_sessions_open_fork_reset_and_close_without_a_backend(tmp_path: Path) -> None:
    log = tmp_path / "blocked"
    source = """let opened = Session::open(AgentCodex(), name = "work")
let forked = opened.fork()
forked.reset()
opened.close()
forked.close()
Session::default().reset()
Session::default().close()
print "done"
"""

    assert _run(source, log) is None

    assert _records(log) == []


@pytest.mark.usefixtures("no_backend")
def test_a_closed_session_stays_closed(tmp_path: Path, no_backend: pytest.MonkeyPatch) -> None:
    source = """let opened = Session::open(AgentCodex())
opened.close()
opened.reset()
"""

    error = _run(source, tmp_path / "blocked")

    assert error is not None
    assert error.type_name == "SessionError"


_PROBE = "extern def probe() -> bool\nprint probe()\n"
_PROBE_COMPANION = "from agl import runtime\n\ndef probe():\n    return runtime.tests is not None\n"


@pytest.mark.parametrize("testing", [False, True])
def test_companions_see_the_context_only_in_a_test(
    testing: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = tmp_path / "entry.agl"
    entry.write_text(_PROBE)
    write_companion_file(tmp_path, "entry", _PROBE_COMPANION)

    error = _run(_PROBE, tmp_path / "blocked", testing=testing, entry_path=entry)

    assert error is None
    assert capsys.readouterr().out == ("true\n" if testing else "false\n")


_FORKING = """import std/http
import std/ps

def prompt() -> unit =
  try
    let _ = ask("hi")
  catch BlockedEffectError =>
    ()

def fetch() -> unit =
  try
    let _ = http::get("https://example.invalid/")
  catch BlockedEffectError =>
    ()

ps::wait(ps::fork(prompt))
ps::wait(ps::fork(fetch))
"""


def _refuse_in_forks(workdir: Path) -> list[object]:
    error = _run(_FORKING, workdir / "blocked")
    return [error is None, [record["kind"] for record in _records(workdir / "blocked")]]


def test_a_refusal_in_a_forked_process_is_recorded(tmp_path: Path) -> None:
    assert run_callable(_refuse_in_forks, tmp_path).value == [True, ["agent", "http"]]


@pytest.mark.usefixtures("no_backend")
@pytest.mark.parametrize(
    "imports", ["", "import std/test\n", "import std/test::raised\n", "import std/test::*\n"]
)
def test_a_refusal_is_known_by_name_whatever_is_imported(
    imports: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = f"""{imports}try
  let _ = ask("hi")
catch BlockedEffectError =>
  print "caught"
try
  let _ = ask("hi")
catch Exception as e =>
  print "%{{e is BlockedEffectError}}"
"""

    assert _run(source, tmp_path / "blocked") is None

    assert capsys.readouterr().out == "caught\ntrue\n"


def test_the_shell_is_real_in_a_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "blocked"

    assert _run('let out: text = exec "printf done"\nprint out\n', log) is None

    assert capsys.readouterr().out == "done\n"
    assert test_context.TestContext(log).refusal(test_context.EffectKind.SHELL) is None
    assert _records(log) == []


@pytest.mark.usefixtures("no_backend")
def test_std_test_names_the_refusal_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = """import std/test

try
  let _ = ask("hi")
catch Exception as e =>
  print "%{e is std/test::BlockedEffectError}"
"""

    assert _run(source, tmp_path / "blocked") is None

    assert capsys.readouterr().out == "true\n"
