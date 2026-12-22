"""HTTP fakes: ``fake-http`` and ``allow-real-http``."""

from __future__ import annotations

import http.server
from pathlib import Path

import pytest

from agnette.core import http as core_http
from tests._agl_testing_helpers import (
    assert_outside_test_error,
    assert_passes,
    run_the_test,
    source_of_test,
)
from tests._http_helpers import install as install_http
from tests._http_helpers import loopback_server
from tests.agl.isolated_runner import run_callable

# Bound at import, before the suite's guard replaces it with one refusing every request.
_OPEN_SESSION = core_http.open_session

_HEADER = """import std/test::*
import std/test-http::*
import std/http
import std/http::{HttpDecodeError, HttpStatusError, HttpTimeoutError}
import std/fs
"""

_ECHO = """
def echo(call: HttpCall) -> http::Response =
  http::Response(200, http::headers({}), "%{call.method.render()} %{call.url}", call.url,
    call.method, {}, 0.5)
"""


def _source(body: str, *, header: str = "") -> str:
    return source_of_test(body, header=f"{_HEADER}{header}")


def _passes(directory: Path, body: str, *, header: str = "") -> None:
    assert_passes(directory, _source(body, header=header))


def _passes_answering(
    directory: Path,
    response: str,
    body: str,
    *,
    status: int = 200,
    headers: str = "{}",
) -> None:
    """Require *body* to pass after faking every request with a reply of body *response*."""
    header = f"""
def answer(call: HttpCall) -> http::Response =
  http::Response({status}, http::headers({headers}), {response}, call.url, call.method, {{}}, 0)
"""
    _passes(directory, f"let _calls = fake-http(answer)\n{body}", header=header)


@pytest.fixture(autouse=True)
def _work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("verb", ["get", "post", "put", "patch", "delete", "options", "head"])
def test_every_request_function_reaches_the_fake(tmp_path: Path, verb: str) -> None:
    method = verb.capitalize()
    url = "https://example.invalid/a"
    functions = (
        []
        if verb == "options"
        else [
            f'http::{verb}("{url}")',
            f'http::try-{verb}("{url}").unwrap()',
            f'http::client().{verb}("{url}")',
            f'http::client().try-{verb}("{url}").unwrap()',
        ]
    )
    functions += [
        f'http::request(http::{method}, "{url}")',
        f'http::try-request(http::{method}, "{url}").unwrap()',
        f'http::client().request(http::{method}, "{url}")',
        f'http::client().try-request(http::{method}, "{url}").unwrap()',
    ]
    expected = "" if verb == "head" else f"{verb.upper()} {url}"
    body = "let calls = fake-http(echo)\n" + "".join(
        f'assert-eq({call}.body, "{expected}")\n' for call in functions
    )
    body += f"assert-eq(calls.size(), {len(functions)})\n"
    body += f'assert(calls.all().all(fn(call) => call.method.render() == "{verb.upper()}"))\n'

    _passes(tmp_path, body, header=_ECHO)


def test_downloads_save_the_fake_body(tmp_path: Path) -> None:
    body = """let calls = fake-http(echo)
let first = http::download("https://example.invalid/a", "first")
let second = http::client().download("https://example.invalid/b", "second")
assert-eq([first.body, second.body], ["", ""])
assert-eq(calls.size(), 2)
"""

    _passes(tmp_path, body, header=_ECHO)

    assert (tmp_path / "first").read_text() == "GET https://example.invalid/a"
    assert (tmp_path / "second").read_text() == "GET https://example.invalid/b"


def test_the_receive_mode_applies_to_the_fake_response(tmp_path: Path) -> None:
    _passes_answering(
        tmp_path,
        '"héllo"',
        """let url = "https://example.invalid/"
assert-eq(http::get(url).body, "héllo")
assert-eq(http::get(url, receive = http::Ignore).body, "")
assert(not std/fs::exists("saved"))
assert-eq(http::get(url, receive = http::Save("saved")).body, "")
""",
    )

    assert (tmp_path / "saved").read_text() == "héllo"


def test_a_failing_save_raises_fs_error(tmp_path: Path) -> None:
    (tmp_path / "taken").mkdir()

    _passes_answering(
        tmp_path,
        '"x"',
        """let failed = raised(fn() => http::download("https://example.invalid/", "taken"))
assert(failed is std/fs::FsError)
""",
    )


def test_a_head_request_saves_nothing(tmp_path: Path) -> None:
    _passes_answering(
        tmp_path,
        '"x"',
        """let response = http::head("https://example.invalid/", receive = http::Save("saved"))
assert-eq(response.body, "")
""",
    )

    assert not (tmp_path / "saved").exists()


