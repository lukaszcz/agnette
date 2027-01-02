"""Host messages render by ``Show``: uncaught exceptions, trace, REPL echo and case labels."""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import signal
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.ir.static_keys import HostParamKey
from agnette.agl.program_host import RunError, RunResult
from agnette.agl.repl import ReplSession
from agnette.agl.repl.loop import run_repl_loop
from agnette.agl.repl.meta import MetaContext, dispatch_meta
from agnette.agl.repl.render import render_entry_result
from agnette.agl.runtime.types import HostParamInfo
from agnette.agm.cli_support.exec_args import ExecArgs
from agnette.agm.commands import exec as exec_command
from agnette.core.origin import HostValue
from agnette.core.process import terminating_signals_exit
from tests._agl_helpers import (
    agl_roots,
    declared_value,
    repl_session_with_root,
    run_inline_code,
)
from tests._agl_testing_helpers import run_the_test
from tests._case_label_listing import list_cases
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

    assert "Oops(code = 7)" in report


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

    assert 'Oops(tag = "#a", tags = ["#b"], plain = [1])' in report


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

    assert "<Oops>" in report
    assert "hidden" not in report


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

    assert "secrets = <array[Secret]>" in report
    assert "code = 1" in report
    assert "hidden" not in report


def test_an_endlessly_recursing_show_leaves_the_type_name() -> None:
    declarations = """\
exception Oops extends Exception
  code: int

instance Show[Oops]
  def show(self) = "%{self}"
"""

    assert "<Oops>" in _report(_raise(declarations, 'Oops(message = "m", code = 1)'))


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


def _labels(
    workdir: Path, source: str, **companions: tuple[str, str]
) -> dict[str, tuple[str, ...]]:
    listing = list_cases(workdir, source, **companions)
    assert (listing.code, listing.err) == (0, "")
    return listing.labels


def _table(declarations: str, type_name: str, cases: str, test: str = "check") -> str:
    return (
        f"{declarations}\n@cases([{cases}])\n@test\ndef {test}(case_: {type_name}) -> unit = ()\n"
    )


def test_case_labels_use_the_show_of_the_parameters_type(tmp_path: Path) -> None:
    source = "\n".join(
        [
            "import std/config",
            "import std/http",
            _table(_QUIT, "Quit", 'Quit("hidden")', "exiting"),
            _table(_TAG, "Tag", 'Tag("a"), Tag("b")', "own-show"),
            _table(
                "record Named\n  name: text\n  tag: Tag\n",
                "Named",
                'Named("first", Tag("a"))',
                "derived-show",
            ),
            _table(
                """\
exception Oops extends Exception
  tag: Tag

record Failed
  error: Exception

instance Show[Failed]
  def show(self) = "%{self.error}"
""",
                "Failed",
                'Failed(Oops(message = "m", tag = Tag("a")))',
                "exception-fields",
            ),
            _table(_BROKEN, "Secret", 'Secret("hidden"), Secret("too")', "raising"),
            _table(
                """\
record Asked
  key: text

instance Show[Asked]
  def show(self) = ask("hidden")
""",
                "Asked",
                'Asked("hidden")',
                "asking",
            ),
            _table(
                """\
record Fetched
  key: text

instance Show[Fetched]
  def show(self) = std/http::get("http://example.invalid").body
""",
                "Fetched",
                'Fetched("hidden")',
                "fetching",
            ),
            _table(
                """\
record Retries
  key: text

instance Show[Retries]
  def show(self) = "%{self.key} %{std/config::parse-error-retries}"
""",
                "Retries",
                'Retries("a")',
                "default-setting",
            ),
            _table(
                """\
record Model
  name: text

instance Show[Model]
  def show(self) =
    std/config::agent := AgentPi("provider", self.name, "")
    show(Session::default().agent)
""",
                "Model",
                'Model("first"), Model("second")',
                "default-session",
            ),
        ]
    )

    labels = _labels(tmp_path, source)

    first, second = labels.pop("default-session")
    assert 'model = "first"' in first
    assert 'model = "second"' in second
    assert labels == {
        "own-show": ("#a", "#b"),
        "derived-show": ("first",),
        "exception-fields": ('Oops(message = "m", tag = "#a")',),
        "raising": ("<Secret>#1", "<Secret>#2"),
        "asking": ("<Asked>",),
        "fetching": ("<Fetched>",),
        "exiting": ("<Quit>",),
        "default-setting": ("a 4",),
    }


