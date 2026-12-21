"""Effects refused by a host session given a ``TestContext``."""

from __future__ import annotations

import json
import subprocess
from functools import partial
from pathlib import Path
from typing import NoReturn

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.eval import ir_interpreter
from agnette.agl.pipeline import RunResult
from agnette.agl.runtime import test_context
from agnette.agl.runtime.host_session import HostSession
from agnette.core.record_log import read_records
from tests._agl_helpers import run_inline_code
from tests._http_helpers import install as install_http
from tests.agl.ir_harness import write_companion_file
from tests.agl.isolated_runner import run_callable


class _Untouchable:
    """A host service that fails the test on any use."""

    def __getattr__(self, name: str) -> NoReturn:
        pytest.fail(f"the host's {name} was used in a test")

    def __call__(self, *args: object) -> NoReturn:
        pytest.fail("a host service was used in a test")


def _run(
    source: str, log: Path, patch: pytest.MonkeyPatch, *, entry_path: Path | None = None
) -> RunResult:
    context = test_context.TestContext(log)
    patch.setattr(ir_interpreter, "HostSession", partial(HostSession, tests=context))
    untouched = _Untouchable()
    driver = PipelineDriver(
        session_host=untouched,
        agent_dispatcher=untouched,
        get_sandbox_context=untouched,
        resolve_agent_spec=untouched,
        resolve_agent_sandbox=untouched,
    )
    return run_inline_code(driver, source, entry_path=entry_path)


def _records(log: Path) -> list[dict[str, object]]:
    return [json.loads(record) for record in read_records(log)]


@pytest.fixture
def no_backend(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(subprocess, "Popen", _Untouchable())
    install_http(monkeypatch, [])
    return monkeypatch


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


@pytest.mark.parametrize(("kind", "imports", "call"), _EFFECTS)
def test_an_effect_is_refused_and_recorded(
    kind: str, imports: str, call: str, tmp_path: Path, no_backend: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "blocked"

    result = _run(f"{imports}print 1\nlet _ = {call}\n", log, no_backend)

    assert result.error is not None
    assert result.error.type_name == "BlockedEffectError"
    [record] = _records(log)
    assert record["kind"] == kind
    assert record["message"] == result.error.fields["message"]
    location = record["location"]
    assert isinstance(location, dict)
    assert location["line"] == imports.count("\n") + 2


@pytest.mark.parametrize(("kind", "imports", "call"), _EFFECTS)
def test_a_caught_refusal_is_still_recorded(
    kind: str, imports: str, call: str, tmp_path: Path, no_backend: pytest.MonkeyPatch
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

    result = _run(source, log, no_backend)

    assert result.ok, result
    assert [record["kind"] for record in _records(log)] == [kind, kind]


def test_a_refusal_inside_a_standard_function_is_located_at_the_users_call(
    tmp_path: Path, no_backend: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "blocked"
    source = """import std/http
import std/test::raised

def fetch() -> http::Response = http::get("https://example.invalid/")

let caught = raised(fetch)
print "%{caught is BlockedEffectError}"
"""

    result = _run(source, log, no_backend)

    assert result.ok, result
    [record] = _records(log)
    location = record["location"]
    assert isinstance(location, dict)
    assert location["line"] == 4


def test_sessions_open_fork_reset_and_close_without_a_backend(
    tmp_path: Path, no_backend: pytest.MonkeyPatch
) -> None:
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

    result = _run(source, log, no_backend)

    assert result.ok, result
    assert _records(log) == []


def test_a_closed_session_stays_closed(tmp_path: Path, no_backend: pytest.MonkeyPatch) -> None:
    source = """let opened = Session::open(AgentCodex())
opened.close()
opened.reset()
"""

    result = _run(source, tmp_path / "blocked", no_backend)

    assert result.error is not None
    assert result.error.type_name == "SessionError"


_PROBE = "extern def probe() -> bool\nprint probe()\n"
_PROBE_COMPANION = "from agl import runtime\n\ndef probe():\n    return runtime.tests is not None\n"


@pytest.mark.parametrize("testing", [False, True])
def test_companions_see_the_context_only_in_a_test(
    testing: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = tmp_path / "entry.agl"
    entry.write_text(_PROBE)
    write_companion_file(tmp_path, "entry", _PROBE_COMPANION)

    if testing:
        result = _run(_PROBE, tmp_path / "blocked", monkeypatch, entry_path=entry)
    else:
        driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
        result = run_inline_code(driver, _PROBE, entry_path=entry)

    assert result.ok, result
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
    with pytest.MonkeyPatch.context() as patch:
        result = _run(_FORKING, workdir / "blocked", patch)
    return [result.ok, [record["kind"] for record in _records(workdir / "blocked")]]


def test_a_refusal_in_a_forked_process_is_recorded(tmp_path: Path) -> None:
    assert run_callable(_refuse_in_forks, tmp_path).value == [True, ["agent", "http"]]


@pytest.mark.parametrize(
    "imports", ["", "import std/test\n", "import std/test::raised\n", "import std/test::*\n"]
)
def test_a_refusal_is_known_by_name_whatever_is_imported(
    imports: str,
    tmp_path: Path,
    no_backend: pytest.MonkeyPatch,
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

    result = _run(source, tmp_path / "blocked", no_backend)

    assert result.ok, result
    assert capsys.readouterr().out == "caught\ntrue\n"


def test_the_shell_is_real_in_a_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "blocked"
    context = test_context.TestContext(log)

    result = _run('let out: text = exec "printf done"\nprint out\n', log, monkeypatch)

    assert result.ok, result
    assert capsys.readouterr().out == "done\n"
    assert context.refusal(test_context.EffectKind.SHELL) is None
    assert _records(log) == []