@pytest.mark.parametrize("charset", ["iso-8859-1", "utf-16", "utf-8"])
def test_the_body_travels_in_the_declared_charset(tmp_path: Path, charset: str) -> None:
    _passes_answering(
        tmp_path,
        '"héllo"',
        """assert-eq(http::get("https://example.invalid/").body, "héllo")
let _ = http::download("https://example.invalid/", "saved")
""",
        headers=f'{{"Content-Type": "text/plain; charset={charset}"}}',
    )

    assert (tmp_path / "saved").read_bytes() == "héllo".encode(charset)


@pytest.mark.parametrize("charset", ["utf-7", "no-such-charset", "ascii"])
def test_an_undecodable_fake_response_raises_decode_error(tmp_path: Path, charset: str) -> None:
    _passes_answering(
        tmp_path,
        '"héllo"',
        f"""try
  let _ = http::get("https://example.invalid/")
  assert(false)
catch HttpDecodeError as error =>
  assert-eq(error.encoding, "{charset}")
  assert-eq(error.status, 201)
  assert-eq(error.headers.get("x-kept"), "yes")
""",
        status=201,
        headers=f'{{"Content-Type": "text/plain; charset={charset}", "X-Kept": "yes"}}',
    )


@pytest.mark.parametrize("receive", ["http::Decode", 'http::Save("saved")'])
def test_a_body_its_charset_cannot_carry_raises_decode_error(tmp_path: Path, receive: str) -> None:
    _passes_answering(
        tmp_path,
        '"€"',
        f"""try
  let _ = http::get("https://example.invalid/", receive = {receive})
  assert(false)
catch HttpDecodeError as error =>
  assert-eq(error.encoding, "iso-8859-1")
""",
        headers='{"Content-Type": "text/plain; charset=iso-8859-1"}',
    )

    assert not (tmp_path / "saved").exists()


def test_an_ignored_body_needs_no_charset(tmp_path: Path) -> None:
    _passes_answering(
        tmp_path,
        '"€"',
        """let response = http::get("https://example.invalid/", receive = http::Ignore)
assert-eq(response.body, "")
""",
        headers='{"Content-Type": "text/plain; charset=iso-8859-1"}',
    )


def test_a_faked_redirect_is_the_final_response(tmp_path: Path) -> None:
    _passes_answering(
        tmp_path,
        '"moved"',
        """let response = http::get("https://example.invalid/", follow-redirects = true)
assert-eq(response.status, 302)
assert-eq(response.body, "moved")
""",
        status=302,
        headers='{"Location": "https://other.invalid/"}',
    )


def test_the_replys_method_does_not_decide_the_body(tmp_path: Path) -> None:
    header = """
def answer(call: HttpCall) -> http::Response =
  http::Response(200, http::headers({}), "kept", call.url, http::Head, {}, 0)
"""
    body = """let _calls = fake-http(answer)
let response = http::get("https://example.invalid/")
assert-eq(response.body, "kept")
assert(response.method is http::Head)
"""

    _passes(tmp_path, body, header=header)


@pytest.mark.parametrize("status", [404, 500])
def test_error_statuses_are_those_of_real_responses(tmp_path: Path, status: int) -> None:
    _passes_answering(
        tmp_path,
        '"sorry"',
        f"""let response = http::get("https://example.invalid/")
assert-eq(response.status, {status})
assert(not response.ok())
try
  let _ = response.raise-for-status()
  assert(false)
catch HttpStatusError as error =>
  assert-eq(error.response.body, "sorry")
""",
        status=status,
    )


def test_the_response_url_method_cookies_and_elapsed_are_the_handlers(tmp_path: Path) -> None:
    header = """
def answer(call: HttpCall) -> http::Response =
  http::Response(200, http::Headers({"X-Mixed": "v"}), "body", "https://other.invalid/",
    http::Other("GET"), {"session": "s"}, 1.000000000000000001)
"""
    body = """let calls = fake-http(answer)
let response = http::post("https://example.invalid/")
assert-eq(response.url, "https://other.invalid/")
assert(response.method is http::Other)
assert-eq(response.cookies, {"session": "s"})
assert-eq(response.elapsed, 1.000000000000000001)
assert-eq(response.headers.get("X-Mixed"), "v")
"""

    _passes(tmp_path, body, header=header)