_SHOWN = """\
record Secret
  key: text

extern def mask(value: text) -> text

instance Show[Secret]
  def show(self) = mask(self.key)
"""


def _shown_test(*modules: str) -> str:
    """A suite testing three values of each of *modules*, in a function of the module's name."""
    imports = "".join(f"import {module}\n" for module in modules)
    return imports + "".join(
        _table("", f"{name}::Secret", ", ".join(f'{name}::Secret("{key}")' for key in "abc"), name)
        for name in modules
    )


def _shown_labels(tmp_path: Path, companions: Mapping[str, str]) -> dict[str, tuple[str, ...]]:
    modules = {name: (_SHOWN, companion) for name, companion in companions.items()}
    return _labels(tmp_path, _shown_test(*companions), **modules)


def test_each_case_label_is_made_apart(tmp_path: Path) -> None:
    (tmp_path / "fixture").write_text("loaded")
    clock = "import os, pathlib, time\nfrom tests._case_label_listing import pass_time\n\n"
    companions = {
        "calling": "def mask(value):\n    return value.upper()\n",
        "printing": (
            "import os\n\ndef mask(value):\n    os.system('echo noise')\n    return value\n"
        ),
        "hanging": (
            f"{clock}def mask(value):\n"
            "    if value == 'b':\n"
            "        with pathlib.Path(__file__).with_name('attempts').open('a') as attempts:\n"
            "            attempts.write('x')\n"
            f"        pass_time({2 * DEADLOCK_TIMEOUT})\n"
            f"        time.sleep({OUTLIVES_DEADLOCK})\n"
            "    return value\n"
        ),
        "exiting": (
            "import os\n\ndef mask(value):\n"
            "    if value == 'b':\n        os._exit(3)\n    return value\n"
        ),
        # The time of one label is not taken from another's.
        "slow": (
            f"{clock}def mask(value):\n    pass_time(0.75 * {DEADLOCK_TIMEOUT})\n    return value\n"
        ),
        # Only its own process finds it late, so the listing always reads the label.
        "late": (
            "from tests._case_label_listing import pass_time_here\n\ndef mask(value):\n"
            f"    pass_time_here((1.25 if value == 'a' else 0.75) * {DEADLOCK_TIMEOUT})\n"
            "    return value\n"
        ),
        "marking": (
            "import pathlib\n\ndef mask(value):\n"
            "    marker = pathlib.Path('marker')\n    seen = marker.exists()\n"
            "    marker.touch()\n    return f'{value} {seen}'\n"
        ),
        "looking": (
            "import os, tempfile\n\ndef mask(value):\n    here = os.getcwd()\n"
            "    named = [os.environ['PWD'], os.environ['TMPDIR'], tempfile.gettempdir()]\n"
            "    return f'{value} {named == [here] * 3}'\n"
        ),
        "removing": (
            "import os, shutil\n\ndef mask(value):\n    shutil.rmtree(os.getcwd())\n"
            "    if value == 'b':\n        os._exit(0)\n    return value\n"
        ),
        # Companions load in the directory the command was started in.
        "reading": (
            "import pathlib\n\nFIXTURE = pathlib.Path('fixture').read_text()\n\n"
            "def mask(value):\n    return f'{FIXTURE} {value}'\n"
        ),
        "closing": (
            "import pathlib, time\nfrom agl import runtime\n\n"
            "CLOSED = pathlib.Path(__file__).with_name('closed')\n\n"
            "def close(value):\n"
            # Long enough for the listing to have read the label.
            "    time.sleep(0.1)\n"
            "    with CLOSED.open('a') as closed:\n        closed.write(value)\n\n"
            "def mask(value):\n    return runtime.state('mask', lambda: value, close=close)\n"
        ),
    }

    assert _shown_labels(tmp_path, companions) == {
        "calling": ("A", "B", "C"),
        "printing": ("a", "b", "c"),
        "hanging": ("a", "<hanging::Secret>", "c"),
        "exiting": ("a", "<exiting::Secret>", "c"),
        "slow": ("a", "b", "c"),
        "late": ("<late::Secret>", "b", "c"),
        "marking": ("a False", "b False", "c False"),
        "looking": ("a True", "b True", "c True"),
        "removing": ("a", "<removing::Secret>", "c"),
        "reading": ("loaded a", "loaded b", "loaded c"),
        "closing": ("a", "b", "c"),
    }
    assert (tmp_path / "attempts").read_text() == "x"
    assert (tmp_path / "closed").read_text() == "abc"


