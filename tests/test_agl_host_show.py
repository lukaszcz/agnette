"""Host messages render by ``Show``: uncaught exceptions, trace, REPL echo and case labels."""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import signal
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.eval.showing import ShowRenderer
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.nodes import IrExpr
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.ir.static_keys import HostParamKey
from agnette.agl.pipeline import RunError, RunResult
from agnette.agl.repl import ReplSession
from agnette.agl.repl.loop import run_repl_loop
from agnette.agl.repl.meta import MetaContext, dispatch_meta
from agnette.agl.repl.render import render_entry_result
from agnette.agl.runtime import processes
from agnette.agl.runtime.types import HostParamInfo
from agnette.agl.semantics.values import ShowPosition
from agnette.agl.testing import isolation
from agnette.agm.cli_support.args import ExecArgs
from agnette.agm.commands import exec as exec_command
from agnette.core.origin import HostValue
from agnette.core.process import terminating_signals_exit
from tests._agl_helpers import (
    agl_roots,
    declared_value,
    prepare_inline_code,
    repl_session_with_root,
    run_inline_code,
)
from tests._agl_testing_helpers import run_the_test
from tests._timeouts import DEADLOCK_TIMEOUT, OUTLIVES_DEADLOCK
from tests.agl.isolated_runner import run_callable
from tests.test_agl_repl_session import open_session

# A type whose text carries a marker, so a host message shows which rendering ran.
_TAG = """\
record Tag
  label: text

instance Show[Tag]
  def show(self) = "#" ++ self.label
"""

_BROKEN = """\
record Secret
  key: text

instance Show[Secret]
  def show(self) = raise Abort(message = "no")
"""


def _run(source: str, **kwargs: object) -> RunResult:
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    return run_inline_code(driver, source, **kwargs)


def _error(source: str, **kwargs: object) -> RunError:
    result = _run(source, **kwargs)
    assert result.diagnostics == [], result.diagnostics
    assert result.error is not None
    return result.error


def _report(source: str) -> str:
    """The uncaught-exception report of *source*, without its location."""
    head, _, _location = _error(source).to_message().rpartition(" at ")
    return head.removesuffix(":")


def _raise(declarations: str, exception: str) -> str:
    return f"{declarations}\nprogram def main() -> unit =\n  raise {exception}\n"


def test_repl_meta_rendering_uses_configured_function_parameters(tmp_path: Path) -> None:
    (tmp_path / "tags.agl").write_text("""\
record Tag
  value: int

def prefix(@param n: int = 1) -> text = "%{n}"
instance Show[Tag]
  def show(self) = prefix() ++ ":%{self.value}"
""")

    def resolve(
        params: tuple[HostParamInfo, ...], _loaded: tuple[HostParamInfo, ...]
    ) -> Mapping[HostParamKey, HostValue]:
        return {param.key: declared_value(7) for param in params}

    session = repl_session_with_root(tmp_path, param_seed_resolver=resolve)
    assert session.eval_entry("import tags").ok
    assert _echo(session, "let tag = tags::Tag(3)") == "tag : tags::Tag = 7:3"
    assert "7:3" in _meta(session, ":bindings")
    assert "7:3" in _meta(session, ":info tag")


def test_failed_cast_show_cannot_exit_successfully() -> None:
    source = """\
import std/os

type issue = decimal
instance Show[issue]
  def show(self) =
    os::exit(0)
    "unreachable"

program def main() -> unit =
  let bad: issue = 1.5
  let n = bad as int
"""
    assert _error(source).type_name == "CastError"


def test_an_exception_with_its_own_show_is_reported_by_it() -> None:
    declarations = """\
exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "oops %{self.code}"
"""

    error = _error(_raise(declarations, 'Oops(message = "m", code = 7)'))

    assert error.to_message().startswith("AgL exception: oops 7 at ")
    assert error.fields == {"message": "m", "code": 7}


def test_exception_ignores_show_instance_for_its_alias() -> None:
    declarations = """\
exception Oops extends Exception
  code: int

type NamedOops = Oops
instance Show[NamedOops]
  def show(self) = "alias"
"""

    report = _report(_raise(declarations, 'Oops(message = "m", code = 7)'))

    assert report == "AgL exception: Oops(code = 7): m"


def test_local_scalar_show_applies_in_arrays_and_exception_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    declarations = """\
builtin trait Show[A]
  def show(self) -> text

builtin def print[T](@arg-pos value: T) -> unit

instance Show[text]
  def show(self) = "redacted"

exception Oops extends Exception
  secret: text
  secrets: array[text]
"""
    source = (
        declarations
        + """\
program def main() -> unit =
  print("secret")
  print(["secret"])
  raise Oops(message = "failure", secret = "secret", secrets = ["secret"])
"""
    )
    result = _run(source, default_stdlib=False)
    assert result.diagnostics == [], result.diagnostics
    assert capsys.readouterr().out.splitlines() == ["redacted", '["redacted"]']
    assert result.error is not None
    message = result.error.to_message()
    assert 'secret = "redacted"' in message
    assert 'secrets = ["redacted"]' in message
    assert '"secret"' not in message


def test_a_field_with_a_custom_show_is_reported_by_it() -> None:
    declarations = f"""\
{_TAG}
exception Oops extends Exception
  tag: Tag
  tags: array[Tag]
  plain: array[int]
"""

    report = _report(
        _raise(declarations, 'Oops(message = "m", tag = Tag("a"), tags = [Tag("b")], plain = [1])')
    )

    assert report == 'AgL exception: Oops(tag = "#a", tags = ["#b"], plain = [1]): m'


