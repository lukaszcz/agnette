"""Behavior of the ``std/http`` standard-library module.

Tests run real programs through the pipeline against ``FakeHttp`` (never a
real network) to cover ``request``'s companion: value mapping, error
classification, the pooled session, and trace records. The program corpus
under ``tests/agl/programs/stdlib/http*.agl`` covers the request surface.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.program_host import RunResult
from tests._agl_helpers import run_inline_code
from tests._fs_helpers import read_jsonl
from tests._http_helpers import FakeHttp, fake_session, install


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcomes: list[dict[str, object]],
    source: str,
    **kwargs: object,
) -> tuple[RunResult, FakeHttp]:
    adapter = install(monkeypatch, outcomes)
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        source,
        entry_path=tmp_path / "entry.agl",
        **kwargs,
    )
    return result, adapter


def test_auth_override_wins_over_a_raw_non_lowercased_authorization_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A raw ``Headers({...})`` record keeps names verbatim; the override must still win."""
    outcomes = [
        {"status": 200, "body": "", "expect": {"headers": {"authorization": "Bearer tok3"}}}
    ]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y",
    headers = http::Headers({"AUTHORIZATION": "stale"}), auth = http::Auth::Bearer("tok3"))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_raw_headers_lowercase_and_collapse_names_on_unwrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two raw entries differing only by case fold to one on unwrap; the later entry wins."""
    outcomes = [{"status": 200, "body": "", "expect": {"headers": {"x-custom": "second"}}}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y",
    headers = http::Headers({"X-Custom": "first", "x-custom": "second"}))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_plain_headers_are_sent_verbatim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"headers": {"x-trace": "abc"}}}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", headers = http::headers({"X-Trace": "abc"}))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_response_fields_reflect_the_final_exchange(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outcomes = [
        {
            "status": 201,
            "body": "hi",
            "headers": {"X-Custom": "yes", "Set-Cookie": "session=abc"},
        }
    ]
    source = """import std/http
program def main() -> unit =
  let r = http::get("https://x/y")
  print(r.status)
  print(r.url)
  print(r.method.render())
  print(r.headers.get("x-custom"))
  print(r.cookies)
  print(r.elapsed >= 0.0)
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == '201\nhttps://x/y\nGET\nyes\n{"session": "abc"}\ntrue\n'


def test_response_method_reflects_a_redirect_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outcomes = [
        {"status": 303, "headers": {"Location": "https://x/final"}},
        {"status": 200, "body": "", "expect": {"method": "GET"}},
    ]
    source = """import std/http
program def main() -> unit =
  let r = http::post("https://x/start")
  print(r.method.render())
"""

    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)

    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == "GET\n"


def test_module_default_timeout_is_forwarded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"timeout": (30.0, 30.0)}}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_timeout_override_via_the_module_var_reaches_the_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"timeout": (2.0, 2.0)}}]
    source = """import std/http
program def main() -> unit =
  http::timeout := Some(2)
  let _ = http::get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


@pytest.mark.parametrize(
    ("timeout", "seconds"),
    [("Some(5)", 5.0), ("Some(30 * second)", 30.0), ("Some(1.5 * minute)", 90.0)],
)
def test_a_call_timeout_is_forwarded_in_seconds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: str, seconds: float
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"timeout": (seconds, seconds)}}]
    source = f"""import std/http
import std/time::{{second, minute}}
program def main() -> unit =
  let _ = http::get("https://x/y", timeout = {timeout})
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