def test_case_label_cleanup_stops_detached_descendants(tmp_path: Path) -> None:
    fifo = tmp_path / "lifetime"
    os.mkfifo(fifo)
    child = (
        f"import os, time; fd = os.open({str(fifo)!r}, os.O_WRONLY); "
        f"print('ready', flush=True); time.sleep({OUTLIVES_DEADLOCK})"
    )
    companion = (
        "import subprocess, sys\n\ndef mask(value):\n"
        f"    child = subprocess.Popen([sys.executable, '-c', {child!r}], "
        "start_new_session=True, stdout=subprocess.PIPE)\n"
        "    child.stdout.readline()\n"
        "    return value\n"
    )

    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert _shown_labels(tmp_path, {"shown": companion}) == {"shown": ("a", "b", "c")}
        readable, _, _ = select.select([fd], [], [], DEADLOCK_TIMEOUT)
        assert readable == [fd]
        assert os.read(fd, 1) == b""
    finally:
        os.close(fd)


def test_a_companion_that_cannot_load_fails_the_file(tmp_path: Path) -> None:
    companion = "raise RuntimeError('broken companion')\n"

    listing = list_cases(tmp_path, _shown_test("shown"), shown=(_SHOWN, companion))

    assert listing.code == 1
    assert "broken companion" in listing.out


@pytest.mark.parametrize(
    ("shown", "expected"), [("names::name(self.key)", ("item a",)), ("other()", None)]
)
def test_a_case_label_loads_only_the_companions_its_show_reaches(
    tmp_path: Path, shown: str, expected: tuple[str, ...] | None
) -> None:
    source = f"""\
import broken
import names

record Item
  key: text

instance Show[Item]
  def show(self) = {shown}

def other() -> text = broken::unused()

@test
@cases([Item("a")])
def check(item: Item) -> unit = ()
"""

    listing = list_cases(
        tmp_path,
        source,
        broken=("extern def unused() -> text\n", 'raise ImportError("no such library")\n'),
        names=(
            'extern def prefix() -> text\ndef name(key: text) -> text = "%{prefix()} %{key}"\n',
            'def prefix():\n    return "item"\n',
        ),
    )

    if expected is None:
        assert listing.code == 1
        assert "no such library" in listing.out
    else:
        assert (listing.code, listing.labels) == (0, {"check": expected})


def test_labels_are_type_names_when_loading_a_companion_does_not_end(tmp_path: Path) -> None:
    companion = (
        "import time\nfrom tests._case_label_listing import pass_time\n"
        f"pass_time({2 * DEADLOCK_TIMEOUT})\ntime.sleep({OUTLIVES_DEADLOCK})\n"
    )

    labels = _shown_labels(tmp_path, {"shown": companion})

    assert labels == {"shown": tuple(f"<shown::Secret>#{position}" for position in (1, 2, 3))}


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

    assert "Oops(quit = <Quit>)" in field
    assert "<Exiting>" in own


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
  third: stops::Mark

program def main() -> unit =
  let mark = stops::Mark("hidden")
  raise Oops(message = "m", first = stops::Stop("a"), second = mark, third = mark)
"""
    own = 'import stops\nprogram def main() -> unit =\n  raise stops::Stopped(message = "hidden")\n'
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)

    fields = run_inline_code(driver, source, roots=agl_roots(stopping)).error
    whole = run_inline_code(driver, own, roots=agl_roots(stopping)).error

    assert fields is not None
    assert whole is not None
    assert fields.type_name == "Oops"
    report = fields.to_message()
    assert "first = <stops::Stop>, second = <stops::Mark>, third = <stops::Mark>" in report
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


_SIGNALLING = """\
import signal

def stop(number: int) -> str:
    signal.raise_signal(number)
    return 'never'