def test_reporting_exception_fields_builds_only_their_own_show_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = ShowRenderer._position

    def count(
        renderer: ShowRenderer, trait: NominalId, plan: ShowPlan, extras: tuple[IrExpr, ...]
    ) -> ShowPosition | None:
        nonlocal calls
        calls += 1
        return original(renderer, trait, plan, extras)

    monkeypatch.setattr(ShowRenderer, "_position", count)
    declarations = f"{_TAG}\nexception Oops extends Exception\n  first: Tag\n  second: Tag\n"

    report = _report(
        _raise(declarations, 'Oops(message = "m", first = Tag("a"), second = Tag("b"))')
    )

    assert report == 'AgL exception: Oops(first = "#a", second = "#b"): m'
    assert calls == 2


def test_an_exception_field_of_another_module_is_reported_by_its_show(tmp_path: Path) -> None:
    (tmp_path / "failures.agl").write_text(
        f"""\
{_TAG}
exception Failed extends Exception
  tag: Tag

def fail() -> unit =
  raise Failed(message = "no", tag = Tag("far"))
"""
    )
    (tmp_path / "relay.agl").write_text("import failures\ndef run() -> unit = failures::fail()\n")
    source = "import relay\nprogram def main() -> unit =\n  relay::run()\n"
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    result = run_inline_code(driver, source, roots=agl_roots(tmp_path))

    assert result.error is not None, result.diagnostics
    assert 'Failed(tag = "#far"): no' in result.error.to_message()


def test_an_exception_within_an_uncaught_one_shows_its_fields_by_their_show() -> None:
    declarations = f"""\
{_TAG}
exception Inner extends Exception
  tag: Tag

exception Plain extends Exception
  code: int

exception Outer extends Exception
  cause: Exception
  other: Exception
"""
    exception = (
        'Outer(message = "m", cause = Inner(message = "i", tag = Tag("in")), '
        'other = Plain(message = "p", code = 1))'
    )

    report = _report(_raise(declarations, exception))

    assert 'cause = Inner(message = "i", tag = "#in")' in report
    # A field that runs no custom instance stays as it was.
    assert '"code": 1' in report


def test_a_raising_show_of_an_exception_leaves_its_type_name() -> None:
    declarations = """\
exception Oops extends Exception
  key: text

instance Show[Oops]
  def show(self) = raise Abort(message = "no")
"""

    report = _report(_raise(declarations, 'Oops(message = "hidden", key = "hidden")'))

    assert report == "AgL exception: <Oops>"


def test_a_raising_show_of_a_field_leaves_its_type_name() -> None:
    declarations = f"""\
{_BROKEN}
exception Oops extends Exception
  secrets: array[Secret]
  code: int
"""

    report = _report(
        _raise(declarations, 'Oops(message = "m", secrets = [Secret("hidden")], code = 1)')
    )

    assert report == "AgL exception: Oops(secrets = <array[Secret]>, code = 1): m"


def test_an_endlessly_recursing_show_leaves_the_type_name() -> None:
    declarations = """\
exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "%{self}"
"""

    assert _report(_raise(declarations, 'Oops(message = "m", code = 1)')) == "AgL exception: <Oops>"


def test_a_cyclic_field_of_an_exception_is_marked_as_before() -> None:
    declarations = f"""\
{_TAG}
enum Chain
  | Link(var next: Chain, tag: Tag)
  | End

exception Oops extends Exception
  chain: Chain
"""
    source = f"""{declarations}
program def main() -> unit =
  let link = Chain::Link(Chain::End, Tag("y"))
  link.next := link
  raise Oops(message = "m", chain = link)
"""

    assert "#y" not in _report(source)


def test_the_trace_records_the_shown_text_of_a_custom_exception(tmp_path: Path) -> None:
    declarations = """\
exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "oops %{self.code}"
"""
    trace = tmp_path / "trace.jsonl"

    _error(_raise(declarations, 'Oops(message = "hidden", code = 7)'), trace_file=trace)

    records = [json.loads(line) for line in trace.read_text().splitlines()]
    [exception] = [record for record in records if record["kind"] == "exception"]
    assert exception["message"] == "oops 7"
    assert "hidden" not in trace.read_text()


def test_the_trace_records_printed_values_by_their_show(tmp_path: Path) -> None:
    program = 'print(Tag(label = "a"))\nprint([Tag(label = "b")])'
    trace = tmp_path / "trace.jsonl"

    result = _run(_TAG + program, trace_file=trace)

    assert result.diagnostics == [], result.diagnostics
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [r["rendered"] for r in records if r["kind"] == "print"] == ["#a", '["#b"]']


def test_a_test_reports_its_exception_by_its_show(tmp_path: Path) -> None:
    source = """\
exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "oops %{self.code}"

@test
def check() -> unit =
  raise Oops(message = "m", code = 7)
"""

    error, refused = run_the_test(tmp_path, source)

    assert refused == []
    assert error is not None
    assert error.to_message().startswith("AgL exception: oops 7 at ")


def _discover(
    workdir: Path, source: str, timeout: float, advance: float = 0
) -> dict[str, list[str]]:
    """The case labels and diagnostics of *source*, importing modules of *workdir*."""
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    prepared = prepare_inline_code(source, roots=agl_roots(workdir))
    with pytest.MonkeyPatch.context() as patch:
        if advance:
            # Allow one poll to record earlier labels before advancing their successor's clock.
            phase = 0
            polls = 0
            offset = 0.0
            settle_any = processes.ProcessHost.settle_any

            def settle(
                host: processes.ProcessHost, ids: Sequence[str], deadline: float | None = None
            ) -> int | None:
                nonlocal phase, polls
                result = settle_any(host, ids, deadline)
                if phase == 0 and (workdir / "ready").exists():
                    polls += 1
                    if polls == 2:
                        phase = 1
                return result

            def monotonic() -> float:
                nonlocal phase, offset
                if phase == 1:
                    phase = 2
                elif phase == 2:
                    phase = 3
                    offset = advance
                    (workdir / "release").touch()
                return time.monotonic() + offset

            clock = SimpleNamespace(monotonic=monotonic)
            patch.setattr(isolation, "time", clock)
            patch.setattr(processes, "time", clock)
            patch.setattr(processes.ProcessHost, "settle_any", settle)
        suite = driver.discover_tests(prepared, label_timeout=timeout)
    return {
        "labels": [label for test in suite.tests for label in test.case_labels or ()],
        "diagnostics": [diagnostic.message for diagnostic in suite.diagnostics],
    }


