"""Shell fakes and call logs: ``fake-exec``, ``script-exec`` and ``ShellCall::run``."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.ids import FunctionId
from agnette.agl.runtime import test_context
from agnette.agl.semantics.values import IrClosureValue, TextValue
from tests._agl_helpers import (
    agl_roots,
    session_sandbox_context,
    write_sandbox_home,
    write_transparent_sandbox_shims,
)
from tests._agl_testing_helpers import (
    assert_outside_test_error,
    assert_passes,
    run_the_test,
    source_of_test,
)
from tests.agl.isolated_runner import run_callable

pytestmark = pytest.mark.usefixtures("work_dir")

_HEADER = """import std/test::*
"""


def _check(body: str, *, header: str = "") -> str:
    """The source of a test running *body* below the module's imports and *header*."""
    return source_of_test(body, header=f"{_HEADER}{header}")


def _passes(directory: Path, body: str, *, header: str = "") -> None:
    assert_passes(directory, _check(body, header=header))


def test_a_faked_command_is_not_run_and_its_call_is_returned(tmp_path: Path) -> None:
    body = f"""let calls = fake-exec(fn(call) =>
  ShellResult("faked %{{call.command}}", 0, ""))
assert-eq(calls.size(), 0)
let out: text = exec "touch ran"
assert-eq(out, "faked touch ran")
assert-eq(calls.size(), 1)
let call = calls.all()[0]
assert-eq(call.command, "touch ran")
assert-eq(call.cwd, "{tmp_path}")
assert-eq(call.env["PATH"], std/env::getenv("PATH"))
assert-eq(call.timeout, None)
assert-eq(call.sandbox, None)
"""

    _passes(tmp_path, body, header="import std/env\n")

    assert not (tmp_path / "ran").exists()


def test_a_call_records_every_operand_of_exec(tmp_path: Path) -> None:
    body = f"""let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
let limits = Sandbox(memory = Some("1G"), swap = None, settings = Some("s.json"), patch = false)
exec::[unit]("make", env = std/env::Environ({{"A": "b"}}), cwd = Some("sub"),
  timeout = Some(1.5 * 60), sandbox = Some(limits))
let call = calls.all()[0]
assert-eq(call.command, "make")
assert-eq(call.cwd, "{tmp_path}/sub")
assert-eq(call.env, {{"A": "b"}})
assert-eq(call.timeout, Some(90))
assert(call.sandbox is Some)
let recorded = call.sandbox.unwrap()
assert(recorded.memory is Some)
assert(recorded.swap is None)
assert-eq(recorded.settings, Some("s.json"))
assert(not recorded.patch)
exec::[unit]("make", sandbox = Some(Sandbox()))
let defaults = calls.all()[1].sandbox.unwrap()
assert(defaults.memory is Default)
assert(defaults.swap is Default)
"""

    _passes(tmp_path, body, header="import std/env\nimport std/sandbox::Sandbox\n")