"""


def _exec_each(workdir: Path, programs: dict[str, list[str]]) -> dict[str, list[object]]:
    """The exit status, output and error output of ``agm exec`` on each of *programs*.

    They may import ``stops``, whose ``show`` of ``Stop`` sends this process that signal.
    """
    (workdir / "stops.agl").write_text(_SIGNALLED)
    (workdir / "stops.py").write_text(_SIGNALLING)
    ended: dict[str, list[object]] = {}
    for name, (source, *arguments) in programs.items():
        program = workdir / f"{name}.agl"
        program.write_text(source)
        status: object = 0
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                exec_command.run(
                    ExecArgs(
                        file=str(program), code=None, argument_tokens=["--no-trace", *arguments]
                    )
                )
            except SystemExit as exit_request:
                status = exit_request.code
        ended[name] = [status, out.getvalue(), err.getvalue()]
    return ended


def _reading_parameter(reading: str) -> list[str]:
    """A program reading a parameter by *reading*, and its argument."""
    return [
        "import stops\n\n"
        f"{_MARKED}\n"
        "record Tag\n  label: text\n\n"
        "exception Oops extends Exception\n  mark: Marked\n\n"
        f"instance Parse[Tag]\n  def parse(source, origin) = {reading}\n\n"
        'program def main(tag: Tag) = print("started")\n',
        "value",
    ]


def test_a_termination_while_rendering_or_reading_a_value_ends_the_run(tmp_path: Path) -> None:
    signals = {"terminate": int(signal.SIGTERM), "hang-up": int(signal.SIGHUP)}
    programs: dict[str, list[str]] = {
        "raising": _reading_parameter('raise Oops(message = "no tag", mark = "hidden")')
    }
    for name, number in signals.items():
        programs[f"{name}-cast"] = [
            "import stops\n\n"
            "type issue = decimal\n"
            f"instance Show[issue]\n  def show(self) = stops::stop({number})\n\n"
            "program def main() -> unit =\n  let bad: issue = 1.5\n  let n = bad as int\n"
        ]
        programs[f"{name}-report"] = [
            "import stops\n\n"
            "exception Oops extends Exception\n  first: stops::Stop\n  second: stops::Mark\n\n"
            "program def main() -> unit =\n"
            f'  raise Oops(message = "m", first = stops::Stop({number}),'
            ' second = stops::Mark("hidden"))\n'
        ]
        programs[f"{name}-parameter"] = _reading_parameter(f"Tag(stops::stop({number}))")

    ended = run_callable(_exec_each, tmp_path, {"programs": programs}).value

    status, _, report = ended.pop("raising")
    assert status != 0
    assert "no tag" in report
    assert "hidden" not in report
    assert {name: status for name, (status, _, _) in ended.items()} == {
        f"{name}-{kind}": 128 + number
        for name, number in signals.items()
        for kind in ("cast", "report", "parameter")
    }
    for name in signals:
        report = ended[f"{name}-report"][2]
        assert "first = <stops::Stop>, second = <stops::Mark>" in report
        assert "hidden" not in report
        assert "started" not in ended[f"{name}-parameter"][1]


def _repls_until_signalled(
    workdir: Path, sessions: dict[str, list[str]]
) -> dict[str, list[object]]:
    """The exit status and output of a REPL reading each of *sessions*, then ``"alive"``."""
    (workdir / "stops.agl").write_text(_SIGNALLED)
    (workdir / "stops.py").write_text(_SIGNALLING)
    ended: dict[str, list[object]] = {}
    for name, entries in sessions.items():
        session = open_session(cwd=workdir)
        written: list[str] = []
        lines = iter(["import stops", *entries, '"alive"'])

        def read(lines: Iterator[str] = lines) -> str:
            for line in lines:
                return line
            raise EOFError

        status: object = 0
        try:
            with terminating_signals_exit():
                run_repl_loop(session, reader=read, writer=written.append)
        except SystemExit as exit_request:
            status = exit_request.code
        ended[name] = [status, "\n".join(written)]
    return ended


def test_a_termination_during_a_show_ends_the_repl(tmp_path: Path) -> None:
    stop = f"stops::Stop({int(signal.SIGTERM)})"
    oops = "exception Oops extends Exception\n  stop: stops::Stop"
    raised = f'raise Oops(message = "m", stop = {stop})'
    saved = tmp_path / "saved.agl"
    saved.write_text(f"{oops}\n{raised}\n")
    sessions = {
        "echo": ([stop], ""),
        "bindings": ([":set echo off", f"let stop = {stop}", ":bindings"], ""),
        "uncaught": ([oops, raised], "Oops(stop = <stops::Stop>)"),
        "own-show": (
            [
                "exception Stopped extends Exception",
                f"instance Show[Stopped]\n  def show(self) = stops::stop({int(signal.SIGTERM)})",
                'raise Stopped(message = "hidden")',
            ],
            "<Stopped>",
        ),
        "load": ([f":load {saved}"], "Oops(stop = <stops::Stop>)"),
    }
    entries = {name: lines for name, (lines, _) in sessions.items()}

    ended = run_callable(_repls_until_signalled, tmp_path, {"sessions": entries}).value

    assert {
        name: (status, sessions[name][1] in output, "alive" in output)
        for name, (status, output) in ended.items()
    } == dict.fromkeys(sessions, (128 + signal.SIGTERM, True, False)), ended


# An alias of ``text`` whose ``Show`` adds a marker, so every host message must show it.
_MARKED = """\
type Marked = text