@pytest.mark.parametrize("timeout", ["0", "0.0", "-1", "9" * 11, "9" * 400])
def test_unusable_timeout_raises_type_error_before_any_transport_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: str
) -> None:
    source = f"""import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", timeout = Some({timeout}))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, [], source)
    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == "TypeError"
    assert len(adapter.sent) == 0


def test_timeout_none_disables_the_inactivity_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"timeout": None}}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", timeout = None)
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


@pytest.mark.parametrize(
    ("fail_kind", "type_name", "field_name"),
    [
        ("url", "HttpUrlError", None),
        ("connection", "HttpConnectionError", "cause"),
        ("timeout", "HttpTimeoutError", "timeout"),
        ("tls", "HttpTlsError", "cause"),
        ("redirect", "HttpRedirectError", "redirects"),
    ],
)
def test_every_transport_error_kind_maps_to_its_http_error_subtype(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail_kind: str,
    type_name: str,
    field_name: str | None,
) -> None:
    outcome: dict[str, object] = {"fail": fail_kind}
    if fail_kind == "redirect":
        outcome["redirects"] = 3
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", timeout = Some(5.12345678901234567890123))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, [outcome], source)
    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == type_name
    assert result.error.fields["url"] == "https://x/y"
    assert result.error.fields["method"] == {"$case": "Get"}
    if field_name == "cause":
        cause = result.error.fields["cause"]
        assert isinstance(cause, str) and cause
    elif field_name == "timeout":
        assert result.error.fields["timeout"] == {
            "$case": "Some",
            "value": Decimal("5.12345678901234567890123"),
        }
    elif field_name == "redirects":
        assert result.error.fields["redirects"] == 3
    adapter.assert_complete()


def test_a_credential_with_a_control_character_never_leaks_into_the_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bearer token with a trailing newline is an invalid header value; the failure
    must name only the header, never echo the credential, in either the exception or
    the trace."""
    trace_path = tmp_path / "trace.jsonl"
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", auth = http::Auth::Bearer("SECRET\\n"))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, [], source, trace_file=trace_path)
    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == "HttpRequestError"
    assert "SECRET" not in str(result.error.fields)
    assert len(adapter.sent) == 0

    records = read_jsonl(trace_path)
    failure_recs = [r for r in records if r.get("kind") == "http_failure"]
    assert failure_recs
    assert "SECRET" not in str(failure_recs[0]["message"])


def test_try_request_returns_http_request_error_for_an_unencodable_header(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = """import std/http
program def main() -> unit =
  let result = http::try-get("https://x/y", headers = http::headers({"X-Test": "☃"}))
  print(result)
"""

    result, adapter = _run(monkeypatch, tmp_path, [], source)

    assert result.ok, result.error
    adapter.assert_complete()
    output = capsys.readouterr().out
    assert output.startswith("Result::Err(")
    assert "HttpRequestError(" in output


def test_decode_failure_raises_http_decode_error_with_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [
        {"status": 200, "headers": {"Content-Type": "text/plain; charset=ascii"}, "body_hex": "ff"}
    ]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == "HttpDecodeError"
    assert result.error.fields["status"] == 200
    assert result.error.fields["encoding"] == "ascii"
    headers = result.error.fields["headers"]
    assert isinstance(headers, dict)
    entries = headers["entries"]
    assert isinstance(entries, dict)
    assert entries["content-type"] == "text/plain; charset=ascii"
    adapter.assert_complete()


def test_malformed_charset_label_raises_http_decode_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [
        {
            "status": 200,
            "headers": {"Content-Type": "text/plain; charset=bad\0codec"},
            "body": "x",
        }
    ]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y")
  ()
"""

    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)

    assert not result.ok
    assert result.error is not None
    assert result.error.type_name == "HttpDecodeError"
    assert result.error.fields["encoding"] == "bad\0codec"
    adapter.assert_complete()


def test_the_run_closes_its_pooled_session_at_the_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "a"}, {"status": 200, "body": "b"}]
    session, adapter = fake_session(outcomes)
    monkeypatch.setattr("agnette.core.http.open_session", lambda: session)
    closed: list[None] = []
    original_close = session.close

    def spy_close() -> None:
        closed.append(None)
        original_close()

    monkeypatch.setattr(session, "close", spy_close)

    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/a")
  let _ = http::get("https://x/b")
  ()
"""
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        source,
        entry_path=tmp_path / "entry.agl",
    )
    assert result.ok, result.error
    adapter.assert_complete()
    assert len(closed) == 1