class _Discovered:
    """:func:`_discover` in a process that can fork, with what it printed."""

    def __init__(
        self,
        workdir: Path,
        source: str,
        timeout: float = DEADLOCK_TIMEOUT,
        *,
        advance: float = 0,
    ) -> None:
        args = {"source": source, "timeout": timeout, "advance": advance}
        run = run_callable(_discover, workdir, args)
        self.labels: tuple[str, ...] = tuple(run.value["labels"])
        self.diagnostics: list[str] = run.value["diagnostics"]
        self.stdout = run.stdout


def _labels(
    workdir: Path,
    source: str,
    timeout: float = DEADLOCK_TIMEOUT,
    *,
    advance: float = 0,
) -> tuple[str, ...]:
    found = _Discovered(workdir, source, timeout, advance=advance)
    assert found.diagnostics == []
    return found.labels


def _table(declarations: str, type_name: str, cases: str) -> str:
    return f"{declarations}\n@cases([{cases}])\n@test\ndef check(case_: {type_name}) -> unit = ()\n"


def test_case_labels_use_the_parameter_types_show(tmp_path: Path) -> None:
    labels = _labels(tmp_path, _table(_TAG, "Tag", 'Tag("a"), Tag("b")'))

    assert labels == ("#a", "#b")


def test_case_labels_of_a_record_shown_derived_name_its_text_field(tmp_path: Path) -> None:
    declarations = f"{_TAG}\nrecord Case\n  name: text\n  tag: Tag\n"

    source = _table(declarations, "Case", 'Case("first", Tag("a"))')

    assert _labels(tmp_path, source) == ("first",)


def test_a_case_label_shows_the_fields_of_an_exception_by_their_instances(tmp_path: Path) -> None:
    declarations = f"""\
{_TAG}
exception Oops extends Exception
  tag: Tag

record Failed
  error: Exception

instance Show[Failed]
  def show(self) = "%{{self.error}}"
"""

    source = _table(declarations, "Failed", 'Failed(Oops(message = "m", tag = Tag("a")))')

    labels = _labels(tmp_path, source)

    assert labels == ('Oops(message = "m", tag = "#a")',)


def test_a_case_label_of_a_raising_show_is_the_type_name(tmp_path: Path) -> None:
    labels = _labels(tmp_path, _table(_BROKEN, "Secret", 'Secret("hidden"), Secret("too")'))

    assert labels == ("<Secret>#1", "<Secret>#2")


@pytest.mark.parametrize(
    "body",
    [
        'ask("hidden")',
        'std/http::get("http://example.invalid").body',
    ],
)
def test_a_case_label_of_a_show_needing_a_refused_effect_is_the_type_name(
    tmp_path: Path, body: str
) -> None:
    record = "import std/http\nrecord Secret\n  key: text\n"
    declarations = f"{record}\ninstance Show[Secret]\n  def show(self) = {body}\n"

    assert _labels(tmp_path, _table(declarations, "Secret", 'Secret("hidden")')) == ("<Secret>",)


_SHOWN = """\
record Secret
  key: text

extern def mask(value: text) -> text

instance Show[Secret]
  def show(self) = mask(self.key)
"""

_SHOWN_TEST = (
    'import shown\n@cases([shown::Secret("a"), shown::Secret("b"), shown::Secret("c")])\n'
    "@test\ndef check(case_: shown::Secret) -> unit = ()\n"
)


@pytest.mark.parametrize(
    ("companion", "expected", "advance"),
    [
        ("return value.upper()", ("A", "B", "C"), 0),
        ("print(value)\n    return value", ("a", "b", "c"), 0),
        (
            "if value == 'b':\n"
            "        pathlib.Path(__file__).with_name('ready').touch()\n"
            f"        time.sleep({OUTLIVES_DEADLOCK})\n"
            "    return value",
            ("a", "<shown::Secret>", "c"),
            2 * DEADLOCK_TIMEOUT,
        ),
        (
            "if value == 'b':\n        __import__('os')._exit(3)\n    return value",
            ("a", "<shown::Secret>", "c"),
            0,
        ),
    ],
    ids=["companion", "printing", "hanging", "exiting"],
)
def test_a_case_label_of_a_show_is_made_apart(
    tmp_path: Path, companion: str, expected: tuple[str, ...], advance: float
) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    (tmp_path / "shown.py").write_text(
        f"import pathlib, time\n\ndef mask(value: str) -> str:\n    {companion}\n"
    )

    found = _Discovered(tmp_path, _SHOWN_TEST, advance=advance)

    assert found.labels == expected
    assert found.diagnostics == []
    assert found.stdout == ""


def test_a_slow_case_label_is_shown(tmp_path: Path) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    (tmp_path / "shown.py").write_text(
        "import pathlib, time\n\ndef mask(value):\n"
        "    if value == 'b':\n"
        "        pathlib.Path(__file__).with_name('ready').touch()\n"
        "        while not pathlib.Path(__file__).with_name('release').exists(): time.sleep(0.01)\n"
        "    return value\n"
    )

    assert _labels(tmp_path, _SHOWN_TEST, advance=1.1) == ("a", "b", "c")