instance Show[Marked]
  def show(self) = "#" ++ self as text
"""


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

    assert 'Oops(box = "<#a>", told = "#a, box of #a")' in report


def test_the_repl_echoes_what_inferred_members_built() -> None:
    session = _session(_INFERRED, 'let mark: Marked = "a"')

    assert _echo(session, "Box(mark)") == "<#a>"
    assert _echo(session, "mark.name()") == '"#a"'
    assert _echo(session, "Box(mark).name()") == '"box of #a"'
    assert session.eval_entry("let box = Box(mark)").ok
    assert "box : Box[Marked] = <#a>" in _meta(session, ":bindings")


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

    assert "Oops(grown = <Sprouting[bool]>, code = 1)" in report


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


def test_case_labels_name_cases_by_a_field_shown_by_its_instance(tmp_path: Path) -> None:
    """A case is named by its type's show, else by its labelling field's, else by its type."""
    declarations = f"""\
{_INFERRED}
{_SPROUTING}
type Hidden = text

instance Show[Hidden]
  def show(self) = raise Abort(message = "no")

record Only
  name: Marked

record Second
  id: int
  key: Marked

record Preferred
  id: Marked
  name: text

record Generic[T]
  name: T

enum Either =
  | One(name: Marked)
  | Two

record Listed
  name: text
  rest: array[Marked]

record Unlabelled
  tags: array[Marked]

record Raising
  key: Hidden

record Calling
  mark: Marked

instance Show[Calling]
  def show(self) = self.mark.name()

record Grown
  name: text
  grown: Sprouting[bool]
"""
    cases = {
        "only-field": ("Only", 'Only("a")', "#a"),
        "second-field": ("Second", 'Second(1, "a")', "#a"),
        "preferred-field": ("Preferred", 'Preferred("a", "plain")', "plain"),
        "generic-field": ("Generic[Marked]", 'Generic("a")', "#a"),
        "variant-field": ("Either", 'One("a")', "#a"),
        "unshown-field": ("Listed", 'Listed("a", ["b"])', "a"),
        "no-field": ("Unlabelled", 'Unlabelled(["a"])', "#1"),
        "raising-field": ("Raising", 'Raising("hidden")', "<Raising>"),
        "alias": ("Marked", '"a"', "#a"),
        "array-of-alias": ("array[Marked]", '["a"]', "#1"),
        "inferred-constraint": ("Box[Marked]", 'Box("a")', "<#a>"),
        "inferred-member": ("Calling", 'Calling("a")', "#a"),
        "no-finite-plan": ("Sprouting[bool]", _SPROUT, "#1"),
        "field-with-no-finite-plan": ("Grown", f'Grown("first", {_SPROUT})', "<Grown>"),
    }
    source = declarations + "".join(
        _table("", type_name, case, test) for test, (type_name, case, _) in cases.items()
    )

    assert _labels(tmp_path, source) == {test: (label,) for test, (_, _, label) in cases.items()}