def test_trace_records_are_shaped_with_credential_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trace_path = tmp_path / "trace.jsonl"
    outcomes = [
        {
            "status": 200,
            "headers": {"set-cookie": "session=topsecret"},
            "body": "ok",
        }
    ]
    source = """import std/http
program def main() -> unit =
  let _ = http::post("https://x/y", query = {"q": "1"},
    headers = http::headers({"Proxy-Authorization": "Basic zzz", "Cookie": "a=b"}),
    auth = http::Auth::Bearer("tok"), cookies = {"session": "req-secret"},
    body = http::Body::Text("hi", "text/plain"), timeout = Some(30.12345678901234567890123))
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source, trace_file=trace_path)
    assert result.ok, result.error
    adapter.assert_complete()

    records = read_jsonl(trace_path)
    request_recs = [r for r in records if r.get("kind") == "http_request"]
    response_recs = [r for r in records if r.get("kind") == "http_response"]
    assert request_recs and response_recs

    request_rec = request_recs[0]
    assert request_rec["headers"]["proxy-authorization"] == "<redacted>"
    assert request_rec["headers"]["cookie"] == "<redacted>"
    assert request_rec["headers"]["authorization"] == "<redacted>"
    assert request_rec["headers"]["content-type"] == "text/plain"
    assert request_rec["cookies"]["session"] == "<redacted>"
    assert request_rec["method"] == "POST"
    assert request_rec["url"] == "https://x/y"
    assert request_rec["query"] == {"q": "1"}
    assert request_rec["body"] == "hi"
    assert request_rec["timeout"] == "30.12345678901234567890123"
    assert request_rec["follow_redirects"] is True
    assert request_rec["verify_tls"] is True

    response_rec = response_recs[0]
    assert response_rec["headers"]["set-cookie"] == "<redacted>"
    assert response_rec["cookies"]["session"] == "<redacted>"
    assert response_rec["body"] == "ok"
    assert response_rec["status"] == 200
    assert response_rec["url"] == "https://x/y?q=1"


def test_trace_records_receive_kind_and_save_path_for_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trace_path = tmp_path / "trace.jsonl"
    destination = tmp_path / "out.bin"
    outcomes = [{"status": 200, "body": "payload"}]
    source = f"""import std/http
program def main() -> unit =
  let _ = http::download("https://x/y", "{destination}")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source, trace_file=trace_path)
    assert result.ok, result.error
    adapter.assert_complete()

    records = read_jsonl(trace_path)
    [request_rec] = [r for r in records if r.get("kind") == "http_request"]
    assert request_rec["headers"] == {}
    response_recs = [r for r in records if r.get("kind") == "http_response"]
    assert response_recs
    assert response_recs[0]["receive"] == "save"
    assert response_recs[0]["save_path"] == str(destination)
    assert response_recs[0]["body"] is None
    assert response_recs[0]["body_bytes"] == len("payload")


def test_trace_records_receive_kind_for_ignore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trace_path = tmp_path / "trace.jsonl"
    outcomes = [{"status": 200, "body": "dropped"}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y", receive = http::Receive::Ignore)
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source, trace_file=trace_path)
    assert result.ok, result.error
    adapter.assert_complete()

    records = read_jsonl(trace_path)
    response_recs = [r for r in records if r.get("kind") == "http_response"]
    assert response_recs
    assert response_recs[0]["receive"] == "ignore"
    assert response_recs[0]["save_path"] is None
    assert response_recs[0]["body"] is None
    assert response_recs[0]["body_bytes"] == len("dropped")


def test_trace_records_a_failure_verbatim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.jsonl"
    outcomes = [{"fail": "connection"}]
    source = """import std/http
program def main() -> unit =
  let _ = http::get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source, trace_file=trace_path)
    assert not result.ok
    adapter.assert_complete()

    records = read_jsonl(trace_path)
    failure_recs = [r for r in records if r.get("kind") == "http_failure"]
    assert failure_recs
    assert failure_recs[0]["error_type"] == "HttpConnectionError"
    message = failure_recs[0]["message"]
    assert isinstance(message, str) and message
    elapsed = failure_recs[0]["elapsed"]
    assert isinstance(elapsed, int | float) and elapsed >= 0


@pytest.mark.parametrize(
    ("call_expr", "wire_method"),
    [
        ('http::try-request(http::Method::Get, "https://x/y")', "GET"),
        ('http::try-get("https://x/y")', "GET"),
        ('http::try-post("https://x/y")', "POST"),
        ('http::try-put("https://x/y")', "PUT"),
        ('http::try-patch("https://x/y")', "PATCH"),
        ('http::try-delete("https://x/y")', "DELETE"),
        ('http::try-head("https://x/y")', "HEAD"),
    ],
)
def test_try_twins_return_ok_on_success_and_err_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    call_expr: str,
    wire_method: str,
) -> None:
    outcomes = [
        {"fail": "connection", "expect": {"method": wire_method}},
        {"status": 200, "body": "hi", "expect": {"method": wire_method}},
    ]
    source = f"""import std/http
program def main() -> unit =
  let failure = {call_expr}
  print(failure.is-err())
  let success = {call_expr}
  print(success.is-ok())
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == "true\ntrue\n"