def test_case_label_cleanup_stops_detached_descendants(tmp_path: Path) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    fifo = tmp_path / "lifetime"
    os.mkfifo(fifo)
    child = (
        f"import os, time; fd = os.open({str(fifo)!r}, os.O_WRONLY); "
        f"print('ready', flush=True); time.sleep({OUTLIVES_DEADLOCK})"
    )
    (tmp_path / "shown.py").write_text(
        "import subprocess, sys\n\ndef mask(value):\n"
        f"    child = subprocess.Popen([sys.executable, '-c', {child!r}], "
        "start_new_session=True, stdout=subprocess.PIPE)\n"
        "    child.stdout.readline()\n"
        "    return value\n"
    )

    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert _labels(tmp_path, _SHOWN_TEST, timeout=DEADLOCK_TIMEOUT) == ("a", "b", "c")
        readable, _, _ = select.select([fd], [], [], DEADLOCK_TIMEOUT)
        assert readable == [fd]
        assert os.read(fd, 1) == b""
    finally:
        os.close(fd)


def test_a_hanging_label_is_not_retried_after_earlier_labels(tmp_path: Path) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    (tmp_path / "shown.py").write_text(
        "import pathlib, time\n\ndef mask(value):\n"
        "    if value == 'b':\n"
        "        p = pathlib.Path(__file__).with_name('attempts')\n"
        "        p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
        "        pathlib.Path(__file__).with_name('ready').touch()\n"
        f"        time.sleep({OUTLIVES_DEADLOCK})\n"
        "    return value\n"
    )

    assert _labels(tmp_path, _SHOWN_TEST, advance=2 * DEADLOCK_TIMEOUT) == (
        "a",
        "<shown::Secret>",
        "c",
    )
    assert (tmp_path / "attempts").read_text() == "x"


def test_a_companion_that_cannot_load_is_a_diagnostic_of_the_file(tmp_path: Path) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    (tmp_path / "shown.py").write_text("raise RuntimeError('broken companion')\n")

    found = _Discovered(tmp_path, _SHOWN_TEST)

    assert found.labels == ()
    assert any("broken companion" in message for message in found.diagnostics)


def test_labels_are_type_names_when_loading_a_companion_does_not_end(tmp_path: Path) -> None:
    (tmp_path / "shown.agl").write_text(_SHOWN)
    (tmp_path / "shown.py").write_text(
        "import pathlib, time\n"
        "pathlib.Path(__file__).with_name('ready').touch()\n"
        f"time.sleep({OUTLIVES_DEADLOCK})\n"
    )

    labels = _labels(tmp_path, _SHOWN_TEST, advance=2 * DEADLOCK_TIMEOUT)

    assert labels == tuple(f"<shown::Secret>#{position}" for position in (1, 2, 3))


def test_case_labels_do_not_share_default_agent_session(tmp_path: Path) -> None:
    declarations = """\
import std/config
record Model
  name: text

instance Show[Model]
  def show(self) =
    std/config::agent := AgentPi("provider", self.name, "")
    show(Session::default().agent)
"""
    labels = _labels(tmp_path, _table(declarations, "Model", 'Model("first"), Model("second")'))
    assert 'model = "first"' in labels[0]
    assert 'model = "second"' in labels[1]


def test_a_case_label_sees_the_declared_defaults_of_settings(tmp_path: Path) -> None:
    declarations = """\
import std/config
record Retries
  key: text

instance Show[Retries]
  def show(self) = "%{self.key} %{std/config::parse-error-retries}"
"""

    assert _labels(tmp_path, _table(declarations, "Retries", 'Retries("a")')) == ("a 4",)


def _session(*entries: str) -> ReplSession:
    session = open_session()
    for entry in entries:
        result = session.eval_entry(entry)
        assert result.ok, (result.diagnostics, result.error)
    return session


def _echo(session: ReplSession, entry: str) -> str | None:
    return render_entry_result(session.eval_entry(entry), echo=True)


def _meta(session: ReplSession, line: str) -> str:
    outcome = dispatch_meta(line, MetaContext(session=session))
    assert outcome.text is not None
    return outcome.text


def test_repl_exception_reporting_does_not_run_later_declarations() -> None:
    session = _session(
        "record Tag\n  label: text",
        "exception Oops extends Exception\n  tag: Tag",
        "var effects = 0",
    )
    result = session.eval_entry("""\
let failed: int = raise Oops(message = "bad", tag = Tag("secret"))
instance Show[Tag]
  def show(self) =
    effects := effects + 1
    self.label
""")
    assert result.error is not None
    assert "<Tag>" in result.error.to_message()
    assert "secret" not in result.error.to_message()
    assert _echo(session, "effects") == "0"
    shown = _echo(session, 'Tag("secret")')
    assert shown is not None and shown.startswith("Tag(")


def test_the_repl_echoes_values_by_their_show() -> None:
    session = _session(_TAG)

    assert _echo(session, 'Tag("a")') == "#a"
    assert _echo(session, 'let tag = Tag("b")') == "tag : Tag = #b"
    assert _echo(session, '[Tag("c")]') == '[\n  "#c"\n]'
    assert _echo(session, "[1]") == "[\n  1\n]"


def test_bindings_and_info_show_values_by_the_current_instances() -> None:
    session = _session("record Tag\n  label: text", 'let tag = Tag("a")', "var tags = [tag]")
    assert 'tag : Tag = Tag(label = "a")' in _meta(session, ":bindings").replace(
        "\n  ", ""
    ).replace("\n", "")

    _session_entry = session.eval_entry('instance Show[Tag]\n  def show(self) = "#" ++ self.label')
    assert _session_entry.ok, _session_entry.diagnostics

    assert "tag : Tag = #a" in _meta(session, ":bindings")
    assert 'tags : array[Tag] = [\n  "#a"\n]' in _meta(session, ":bindings")
    assert "#a" in _meta(session, ":info tag")