def test_a_call_records_the_timeout_it_was_given(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
exec::[unit]("make", timeout = Some(minute / 7))
assert-eq(calls.all()[0].timeout, Some(minute / 7))
"""

    _passes(tmp_path, body, header="import std/time::minute\n")


def test_a_faked_result_is_decoded_as_a_real_one(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(call) =>
  if call.command == "fails" => ShellResult("out\\n", 3, "err\\n")
  else => ShellResult("[1, 2]\\n", 0, ""))
let numbers: array[int] = exec "list"
assert-eq(numbers, [1, 2])
let printed: text = exec "list"
assert-eq(printed, "[1, 2]")
let whole = shell "list"
assert-eq(whole.stdout, "[1, 2]\\n")
let failed = shell "fails"
assert-eq(failed.exit-code, 3)
assert-eq(failed.stderr, "err\\n")
try
  let out: text = exec "fails"
  assert(false)
catch ExecError as error =>
  assert-eq(error.exit-code, 3)
  assert-eq(error.stdout, "out")
  assert-eq(error.stderr, "err")
  assert(not error.timed-out)
"""

    _passes(tmp_path, body)


def test_a_retry_after_unparsable_output_calls_the_handler_again(tmp_path: Path) -> None:
    body = """var replies = ["nonsense", "7"]
let calls = fake-exec(fn(_) => ShellResult(replies.remove-at(0), 0, ""))
let number: int = exec("count", parse-error-retries = 1)
assert-eq(number, 7)
assert-eq(calls.size(), 2)
"""

    _passes(tmp_path, body)


def test_a_faked_timeout_reaches_the_caller_of_exec_and_shell(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(call) =>
  raise ExecError(call.command, -9, "partial", "", true, message = "slow"))
for run in [fn() => exec::[unit]("slow"), fn() => shell("slow") |> ignore] do
  try
    run()
    assert(false)
  catch ExecError as error =>
    assert(error.timed-out)
    assert-eq(error.exit-code, -9)
    assert-eq(error.stdout, "partial")
done
assert-eq(calls.size(), 2)
"""

    _passes(tmp_path, body)


def test_git_ref_completion_uses_shell_fake_and_timeout(tmp_path: Path) -> None:
    body = """std/config::timeout := Some(2)
std/env::environ.set("GIT_DIR", "fake-repo")
let calls = fake-exec(fn(_) => ShellResult("cmVmcy9oZWFkcy90b3BpYwl0b3BpYwr/CgowCg==", 0, ""))
assert-eq(completions::[ref](""), ["HEAD", "topic"])
let call = calls.all()[0]
assert(call.command.contains("for-each-ref"))
assert-eq(call.env["GIT_DIR"], "fake-repo")
assert-eq(call.timeout, Some(2))
let _ = fake-exec(fn(_) => ShellResult("", 127, "missing base64"))
assert-eq(completions::[ref](""), [])
let _ = fake-exec(fn(call) =>
  raise ExecError(call.command, -9, "", "", true, message = "slow"))
try
  let _ = completions::[ref]("")
  assert(false)
catch ExecError as error =>
  assert(error.timed-out)
"""
    _passes(tmp_path, body, header="import std/git::ref\nimport std/config\nimport std/env\n")


def test_the_last_fake_wins_and_replaced_calls_are_kept(tmp_path: Path) -> None:
    body = """let first = fake-exec(fn(_) => ShellResult("1", 0, ""))
let a: text = exec "a"
let second = fake-exec(fn(_) => ShellResult("2", 0, ""))
let b: text = exec "b"
assert-eq([a, b], ["1", "2"])
assert-eq(first.all().map(.command), ["a"])
assert-eq(second.all().map(.command), ["b"])
let third = script-exec([ShellResult("3", 0, "")])
let c: text = exec "c"
assert-eq(c, "3")
assert-eq(third.size(), 1)
assert-eq(second.size(), 1)
"""

    _passes(tmp_path, body)


def test_a_call_is_recorded_when_the_handler_raises(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(_) => raise Abort(message = "no"))
assert(raised(fn() => exec "a") is Abort)
assert-eq(calls.all().map(.command), ["a"])
"""

    _passes(tmp_path, body, header="import std/errors::Abort\n")


def test_a_handler_reaches_the_real_shell_and_no_agent_or_http(tmp_path: Path) -> None:
    header = """import std/http
import std/test-http::allow-real-http

def answer(call: ShellCall) -> ShellResult =
  if call.command != "printf ran" =>
    ShellResult("faked", 0, "")
  else =>
    let ran = call.run()
    let prompted = raised(fn() => ask("hi"))
    let fetched = raised(fn() => http::get("https://example.invalid/"))
    assert(prompted is BlockedEffectError and fetched is BlockedEffectError)
    let real: text = exec "printf real"
    ShellResult("%{ran.stdout} %{real}", 0, "")
"""
    body = """let agents = fake-agent(fn(_) => "faked")
allow-real-http()
let calls = fake-exec(answer)
let out: text = exec "printf ran"
assert-eq(out, "ran real")
assert-eq([calls.size(), agents.size()], [1, 0])
"""

    error, refused = run_the_test(tmp_path, _check(body, header=header))

    assert error is None
    assert refused == ["agent", "http"]


def test_an_editor_is_not_a_shell_command(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
std/os::edit("edited", env = std/env::environ.extended({"VISUAL": "", "EDITOR": "touch"}))
assert-eq(calls.size(), 0)
"""

    _passes(tmp_path, body, header="import std/env\nimport std/os\n")

    assert (tmp_path / "edited").exists()


def test_a_fake_installed_by_a_handler_applies_afterwards(tmp_path: Path) -> None:
    header = """
def answer(call: ShellCall) -> ShellResult =
  let later = fake-exec(fn(_) => ShellResult("later", 0, ""))
  let real: text = exec "printf now"
  ShellResult(real, 0, "")
"""
    body = """let calls = fake-exec(answer)
let first: text = exec "a"
let second: text = exec "b"
assert-eq([first, second], ["now", "later"])
assert-eq(calls.size(), 1)
"""

    _passes(tmp_path, body, header=header)


def test_a_script_replies_in_order_and_fails_once_exhausted(tmp_path: Path) -> None:
    source = f"""{_HEADER}
@test
def check() -> unit =
  let calls = script-exec([ShellResult("1", 0, ""), ShellResult("2", 1, "")])
  let first: text = exec "a"
  let second = shell "b"
  assert-eq(first, "1")
  assert-eq(second.exit-code, 1)
  assert-eq(calls.all().map(.command), ["a", "b"])
  let third: text = exec "c"
  assert(false)
"""

    error, _ = run_the_test(tmp_path, source)

    assert error is not None
    assert error.type_name == "AssertionError"
    assert "2" in str(error.fields["message"])
    assert error.line == source.splitlines().index('  let third: text = exec "c"') + 1


def test_a_git_function_runs_against_a_fake(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(_) => ShellResult("/repo\\n", 0, ""))
assert-eq(git::root(), "/repo")
assert(calls.all()[0].command.starts-with("git "))
assert-eq(calls.all()[0].env["GIT_TERMINAL_PROMPT"], "0")
"""

    _passes(tmp_path, body, header="import std/git\n")


def test_run_forwards_the_call_to_the_real_shell(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    body = """let calls = fake-exec(fn(call) =>
  if call.command == "faked" => ShellResult("faked", 0, "") else => call.run())
let out: text = exec("printenv A; pwd -P",
  env = std/env::environ.extended({"A": "forwarded"}), cwd = Some("sub"))
assert(out.starts-with("forwarded\\n") and out.ends-with("/sub"))
let kept: text = exec "faked"
assert-eq(kept, "faked")
let late = raised(fn() => exec("sleep 30", timeout = Some(0.05)))
assert(late is ExecError)
assert-eq(calls.size(), 3)
"""

    _passes(tmp_path, body, header="import std/env\n")


def test_run_works_outside_a_handler_and_leaves_the_fake_installed(tmp_path: Path) -> None:
    body = """let calls = fake-exec(fn(_) => ShellResult("faked", 0, ""))
let built = ShellCall("printf real", ".", std/env::environ.vars, None, None)
assert-eq(built.run().stdout, "real")
let out: text = exec "a"
assert-eq(out, "faked")
assert-eq(calls.size(), 1)
"""

    _passes(tmp_path, body, header="import std/env\n")


def test_run_forwards_a_sandboxed_command_to_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    write_sandbox_home(home)
    bin_dir, markers = tmp_path / "bin", tmp_path / "markers"
    write_transparent_sandbox_shims(bin_dir, log_dir=markers)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    body = f"""let calls = fake-exec(fn(call) => call.run())
let out: text = exec("pwd", sandbox = Some(Sandbox(memory = Some("1234M"), swap = None)))
assert(out.ends-with("{tmp_path.name}"))
assert-eq(calls.size(), 1)
"""

    error, _ = run_the_test(
        tmp_path,
        _check(body, header="import std/sandbox::Sandbox\n"),
        get_sandbox_context=session_sandbox_context(home),
    )

    assert error is None
    assert (markers / "srt").exists()
    assert "MemoryMax=1234M" in (markers / "systemd-run").read_text().splitlines()


def test_a_relative_directory_is_recorded_as_the_one_it_names_then(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "other").mkdir()
    body = f"""let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
exec::[unit]("pwd -P", cwd = Some("sub"))
exec::[unit]("pwd -P", cwd = Some("{tmp_path}/other"))
std/os::chdir("other")
assert-eq(calls.all().map(.cwd), ["{tmp_path}/sub", "{tmp_path}/other"])
assert(calls.all()[0].run().stdout.trim().ends-with("/sub"))
"""

    _passes(tmp_path, body, header="import std/os\n")


def test_a_removed_directory_fails_only_a_call_that_needs_it(tmp_path: Path) -> None:
    (tmp_path / "gone").mkdir()
    body = f"""std/os::chdir("gone")
exec::[unit]("rmdir ../gone")
let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
exec::[unit]("absolute", cwd = Some("{tmp_path}"))
let cwds: array[Option[text]] = [None, Some("sub")]
for cwd in cwds do
  try
    exec::[unit]("needs it", cwd = cwd)
    assert(false, "no error")
  catch FsError as error =>
    assert-eq(error.operation, "cwd")
done
assert-eq(calls.all().map(.command), ["absolute"])
"""

    _passes(tmp_path, body, header="import std/fs::FsError\nimport std/os\n")


def test_a_directory_that_is_not_text_fails_only_a_call_that_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = os.fsencode(tmp_path) + b"/\xff"
    os.mkdir(directory)
    body = f"""let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
exec::[unit]("absolute", cwd = Some("{tmp_path}"))
let cwds: array[Option[text]] = [None, Some("sub")]
for cwd in cwds do
  try
    exec::[unit]("needs it", cwd = cwd)
    assert(false, "no error")
  catch EncodingError =>
    ()
done
assert-eq(calls.all().map(.command), ["absolute"])
"""
    source = _check(body, header="import std/errors::EncodingError\n")
    monkeypatch.chdir(os.fsdecode(directory))

    assert run_the_test(tmp_path, source) == (None, [])


def test_a_handler_is_called_without_a_location(tmp_path: Path) -> None:
    context = test_context.TestContext(tmp_path / "blocked")
    handler = IrClosureValue(FunctionId(0), ())
    context.bind(
        nominals=NO_BUILTIN_DECLARATIONS,
        sources={},
        user_site=lambda location: (None, None),
        invoke=lambda function, args, location: TextValue(f"{location}"),
    )

    assert context.call_handler(handler, ()) == TextValue("None")


_FORKING = """import std/ps

def one(name: text) -> unit =
  let out: text = exec "%{name}"
  ()

def numbered(name: text) -> text = exec "%{name}"
"""


def _calls_from_forks(workdir: Path) -> None:
    body = """let calls = fake-exec(fn(call) => ShellResult(call.command, 0, ""))
let waited = ps::wait-all(["a", "b", "c"].map(fn(name) => ps::fork(fn() => one(name))))
one("d")
let commands = calls.all().map(.command)
assert-eq(commands.size(), 4)
assert(["a", "b", "c"].all(fn(name) => commands.contains(name)))
assert-eq(commands[3], "d")
"""
    _passes(workdir, body, header=_FORKING)


def _script_shared_by_forks(workdir: Path) -> None:
    body = """let calls = script-exec([
  ShellResult("1", 0, ""),
  ShellResult("2", 0, ""),
  ShellResult("3", 0, ""),
])
let replies = ps::wait-all(["a", "b", "c"].map(fn(name) => ps::fork(fn() => numbered(name))))
assert(["1", "2", "3"].all(fn(reply) => replies.contains(reply)))
assert-eq(calls.size(), 3)
try
  let extra = numbered("d")
  assert(false, "no error")
catch AssertionError as error =>
  assert(error.message.contains("3"))
"""
    _passes(workdir, body, header=_FORKING)


def _fake_installed_in_a_fork(workdir: Path) -> None:
    header = """import std/ps

def faked() -> array[text] =
  let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
  exec::[unit]("child")
  calls.all().map(.command)
"""
    body = """let mine = fake-exec(fn(_) => ShellResult("", 0, ""))
let theirs = ps::wait(ps::fork(faked))
assert-eq(theirs, ["child"])
assert-eq(mine.size(), 0)
"""
    _passes(workdir, body, header=header)


def _directory_changed_in_a_fork(workdir: Path) -> None:
    (workdir / "sub" / "inner").mkdir(parents=True)
    header = f"""import std/os
import std/ps

def elsewhere() -> unit =
  std/os::chdir("{workdir}/sub")
  exec::[unit]("pwd -P", cwd = Some("inner"))
"""
    body = f"""let calls = fake-exec(fn(_) => ShellResult("", 0, ""))
ps::wait(ps::fork(elsewhere))
assert-eq(calls.all()[0].cwd, "{workdir}/sub/inner")
assert(calls.all()[0].run().stdout.trim().ends-with("/sub/inner"))
"""
    _passes(workdir, body, header=header)


@pytest.mark.parametrize(
    "scenario",
    [
        _calls_from_forks,
        _script_shared_by_forks,
        _fake_installed_in_a_fork,
        _directory_changed_in_a_fork,
    ],
)
def test_forked_processes_share_the_call_logs(
    scenario: Callable[[Path], None], tmp_path: Path
) -> None:
    run_callable(scenario, tmp_path)


@pytest.mark.parametrize(
    "call",
    [
        'fake-exec(fn(_) => ShellResult("", 0, ""))',
        "script-exec([])",
        'ShellCall("touch ran", ".", {}, None, None).run()',
    ],
)
def test_outside_a_test_the_fakes_raise(call: str, tmp_path: Path) -> None:
    assert_outside_test_error(tmp_path, _HEADER, call)
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize(
    "use",
    [
        'Calls::[text]("log")',
        'fake-exec(fn(_) => ShellResult("", 0, "")) with log = "other"',
    ],
    ids=["construct", "update"],
)
def test_calls_are_made_only_by_the_fakes(use: str, tmp_path: Path) -> None:
    source = f"""{_HEADER}
program def main() -> unit =
  let _ = {use}
"""
    entry = tmp_path / "entry.agl"
    entry.write_text(source)

    prepared = PipelineDriver.prepare_program(source, entry_path=entry, roots=agl_roots(tmp_path))
    driver = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = driver.run_prepared(prepared, select_default_program=True)

    assert result.diagnostics != []