def test_a_call_describes_the_request_as_sent(tmp_path: Path) -> None:
    body = """let calls = fake-http(echo)
let _ = http::post("https://example.invalid/p?a=1&a=2&flag",
  query = {"b": "x y"}, headers = http::Headers({"X-Trace": "T"}),
  body = http::Json({"n": 1.50}), auth = http::Basic("u", "p"), cookies = {"c": "1", "d": "2"})
let call = calls.all()[0]
assert-eq(call.url, "https://example.invalid/p?a=1&a=2&flag")
assert-eq(call.params.map(fn(pair) => "%{pair.first}=%{pair.second}"),
  ["a=1", "a=2", "flag=", "b=x y"])
assert-eq(call.headers.entries, {
  "x-trace": "T",
  "content-type": "application/json",
  "authorization": "Basic dTpw",
  "cookie": "c=1; d=2",
})
assert-eq(call.body, "{\\"n\\": 1.50}")
"""

    _passes(tmp_path, body, header=_ECHO)


def test_a_call_reports_the_effective_headers_and_body(tmp_path: Path) -> None:
    body = """let calls = fake-http(echo)
let url = "https://example.invalid/"
let own = http::Headers({"Authorization": "own", "Cookie": "a=1", "Content-Type": "old"})
let _ = http::post(url, headers = own, auth = http::Bearer("t"), cookies = {"b": "2"},
  body = http::Text("raw", "text/csv"))
let _ = http::post(url, headers = own)
let _ = http::post(url, body = http::Form({"k": "v w"}))
let _ = http::get(url)
let all = calls.all()
assert-eq(all[0].headers.entries,
  {"authorization": "Bearer t", "cookie": "a=1; b=2", "content-type": "text/csv"})
assert-eq(all[0].body, "raw")
assert-eq(all[1].headers.entries,
  {"authorization": "own", "cookie": "a=1", "content-type": "old"})
assert-eq(all[2].headers.get("content-type"), "application/x-www-form-urlencoded")
assert-eq(all[2].body, "k=v+w")
assert-eq(all[3].headers.entries, {})
assert-eq(all[3].body, "")
assert-eq(all[3].params.size(), 0)
"""

    _passes(tmp_path, body, header=_ECHO)


def test_a_call_includes_the_defaults_of_a_client(tmp_path: Path) -> None:
    body = """let calls = fake-http(echo)
let api = http::client(base-url = Some("https://example.invalid/v1/"),
  headers = http::headers({"X-Client": "c", "X-Both": "client"}), auth = http::Bearer("t"),
  cookies = {"s": "1"})
let _ = api.get("users", query = {"q": "1"}, headers = http::headers({"x-both": "call"}))
let call = calls.all()[0]
assert-eq(call.url, "https://example.invalid/v1/users")
assert-eq(call.headers.entries,
  {"x-client": "c", "x-both": "call", "authorization": "Bearer t", "cookie": "s=1"})
assert-eq(call.params.map(.first), ["q"])
"""

    _passes(tmp_path, body, header=_ECHO)


@pytest.mark.parametrize(
    ("call", "error"),
    [
        ('http::get("no-scheme")', "HttpUrlError"),
        ('http::get("ftp://example.invalid/")', "HttpUrlError"),
        ('http::request(http::Other("A B"), "https://example.invalid/")', "HttpRequestError"),
        (
            'http::get("https://example.invalid/", headers = http::headers({"a": "b\\nc"}))',
            "HttpRequestError",
        ),
    ],
)
def test_an_unsendable_request_fails_before_the_fake(tmp_path: Path, call: str, error: str) -> None:
    body = f"""let calls = fake-http(echo)
assert(raised(fn() => {call}) is http::{error})
assert-eq(calls.size(), 0)
"""

    _passes(tmp_path, body, header=_ECHO)


def test_an_exception_of_the_handler_propagates(tmp_path: Path) -> None:
    header = """
def answer(call: HttpCall) -> http::Response =
  raise http::HttpTimeoutError(url = call.url, method = call.method, message = "slow",
    timeout = "1s")
"""
    body = """let calls = fake-http(answer)
try
  let _ = http::get("https://example.invalid/")
  assert(false)
catch HttpTimeoutError as error =>
  assert-eq(error.timeout, "1s")
assert(http::try-get("https://example.invalid/") is Err)
assert-eq(calls.size(), 2)
"""

    _passes(tmp_path, body, header=header)