def test_bindings_show_values_by_a_contextual_instance_and_exception_fields() -> None:
    session = _session(
        _TAG,
        "record Box[T]\n  item: T",
        'instance[T]{Show[T]} Show[Box[T]]\n  def show(self) = "<box>"',
        "exception Oops extends Exception\n  tag: Tag",
        'let box = Box(Tag("a"))',
        'let oops: Exception = Oops(message = "m", tag = Tag("b"))',
    )

    listing = _meta(session, ":bindings")

    assert "box : Box[Tag] = <box>" in listing
    assert 'tag = "#b"' in listing


def test_a_raising_show_in_the_repl_leaves_the_type_name() -> None:
    session = _session(_BROKEN)

    assert _echo(session, 'let secret = Secret("hidden")') == "secret : Secret = <Secret>"
    assert _echo(session, '[Secret("hidden")]') == "<array[Secret]>"
    assert "secret : Secret = <Secret>" in _meta(session, ":bindings")
    assert "hidden" not in _meta(session, ":info secret").split("Value")[1]


def test_the_repl_reports_an_uncaught_exception_by_its_show() -> None:
    session = _session(
        "exception Oops extends Exception\n  code: int",
        'instance Show[Oops]\n  def show(self) = "oops %{self.code}"',
    )

    output = _echo(session, 'raise Oops(message = "m", code = 2)')

    assert output is not None
    assert output.startswith("AgL exception: oops 2 at ")


def test_bindings_report_a_value_that_turned_cyclic() -> None:
    session = _session(
        _TAG,
        "record Node\n  tag: Tag\n  kids: array[Node]",
        'let node = Node(Tag("a"), [])',
        "node.kids.push(node)",
    )

    listing = _meta(session, ":bindings")

    assert "CyclicValueError" in listing
    assert "#a" not in listing


def test_reset_forgets_the_shown_program() -> None:
    session = _session(_TAG, 'let tag = Tag("a")')
    session.reset()

    assert session.eval_entry("let n = 1").ok
    assert "n : int = 1" in _meta(session, ":bindings")


_QUIT = """\
import std/os

record Quit
  key: text

instance Show[Quit]
  def show(self) =
    os::exit(0)
    "never"
"""


def test_a_show_that_exits_leaves_the_type_name_and_the_uncaught_exception() -> None:
    declarations = f"""\
{_QUIT}
exception Oops extends Exception
  quit: Quit

exception Exiting extends Exception

instance Show[Exiting]
  def show(self) =
    os::exit(0)
    "never"
"""

    field = _report(_raise(declarations, 'Oops(message = "m", quit = Quit("hidden"))'))
    own = _report(_raise(declarations, 'Exiting(message = "hidden")'))

    assert field == "AgL exception: Oops(quit = <Quit>): m"
    assert own == "AgL exception: <Exiting>"


def test_a_show_that_exits_leaves_the_repl_running() -> None:
    session = _session(_QUIT)

    assert _echo(session, 'let quit = Quit("hidden")') == "quit : Quit = <Quit>"
    assert "quit : Quit = <Quit>" in _meta(session, ":bindings")
    assert "<Quit>" in _meta(session, ":info quit")
    assert session.eval_entry("1").ok


_STOP = """\
record Stop
  key: text

extern def stop() -> text

instance Show[Stop]
  def show(self) = stop()

record Mark
  key: text

instance Show[Mark]
  def show(self) = self.key

exception Stopped extends Exception

instance Show[Stopped]
  def show(self) = stop()
"""


@pytest.fixture
def stopping(tmp_path: Path) -> Path:
    """The root of a module ``stops`` whose ``show`` of ``Stop`` and ``Stopped`` is interrupted."""
    (tmp_path / "stops.agl").write_text(_STOP)
    (tmp_path / "stops.py").write_text("def stop() -> str:\n    raise KeyboardInterrupt\n")
    return tmp_path


def test_an_interrupted_show_keeps_the_uncaught_exception(stopping: Path) -> None:
    source = """\
import stops

exception Oops extends Exception
  first: stops::Stop
  second: stops::Mark

program def main() -> unit =
  raise Oops(message = "m", first = stops::Stop("a"), second = stops::Mark("hidden"))
"""
    own = 'import stops\nprogram def main() -> unit =\n  raise stops::Stopped(message = "hidden")\n'
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    fields = run_inline_code(driver, source, roots=agl_roots(stopping)).error
    whole = run_inline_code(driver, own, roots=agl_roots(stopping)).error

    assert fields is not None
    assert whole is not None
    assert fields.type_name == "Oops"
    report = fields.to_message()
    assert "first = <stops::Stop>, second = <stops::Mark>" in report
    assert "hidden" not in report
    assert "<Stopped>" in whole.to_message()


@pytest.mark.parametrize(
    "aborted",
    [
        'raise Abort(message = "stop")\ninstance Show[T]\n  def show(self) = "second"',
        'raise Abort(message = "stop")\nlet word =\n  print("ran")\n  "second"\n'
        "instance Show[T]\n  def show(self) = word",
    ],
)
def test_bindings_use_no_instance_of_a_failed_entry(
    aborted: str, capsys: pytest.CaptureFixture[str]
) -> None:
    session = _session(
        "record T\n  value: int",
        'instance Show[T]\n  def show(self) = "first"',
        "exception Oops extends Exception\n  t: T",
        'let o: Exception = Oops(message = "m", t = T(1))',
    )
    assert 't = "first"' in _meta(session, ":bindings")
    assert not session.eval_entry(aborted).ok

    listing = _meta(session, ":bindings")

    assert 't = "first"' in listing
    assert 't = "first"' in _meta(session, ":info o")
    assert "ran" not in capsys.readouterr().out