@pytest.mark.parametrize(
    "call",
    [
        'http::request(http::Method::Get, "https://x/a"{policy})',
        'http::get("https://x/a"{policy})',
        'http::post("https://x/a"{policy})',
        'http::put("https://x/a"{policy})',
        'http::patch("https://x/a"{policy})',
        'http::delete("https://x/a"{policy})',
        'http::head("https://x/a"{policy})',
        'http::download("https://x/a", target{policy})',
        'http::try-request(http::Method::Get, "https://x/a"{policy}).unwrap()',
        'http::try-get("https://x/a"{policy}).unwrap()',
        'http::try-post("https://x/a"{policy}).unwrap()',
        'http::try-put("https://x/a"{policy}).unwrap()',
        'http::try-patch("https://x/a"{policy}).unwrap()',
        'http::try-delete("https://x/a"{policy}).unwrap()',
        'http::try-head("https://x/a"{policy}).unwrap()',
        'http::client({client}).get("https://x/a")',
    ],
)
def test_calls_verify_tls_and_follow_redirects_unless_told_otherwise(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    call: str,
) -> None:
    moved = {"status": 302, "headers": {"location": "https://x/b"}, "body": ""}
    outcomes = [
        {**moved, "expect": {"url": "https://x/a", "verify": True}},
        {"status": 200, "body": "", "expect": {"url": "https://x/b", "verify": True}},
        {**moved, "expect": {"url": "https://x/a", "verify": False}},
    ]
    policy = "follow-redirects = false, verify-tls = false"
    source = f"""import std/http
program def main() -> unit =
  let target: path = "{tmp_path / "saved"}"
  print({call.format(policy="", client="")}.status)
  print({call.format(policy=f", {policy}", client=policy)}.status)
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)

    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == "200\n302\n"


@pytest.mark.parametrize(
    ("status", "ok"), [(199, False), (200, True), (299, True), (300, False), (500, False)]
)
def test_only_a_2xx_status_is_ok(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
    ok: bool,
) -> None:
    source = """import std/http
import std/http::HttpStatusError
program def main() -> unit =
  let response = http::get("https://x/y")
  print response.ok()
  try
    print "returned %{response.raise-for-status() == response}"
  catch HttpStatusError as error => print "raised %{error.response == response}"
"""
    result, _ = _run(monkeypatch, tmp_path, [{"status": status, "body": ""}], source)

    assert result.ok, result.error
    assert capsys.readouterr().out == ("true\nreturned true\n" if ok else "false\nraised true\n")


# ---------------------------------------------------------------------------
# Behavior: the data-only ``Client``
# ---------------------------------------------------------------------------


def test_client_normalises_headers_at_construction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A raw ``Headers({...})`` keeps names verbatim; the client normalises on construction."""
    source = """import std/http
program def main() -> unit =
  let api = http::client(headers = http::Headers({"X-A": "1"}))
  print(api.headers.contains("x-a"))
"""
    result, adapter = _run(monkeypatch, tmp_path, [], source)
    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == "true\n"


def test_client_joins_a_relative_target_onto_its_base_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"url": "https://api.example.org/repos/x"}}]
    source = """import std/http
program def main() -> unit =
  let api = http::client(base-url = Some("https://api.example.org"))
  let _ = api.get("/repos/x")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_client_resolves_a_query_only_reference_against_the_base_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reference that is only a query keeps the base's path, per RFC 3986 merge rules."""
    outcomes = [
        {"status": 200, "body": "", "expect": {"url": "https://api.example.org/v1/?page=2"}}
    ]
    source = """import std/http
program def main() -> unit =
  let api = http::client(base-url = Some("https://api.example.org/v1/"))
  let _ = api.get("?page=2")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_client_without_a_base_url_uses_the_target_as_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [{"status": 200, "body": "", "expect": {"url": "https://x/y"}}]
    source = """import std/http
