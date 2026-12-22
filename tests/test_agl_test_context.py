"""Effects refused by a host session given a ``TestContext``."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from typing import NoReturn

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.pipeline import RunError
from agnette.agl.runtime import test_context
from agnette.core.record_log import read_records
from tests._agl_helpers import agl_roots
from tests._http_helpers import install as install_http
from tests.agl.ir_harness import write_companion_file
from tests.agl.isolated_runner import run_callable


class _Untouchable:
    """A process or transport factory that fails the test on any use."""

    def __call__(self, *args: object, **kwargs: object) -> NoReturn:
        pytest.fail("a backend process was started in a test")


def _run(body: str, log: Path, *, header: str = "", testing: bool = True) -> RunError | None:
    """Run *body* below *header* and return its uncaught exception, if any.

    With *testing*, *body* is a test's, run on a test's host session; otherwise a program's.
    """
    entry = log.parent / "entry.agl"
    declaration = "@test\ndef check" if testing else "program def main"
    source = f"{header}{declaration}() -> unit =\n{textwrap.indent(body, '  ')}"
    entry.write_text(source)
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    prepared = PipelineDriver.prepare_program(source, entry_path=entry, roots=agl_roots(log.parent))
    if not testing:
        result = driver.run_prepared(prepared, select_default_program=True)
    else:
        suite = driver.discover_tests(prepared)
        assert suite.diagnostics == ()
        [test] = suite.tests
        result = driver.run_test(suite, test, context=test_context.TestContext(log))
    assert result.diagnostics == []
    return result.error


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

    error = _run(f"print 1\nlet _ = {call}\n", log, header=imports)

    assert error is not None
    assert error.type_name == "BlockedEffectError"
    [record] = _records(log)
    assert record["kind"] == kind
    assert record["message"] == error.fields["message"]
    location = record["location"]
    assert isinstance(location, dict)
    lines = (tmp_path / "entry.agl").read_text().splitlines()
    line = f"  let _ = {call}"
    assert (location["line"], location["column"]) == (lines.index(line) + 1, line.index(call) + 1)


@pytest.mark.usefixtures("no_backend")
@pytest.mark.parametrize(("kind", "imports", "call"), _EFFECTS)
def test_a_caught_refusal_is_still_recorded(
    kind: str, imports: str, call: str, tmp_path: Path
) -> None:
    log = tmp_path / "blocked"
    header = f"""{imports}def attempt() -> unit =
  try
    let _ = {call}
  catch BlockedEffectError =>
    print "caught"

"""

    assert _run("attempt()\nattempt()\n", log, header=header) is None

    assert [record["kind"] for record in _records(log)] == [kind, kind]


@pytest.mark.usefixtures("no_backend")
def test_a_refusal_inside_a_standard_function_is_located_at_the_users_call(tmp_path: Path) -> None:
    log = tmp_path / "blocked"
    header = """import std/http
import std/test::raised

def fetch() -> http::Response = http::get("https://example.invalid/")

"""
    body = """let caught = raised(fetch)
print "%{caught is BlockedEffectError}"
"""

    assert _run(body, log, header=header) is None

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


_PROBE = "extern def probe() -> bool\n\n"
_PROBE_COMPANION = "from agl import runtime\n\ndef probe():\n    return runtime.tests is not None\n"


@pytest.mark.parametrize("testing", [False, True])
def test_companions_see_the_context_only_in_a_test(
    testing: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_companion_file(tmp_path, "entry", _PROBE_COMPANION)

    error = _run("print probe()\n", tmp_path / "blocked", header=_PROBE, testing=testing)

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

"""
_FORKS = "ps::wait(ps::fork(prompt))\nps::wait(ps::fork(fetch))\n"


def _refuse_in_forks(workdir: Path) -> list[object]:
    error = _run(_FORKS, workdir / "blocked", header=_FORKING)
    records = _records(workdir / "blocked")
    lines = (workdir / "entry.agl").read_text().splitlines()
    # Each refused call, as its source text from the recorded column on.
    refused = []
    for record in records:
        location = record["location"]
        assert isinstance(location, dict)
        refused.append(lines[location["line"] - 1][location["column"] - 1 :])
    return [error is None, [record["kind"] for record in records], refused]


def test_a_refusal_in_a_forked_process_is_recorded(tmp_path: Path) -> None:
    assert run_callable(_refuse_in_forks, tmp_path).value == [
        True,
        ["agent", "http"],
        ['ask("hi")', 'http::get("https://example.invalid/")'],
    ]


@pytest.mark.usefixtures("no_backend")
@pytest.mark.parametrize(
    "imports", ["", "import std/test\n", "import std/test::raised\n", "import std/test::*\n"]
)
def test_a_refusal_is_known_by_name_whatever_is_imported(
    imports: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = """try
  let _ = ask("hi")
catch BlockedEffectError =>
  print "caught"
try
  let _ = ask("hi")
catch Exception as e =>
  print "%{e is BlockedEffectError}"
"""

    assert _run(body, tmp_path / "blocked", header=imports) is None

    assert capsys.readouterr().out == "caught\ntrue\n"


def test_the_shell_is_real_in_a_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "blocked"

    assert _run('let out: text = exec "printf done"\nprint out\n', log) is None

    assert capsys.readouterr().out == "done\n"
    assert test_context.TestContext(log).refusal(test_context.EffectKind.SHELL) is None
    assert _records(log) == []


@pytest.mark.usefixtures("no_backend")
def test_std_test_names_the_refusal_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = """try
  let _ = ask("hi")
catch Exception as e =>
  print "%{e is std/test::BlockedEffectError}"
"""

    assert _run(body, tmp_path / "blocked", header="import std/test\n") is None

    assert capsys.readouterr().out == "true\n"