def test_a_case_label_of_a_show_that_exits_is_the_type_name(tmp_path: Path) -> None:
    source = _table(_QUIT, "Quit", 'Quit("hidden")')

    assert _labels(tmp_path, source) == ("<Quit>",)


_SIGNALLED = """\
extern def stop(number: int) -> text

record Stop
  number: int

instance Show[Stop]
  def show(self) = stop(self.number)

record Mark
  key: text

instance Show[Mark]
  def show(self) = self.key
"""


def _write_signalling_module(workdir: Path) -> None:
    """A module ``stops`` whose ``show`` of ``Stop`` sends this process that signal."""
    (workdir / "stops.agl").write_text(_SIGNALLED)
    (workdir / "stops.py").write_text(
        "import signal\n\n"
        "def stop(number: int) -> str:\n"
        "    signal.raise_signal(number)\n"
        "    return 'never'\n"
    )


def _exec_until_signalled(workdir: Path, number: int) -> list[object]:
    """The exit status and error output of ``agm exec`` reporting a value signalled on show."""
    _write_signalling_module(workdir)
    program = workdir / "main.agl"
    program.write_text(
        "import stops\n\n"
        "exception Oops extends Exception\n"
        "  first: stops::Stop\n"
        "  second: stops::Mark\n\n"
        "program def main() -> unit =\n"
        f'  raise Oops(message = "m", first = stops::Stop({number}),'
        ' second = stops::Mark("hidden"))\n'
    )
    stderr = io.StringIO()
    status: object = 0
    try:
        with contextlib.redirect_stderr(stderr):
            exec_command.run(ExecArgs(file=str(program), code=None, argument_tokens=["--no-trace"]))
    except SystemExit as exit_request:
        status = exit_request.code
    return [status, stderr.getvalue()]


def _cast_until_signalled(workdir: Path, number: int) -> object:
    _write_signalling_module(workdir)
    program = workdir / "main.agl"
    program.write_text(
        "import stops\n\n"
        "type issue = decimal\n"
        "instance Show[issue]\n"
        f"  def show(self) = stops::stop({number})\n\n"
        "program def main() -> unit =\n"
        "  let bad: issue = 1.5\n"
        "  let n = bad as int\n"
    )
    try:
        exec_command.run(ExecArgs(file=str(program), code=None, argument_tokens=["--no-trace"]))
    except SystemExit as exit_request:
        return exit_request.code
    return 0


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_termination_during_failed_cast_rendering_ends_the_run(tmp_path: Path, number: int) -> None:
    run = run_callable(_cast_until_signalled, tmp_path, {"number": int(number)})
    assert run.value == 128 + number


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_termination_during_a_show_ends_the_run_after_its_report(
    tmp_path: Path, number: int
) -> None:
    run = run_callable(_exec_until_signalled, tmp_path, {"number": int(number)})

    status, report = run.value
    assert status == 128 + number
    assert "first = <stops::Stop>, second = <stops::Mark>" in report
    assert "hidden" not in report


def _repl_until_signalled(workdir: Path, entries: list[str]) -> list[object]:
    """The exit status and output of a REPL reading *entries*, then ``print("alive")``."""
    _write_signalling_module(workdir)
    (workdir / "saved.agl").write_text(
        "exception Oops extends Exception\n  stop: stops::Stop\n"
        f'raise Oops(message = "m", stop = stops::Stop({int(signal.SIGTERM)}))\n'
    )
    session = open_session(cwd=workdir)
    written: list[str] = []
    saved = str(workdir / "saved.agl")
    lines = iter(["import stops", *(line.replace("SAVED", saved) for line in entries), '"alive"'])

    def read() -> str:
        for line in lines:
            return line
        raise EOFError

    status: object = 0
    try:
        with terminating_signals_exit():
            run_repl_loop(session, reader=read, writer=written.append)
    except SystemExit as exit_request:
        status = exit_request.code
    return [status, "\n".join(written)]


@pytest.mark.parametrize(
    ("entries", "reported"),
    [
        ([f"stops::Stop({int(signal.SIGTERM)})"], ""),
        ([":set echo off", f"let stop = stops::Stop({int(signal.SIGTERM)})", ":bindings"], ""),
        (
            [
                "exception Oops extends Exception\n  stop: stops::Stop",
                f'raise Oops(message = "m", stop = stops::Stop({int(signal.SIGTERM)}))',
            ],
            "Oops(stop = <stops::Stop>)",
        ),
        (
            [
                "exception Stopped extends Exception",
                f"instance Show[Stopped]\n  def show(self) = stops::stop({int(signal.SIGTERM)})",
                'raise Stopped(message = "hidden")',
            ],
            "<Stopped>",
        ),
        ([":load SAVED"], "Oops(stop = <stops::Stop>)"),
    ],
    ids=["echo", "bindings", "uncaught", "own-show", "load"],
)
def test_a_termination_during_a_show_ends_the_repl(
    tmp_path: Path, entries: list[str], reported: str
) -> None:
    run = run_callable(_repl_until_signalled, tmp_path, {"entries": entries})

    status, output = run.value
    assert status == 128 + signal.SIGTERM, output
    assert reported in output
    assert "alive" not in output


# An alias of ``text`` whose ``Show`` adds a marker, so every host message must show it.
_MARKED = """\
type Marked = text

instance Show[Marked]
  def show(self) = "#" ++ self as text
"""