def test_a_handler_reaches_the_real_shell_and_no_agent_or_http(tmp_path: Path) -> None:
    header = """
def answer(call: HttpCall) -> http::Response =
  let real: text = exec "printf real"
  let prompted = raised(fn() => ask("hi"))
  let fetched = raised(fn() => http::get(call.url))
  assert(prompted is BlockedEffectError and fetched is BlockedEffectError)
  http::Response(200, http::headers({}), real, call.url, call.method, {}, 0)
"""
    body = """let shell = fake-exec(fn(_) => ExecResult("faked", 0, "", false))
let agents = fake-agent(fn(_) => "faked")
let calls = fake-http(answer)
assert-eq(http::get("https://example.invalid/").body, "real")
assert-eq([calls.size(), shell.size(), agents.size()], [1, 0, 0])
"""

    error, refused = run_the_test(tmp_path, _source(body, header=header))

    assert error is None
    assert refused == ["agent", "http"]


def test_requests_are_blocked_without_a_fake(tmp_path: Path) -> None:
    body = 'assert(raised(fn() => http::get("https://example.invalid/")) is BlockedEffectError)\n'

    error, refused = run_the_test(tmp_path, _source(body))

    assert error is None
    assert refused == ["http"]


def test_a_refusal_names_the_functions_that_fake_and_allow(tmp_path: Path) -> None:
    body = """let message = raised(fn() => http::get("https://example.invalid/")).message
assert(message.contains("fake-http") and message.contains("allow-real-http"))
"""

    error, refused = run_the_test(tmp_path, _source(body))

    assert (error, refused) == (None, ["http"])


_SERVED = {"status": 200, "body": "served"}


def test_allow_real_http_and_fake_http_replace_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = install_http(monkeypatch, [_SERVED, _SERVED])
    body = """let url = "https://example.invalid/"
let first = fake-http(echo)
allow-real-http()
assert-eq(http::get(url).body, "served")
let second = fake-http(echo)
assert-eq(http::get(url).body, "GET %{url}")
allow-real-http()
assert-eq(http::get(url).body, "served")
assert-eq([first.size(), second.size()], [0, 1])
"""

    _passes(tmp_path, body, header=_ECHO)

    transport.assert_complete()


def test_allow_real_http_in_a_handler_applies_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = install_http(monkeypatch, [_SERVED])
    header = """
def answer(call: HttpCall) -> http::Response =
  allow-real-http()
  assert(raised(fn() => http::get(call.url)) is BlockedEffectError)
  http::Response(200, http::headers({}), "faked", call.url, call.method, {}, 0)
"""
    body = """let calls = fake-http(answer)
let url = "https://example.invalid/"
assert-eq(http::get(url).body, "faked")
assert-eq(http::get(url).body, "served")
assert-eq(calls.size(), 1)
"""

    error, refused = run_the_test(tmp_path, _source(body, header=header))

    assert error is None
    assert refused == ["http"]
    transport.assert_complete()


class _EchoHandler(http.server.BaseHTTPRequestHandler):
    """Answer a GET with its path, ``X-Trace`` header and ``Cookie`` header."""

    def do_GET(self) -> None:
        body = f"{self.path} {self.headers['X-Trace']} {self.headers['Cookie']}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def test_allowed_requests_reach_a_real_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core_http, "open_session", _OPEN_SESSION)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with loopback_server(_EchoHandler) as server:
        body = f"""allow-real-http()
let response = http::get("{server}/page", query = {{"q": "1"}},
  headers = http::headers({{"X-Trace": "t"}}), cookies = {{"c": "2"}})
assert-eq(response.body, "/page?q=1 t c=2")
"""

        _passes(tmp_path, body)


def _requests_from_forks(workdir: Path) -> None:
    header = f"""import std/ps
{_ECHO}
def fetch(name: text) -> text = http::get("https://example.invalid/%{{name}}").body
"""
    body = """let calls = fake-http(echo)
let bodies = ps::wait-all(["a", "b", "c"].map(fn(name) => ps::fork(fn() => fetch(name))))
assert(bodies.contains("GET https://example.invalid/b"))
let _ = fetch("d")
assert-eq(calls.size(), 4)
assert-eq(calls.all()[3].url, "https://example.invalid/d")
"""
    _passes(workdir, body, header=header)


def test_forked_processes_reach_the_fake(tmp_path: Path) -> None:
    run_callable(_requests_from_forks, tmp_path)


@pytest.mark.parametrize(
    "call",
    [
        'fake-http(fn(call) => raise Abort(message = "unused"))',
        "allow-real-http()",
    ],
)
def test_outside_a_test_the_fakes_raise(call: str, tmp_path: Path) -> None:
    assert_outside_test_error(tmp_path, f"{_HEADER}import std/errors::Abort\n", call)