program def main() -> unit =
  let api = http::client()
  let _ = api.get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_client_policy_fields_apply_to_every_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """auth, cookies, timeout, follow-redirects, and verify-tls all come from the client.

    The target host is a real multi-label domain: a single-label host such as
    ``x`` defeats ``http.cookiejar``'s domain matching, so no ``cookie`` header
    would be sent regardless of policy.
    """
    outcomes = [
        {
            "status": 302,
            "headers": {"location": "https://example.org/other"},
            "body": "",
            "expect": {
                "headers": {"authorization": "Bearer tok", "cookie": "a=1"},
                "timeout": (9.0, 9.0),
                "verify": False,
            },
        }
    ]
    source = """import std/http
program def main() -> unit =
  let api = http::client(auth = http::Auth::Bearer("tok"), cookies = {"a": "1"},
    timeout = Some(9), follow-redirects = false, verify-tls = false)
  let r = api.get("https://example.org/y")
  print(r.status)
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()
    # follow-redirects = false means the 302 itself comes back, unfollowed.
    assert capsys.readouterr().out == "302\n"


def test_client_timeout_none_at_construction_means_no_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``client(timeout = None)`` disables the inactivity bound regardless of the
    module setting in effect at construction."""
    outcomes = [{"status": 200, "body": "", "expect": {"timeout": None}}]
    source = """import std/http
program def main() -> unit =
  http::timeout := Some(5)
  let api = http::client(timeout = None)
  let _ = api.get("https://x/y")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()


def test_client_every_verb_and_download_send_their_method(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcomes = [
        {"status": 200, "body": "", "expect": {"method": "GET"}},
        {"status": 200, "body": "", "expect": {"method": "POST"}},
        {"status": 200, "body": "", "expect": {"method": "PUT"}},
        {"status": 200, "body": "", "expect": {"method": "PATCH"}},
        {"status": 200, "body": "", "expect": {"method": "DELETE"}},
        {"status": 200, "body": "", "expect": {"method": "HEAD"}},
        {"status": 200, "body": "", "expect": {"method": "OPTIONS"}},
        {"status": 200, "body": "", "expect": {"method": "PROPFIND"}},
        {"status": 200, "body": "payload", "expect": {"method": "GET"}},
    ]
    destination = tmp_path / "downloaded.bin"
    source = f"""import std/http
program def main() -> unit =
  let api = http::client()
  let _ = api.get("https://x/y")
  let _ = api.post("https://x/y")
  let _ = api.put("https://x/y")
  let _ = api.patch("https://x/y")
  let _ = api.delete("https://x/y")
  let _ = api.head("https://x/y")
  let _ = api.request(http::Method::Options, "https://x/y")
  let _ = api.request(http::Method::Other("PROPFIND"), "https://x/y")
  let _ = api.download("https://x/y", "{destination}")
  ()
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()
    assert destination.read_text() == "payload"


def test_client_try_twins_delegate_to_the_free_try_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outcomes = [
        {"fail": "connection", "expect": {"method": "GET"}},
        {"status": 200, "body": "", "expect": {"method": "GET"}},
        {"status": 200, "body": "", "expect": {"method": "POST"}},
        {"status": 200, "body": "", "expect": {"method": "PUT"}},
        {"status": 200, "body": "", "expect": {"method": "PATCH"}},
        {"status": 200, "body": "", "expect": {"method": "DELETE"}},
        {"status": 200, "body": "", "expect": {"method": "HEAD"}},
        {
            "status": 200,
            "body": "",
            "expect": {
                "url": "https://api.example.org/v1/widgets",
                "headers": {
                    "x-common": "call",
                    "x-client-only": "yes",
                    "authorization": "Bearer tok",
                    "cookie": "a=1",
                },
                "timeout": (9.0, 9.0),
                "verify": False,
            },
        },
    ]
    source = """import std/http
program def main() -> unit =
  let api = http::client()
  let failure = api.try-request(http::Method::Get, "https://x/y")
  print(failure.is-err())
  print(api.try-get("https://x/y").is-ok())
  print(api.try-post("https://x/y").is-ok())
  print(api.try-put("https://x/y").is-ok())
  print(api.try-patch("https://x/y").is-ok())
  print(api.try-delete("https://x/y").is-ok())
  print(api.try-head("https://x/y").is-ok())
  let full = http::client(base-url = Some("https://api.example.org/v1/"),
    headers = http::headers({"X-Common": "client", "X-Client-Only": "yes"}),
    auth = http::Auth::Bearer("tok"), cookies = {"a": "1"}, timeout = Some(9),
    follow-redirects = false, verify-tls = false)
  print(full.try-get("widgets", headers = http::headers({"X-Common": "call"})).is-ok())
"""
    result, adapter = _run(monkeypatch, tmp_path, outcomes, source)
    assert result.ok, result.error
    adapter.assert_complete()
    assert capsys.readouterr().out == "true\n" * 8