@pytest.mark.parametrize(
    ("declaration", "type_name", "case", "label"),
    [
        ("record Case\n  name: Marked", "Case", 'Case("a")', "#a"),
        ("record Case\n  id: int\n  key: Marked", "Case", 'Case(1, "a")', "#a"),
        ("record Case\n  id: Marked\n  name: text", "Case", 'Case("a", "plain")', "plain"),
        ("record Case[T]\n  name: T", "Case[Marked]", 'Case("a")', "#a"),
        ("enum Case =\n  | One(name: Marked)\n  | Two", "Case", 'One("a"), Two', "#a"),
        ("record Case\n  name: text\n  rest: array[Marked]", "Case", 'Case("a", ["b"])', "a"),
    ],
)
def test_a_case_labelled_by_a_field_shows_it_by_its_show(
    tmp_path: Path, declaration: str, type_name: str, case: str, label: str
) -> None:
    source = _table(f"{_MARKED}\n{declaration}\n", type_name, case)

    assert _labels(tmp_path, source)[0] == label


def test_a_case_without_a_labelling_field_is_numbered(tmp_path: Path) -> None:
    source = _table(f"{_MARKED}\nrecord Case\n  tags: array[Marked]\n", "Case", 'Case(["a"])')

    assert _labels(tmp_path, source) == ("#1",)


def test_a_case_labelled_by_a_field_with_a_raising_show_is_the_type_name(tmp_path: Path) -> None:
    declarations = """\
type Hidden = text

instance Show[Hidden]
  def show(self) = raise Abort(message = "no")

record Case
  key: Hidden
"""

    assert _labels(tmp_path, _table(declarations, "Case", 'Case("hidden")')) == ("<Case>",)


@pytest.mark.parametrize(
    ("type_name", "case", "label"),
    [("Marked", '"a"', "#a"), ("array[Marked]", '["a"]', "#1")],
)
def test_case_labels_of_alias_instance_types(
    tmp_path: Path, type_name: str, case: str, label: str
) -> None:
    assert _labels(tmp_path, _table(_MARKED, type_name, case)) == (label,)


def test_an_uncaught_exception_and_its_trace_show_alias_instance_fields(tmp_path: Path) -> None:
    declarations = f"""\
{_MARKED}
exception Oops extends Exception
  one: Marked
  many: array[Marked]
"""
    source = _raise(declarations, 'Oops(message = "m", one = "a", many = ["b"])')
    trace = tmp_path / "trace.jsonl"

    message = _error(source, trace_file=trace).to_message()

    assert 'Oops(one = "#a", many = ["#b"]): m' in message
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    [exception] = [record for record in records if record["kind"] == "exception"]
    assert exception["message"] == "m"
    assert '"a"' not in exception["message"]


def test_the_repl_shows_alias_instance_values() -> None:
    session = _session(_MARKED)

    assert _echo(session, 'let one: Marked = "a"') == 'one : Marked = "#a"'
    assert _echo(session, "one") == '"#a"'
    assert _echo(session, "[one]") == '[\n  "#a"\n]'
    listing = _meta(session, ":bindings")
    assert 'one : Marked = "#a"' in listing
    assert "#a" in _meta(session, ":info one")


@pytest.mark.parametrize(
    "declarations",
    [
        """\
def fail(value: Marked) -> unit =
  generic(value)

def generic[T](value: T) -> unit =
  raise Oops(message = "m", inner = Held(message = "i", value = show(value)), mark = "b")
""",
        """\
def generic[T](value: T) -> unit =
  let mark: Marked = "b"
  raise Oops(message = "m", inner = Held(message = "i", value = show(value)), mark = mark)

def fail(value: Marked) -> unit = generic(value)
""",
    ],
)
def test_an_exception_raised_in_a_generic_function_is_shown(declarations: str) -> None:
    source = f"""\
{_MARKED}
exception Held extends Exception
  value: text

exception Oops extends Exception
  inner: Exception
  mark: Marked

{declarations}
program def main() -> unit =
  fail("a")
"""

    report = _report(source)

    # ``Held`` runs no instance, so it is reported as it is.
    assert '"value": "#a"' in report
    assert 'mark = "#b"' in report


def test_values_built_in_a_generic_function_are_shown_by_their_instances() -> None:
    session = _session(
        _MARKED,
        "record Box[T]\n  item: T",
        "def box[T](item: T) -> Box[T] = Box(item)",
        "def many[T](item: T) -> array[T] = [item]",
        'let one: Marked = "a"',
        "let boxed = box(one)",
    )

    assert _echo(session, "box(one)") == 'Box(\n  item = "#a"\n)'
    assert _echo(session, "many(one)") == '[\n  "#a"\n]'
    assert '"#a"' in _meta(session, ":bindings")


def test_a_constrained_instance_shows_what_a_generic_function_built() -> None:
    session = _session(
        _MARKED,
        "record Box[T]\n  item: T",
        'instance[T]{Show[T]} Show[Box[T]]\n  def show(self) = "<" ++ show(self.item) ++ ">"',
        "def box[T](item: T) -> Box[T] = Box(item)",
        'let one: Marked = "a"',
    )

    assert _echo(session, "box(one)") == "<#a>"


def _read_parameter(workdir: Path, reading: str) -> list[object]:
    """The exit status and error output of ``agm exec`` reading a parameter by *reading*."""
    (workdir / "stops.py").write_text(
        "import signal\n\n"
        "def stop(number: int) -> str:\n"
        "    signal.raise_signal(number)\n"
        "    return 'never'\n"
    )
    (workdir / "stops.agl").write_text("extern def stop(number: int) -> text\n")
    program = workdir / "main.agl"
    program.write_text(
        "import stops\n\n"
        f"{_MARKED}\n"
        "record Tag\n  label: text\n\n"
        "exception Oops extends Exception\n  mark: Marked\n\n"
        f"instance Parse[Tag]\n  def parse(source, origin) = {reading}\n\n"
        'program def main(tag: Tag) = print("started")\n'
    )
    stderr = io.StringIO()
    status: object = 0
    try:
        with contextlib.redirect_stderr(stderr):
            exec_command.run(
                ExecArgs(file=str(program), code=None, argument_tokens=["--no-trace", "value"])
            )
    except SystemExit as exit_request:
        status = exit_request.code
    return [status, stderr.getvalue()]


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_termination_while_reading_a_parameter_ends_the_run(tmp_path: Path, number: int) -> None:
    run = run_callable(_read_parameter, tmp_path, {"reading": f"Tag(stops::stop({int(number)}))"})

    status, _ = run.value
    assert status == 128 + number
    assert "started" not in run.stdout


def test_a_reading_that_raises_reports_its_message_alone(tmp_path: Path) -> None:
    run = run_callable(
        _read_parameter, tmp_path, {"reading": 'raise Oops(message = "no tag", mark = "hidden")'}
    )

    status, report = run.value
    assert status != 0
    assert "no tag" in report
    assert "hidden" not in report


# No constraint is written: ``Show`` is inferred for the instance members and the default body.
_INFERRED = f"""\
{_MARKED}
record Box[T]
  item: T

instance[T] Show[Box[T]]
  def show(self) = "<" ++ show(self.item) ++ ">"

trait Named[T]
  def name(self) -> text = show(self)

instance Named[Marked]

instance[T] Named[Box[T]]
  def name(self) = "box of " ++ show(self.item)
"""


def test_an_uncaught_exception_shows_what_inferred_members_built() -> None:
    declarations = f"""\
{_INFERRED}
exception Oops extends Exception
  box: Box[Marked]
  told: text

def fail(mark: Marked) -> unit =
  raise Oops(message = "m", box = Box(mark), told = mark.name() ++ ", " ++ Box(mark).name())
"""

    report = _report(f'{declarations}\nprogram def main() -> unit =\n  fail("a")\n')

    assert report == 'AgL exception: Oops(box = "<#a>", told = "#a, box of #a"): m'


def test_the_repl_echoes_what_inferred_members_built() -> None:
    session = _session(_INFERRED, 'let mark: Marked = "a"')

    assert _echo(session, "Box(mark)") == "<#a>"
    assert _echo(session, "mark.name()") == '"#a"'
    assert _echo(session, "Box(mark).name()") == '"box of #a"'
    assert session.eval_entry("let box = Box(mark)").ok
    assert "box : Box[Marked] = <#a>" in _meta(session, ":bindings")


@pytest.mark.parametrize(
    ("declaration", "type_name", "case", "label"),
    [
        ("", "Box[Marked]", 'Box("a")', "<#a>"),
        (
            "record Case\n  mark: Marked\n\n"
            "instance Show[Case]\n  def show(self) = self.mark.name()",
            "Case",
            'Case("a")',
            "#a",
        ),
    ],
)
def test_case_labels_use_inferred_members(
    tmp_path: Path, declaration: str, type_name: str, case: str, label: str
) -> None:
    source = _table(f"{_INFERRED}\n{declaration}\n", type_name, case)

    assert _labels(tmp_path, source) == (label,)


# ``Tag``'s instance takes the run-time type of its parameter, so ``Sprouting`` has no finite
# plan: it would take that type for ever larger types.
_SPROUTING = """\
record Tag[T]
  item: T

instance[T] Show[Tag[T]]
  def show(self) = "tag %{[self.item] as json}"

record Pair[A]
  left: A
  right: A

record Sprouting[A]
  value: Tag[A]
  next: Option[Sprouting[Pair[A]]]
"""

_SPROUT = "Sprouting(value = Tag(item = true), next = None)"


def test_an_exception_field_with_no_finite_plan_is_reported_by_its_type() -> None:
    declarations = f"""\
{_SPROUTING}
exception Oops extends Exception
  grown: Sprouting[bool]
  code: int

def fail() -> unit =
  raise Oops(message = "m", grown = {_SPROUT}, code = 1)
"""

    report = _report(f"{declarations}\nprogram def main() -> unit =\n  fail()\n")

    assert report == "AgL exception: Oops(grown = <Sprouting[bool]>, code = 1): m"


def test_nested_unrenderable_exception_field_is_not_reported_as_raw_json() -> None:
    declarations = f"""\
{_SPROUTING}
exception Inner extends Exception
  grown: Sprouting[bool]
exception Oops extends Exception
  inner: Exception
"""
    report = _report(
        _raise(
            declarations, f'Oops(message = "m", inner = Inner(message = "i", grown = {_SPROUT}))'
        )
    )
    assert "<Sprouting[bool]>" in report
    assert '"item"' not in report


def test_the_repl_names_the_type_of_a_value_with_no_finite_plan() -> None:
    session = _session(_SPROUTING)

    assert _echo(session, _SPROUT) == "<Sprouting[bool]>"


def test_the_repl_shows_a_value_by_an_instance_taking_a_run_time_type() -> None:
    session = _session(_SPROUTING)

    assert _echo(session, "Tag(item = 1)") == "tag [1]"


@pytest.mark.parametrize(
    ("declaration", "type_name", "case", "label"),
    [
        ("", "Sprouting[bool]", _SPROUT, "#1"),
        (
            "record Case\n  name: text\n  grown: Sprouting[bool]",
            "Case",
            f'Case("first", {_SPROUT})',
            "<Case>",
        ),
    ],
)
def test_case_labels_of_a_value_with_no_finite_plan(
    tmp_path: Path, declaration: str, type_name: str, case: str, label: str
) -> None:
    source = _table(f"{_SPROUTING}\n{declaration}\n", type_name, case)

    assert _labels(tmp_path, source) == (label,)
