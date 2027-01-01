"""Behavior of the ``std/url`` standard-library module, through AgL programs.

Each test batches its inputs into one run: inputs arrive as an
``array[text]`` program argument, so no input needs AgL string escaping.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code

_IMPORTS = "import std/url\nimport std/url::Url\nimport std/url::UrlParseError\n"


def _run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    values: list[str] | None = None,
) -> str:
    """Run *body* as ``main``'s body, with *values* bound to ``values``; return stdout."""
    parameters = "values: array[text]" if values is not None else ""
    source = f"{_IMPORTS}program def main({parameters}) -> unit =\n{body}"
    result = run_inline_code(
        PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None),
        source,
        entry_path=tmp_path / "entry.agl",
        param_values={} if values is None else {"values": json.dumps(values)},
    )
    assert result.ok, (result.diagnostics, result.error)
    return capsys.readouterr().out


_REJECTED_URLS = [
    # No scheme.
    "relative/path",
    "//example.org/path",
    # No authority marker.
    "mailto:foo@bar.com",
    "urn:example",
    # Empty host outside the file scheme.
    "https:///path",
    "https:///",
    # Userinfo.
    "https://user@example.org/",
    "https://:pass@example.org/",
    "https://user:pass@example.org/",
    # Invalid port.
    "https://example.org:notaport/",
    "https://example.org:99999/",
    # Control characters and spaces.
    "https://exa\tmple.org/a",
    "https://exa mple.org/a",
    "https://example.org/a\nb",
    # A scheme without `://`, also where the host may be empty.
    "file:/tmp/x",
    "https:example.org",
    # Malformed bracketed host.
    "https://[::1/a",
    "https://[zz]/",
    "https://[127.0.0.1]/",
    "http://[v1.foo]/",
    # Host outside the reg-name character class.
    "https://exa<mple.org/",
    "https://exa{mple.org/",
    "https://exa|mple.org/",
    # Malformed percent-encoding or invalid UTF-8, in each component.
    "https://example.org/%zz",
    "https://example.org/%",
    "https://example.org/a%F",
    "https://example.org/?a=%zz",
    "https://example.org/a#%zz",
    "https://example.org/%c3%28",
    "https://example.org/?a=%c3%28",
    "https://example.org/a#%c3%28",
    "http://x%FF.org/",
    # An IPv6 zone id whose `%` delimiter is not itself encoded (RFC 6874).
    "http://[fe80::1%eth0]/",
    # An IPv6 zone id that is empty or holds an unencoded reserved character.
    "http://[fe80::1%25]/",
    "http://[fe80::1%25a!b]/",
]


def test_parse_rejects_invalid_urls_with_the_input_as_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  for value in values do
    case url::try-parse(value) of
      | Ok(_) => print "accepted"
      | Err(error) => print(error.raw == value)
"""
    out = _run(tmp_path, capsys, body, _REJECTED_URLS)

    assert out == "true\n" * len(_REJECTED_URLS)


def test_parse_accepts_file_ipv6_and_zone_id_hosts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  for value in values do
    let u = url::parse(value)
    print "%{u.host}|%{u.port}|%{u.path}|%{u.render()}"
"""
    values = ["file:///tmp/x", "https://[::1]:8080/a", "https://[::1]/a", "http://[::1%25lo]/"]

    out = _run(tmp_path, capsys, body, values)

    assert out == (
        "|Option::None|/tmp/x|file:///tmp/x\n"
        "::1|Option::Some(value = 8080)|/a|https://[::1]:8080/a\n"
        "::1|Option::None|/a|https://[::1]/a\n"
        "::1%25lo|Option::None|/|http://[::1%25lo]/\n"
    )


def test_parse_keeps_repeated_query_keys_in_order_with_blank_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  let u = url::parse("https://example.org/a?x=1&x=2&y=")
  print u.query
  print u.render()
"""
    out = _run(tmp_path, capsys, body)

    assert out == (
        '[Pair(first = "x", second = "1"), Pair(first = "x", second = "2"), '
        'Pair(first = "y", second = "")]\n'
        "https://example.org/a?x=1&x=2&y=\n"
    )


def test_parse_and_render_round_trip_at_the_record_level_for_edge_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``parse(u.render()) == u`` for every ``Url`` ``parse`` returns; the text
    matches the input only when it was already canonical (e.g. a trailing
    ``?`` is dropped, not reproduced)."""
    body = """\
  for value in values do
    let u = url::parse(value)
    print(url::parse(u.render()) == u)
"""
    values = [
        "https://x/?",
        "https://x/?a=%20&b=+",
        "https://x/?flag",
        "https://x/?next=/a:b",
        "https://x/?a=1&&b=2",
        "https://x/%7e",
        "https://x:/a",
        "https://x:080/a",
        "HTTPS://EXAMPLE.ORG/A",
        "https://[::1]:8080/a",
        "https://[::1]/a",
        "http://x/é",
        'http://x/"',
        "http://x/<>",
        "http://x/a[b]",
        "http://x/a\\b",
        "http://x/p?q#f#g",
    ]

    out = _run(tmp_path, capsys, body, values)

    assert out == "true\n" * len(values)


def test_render_canonicalizes_a_hand_built_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  print Url("https", "x", None, "a", [], None).render()
  print Url("https", "::1", Some(65535), "/a", [], None).render()
  print Url("https", "x", Some(0), "/a", [], None).render()
  let quoted = Url("https", "x", None, "a?b#c d", [], Some("e/f?g h")).render()
  print quoted
  print url::parse(quoted).path
  print Url("https", "x", None, "/%7e", [], None).render()
  print Url("file", "", None, "/tmp/x", [], None).render()
  print Url("http", "fe80::1%25Eth0", None, "/", [], None).render()
  print Url("https", "x", None, "/é41", [], None).render()
"""
    out = _run(tmp_path, capsys, body)

    assert out == (
        "https://x/a\n"
        "https://[::1]:65535/a\n"
        "https://x:0/a\n"
        "https://x/a%3Fb%23c%20d#e/f?g%20h\n"
        "/a%3Fb%23c%20d\n"
        "https://x/%7e\n"
        "file:///tmp/x\n"
        "http://[fe80::1%25Eth0]/\n"
        "https://x/%C3%A941\n"
    )


def test_render_rejects_an_invalid_field_naming_it_as_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  let records = [
    Url("https", "", None, "/", [], None),
    Url("https", "x", Some(-1), "/", [], None),
    Url("https", "x", Some(65536), "/", [], None),
    Url("https", "a b", None, "/", [], None),
    Url("https", "Example.COM", None, "/", [], None),
    Url("https", "a:b", None, "/", [], None),
    Url("https", "FE80::1", None, "/", [], None),
    Url("HTTPS", "x", None, "/", [], None),
    Url("1https", "x", None, "/", [], None),
    Url("ht tps", "x", None, "/", [], None)
  ]
  for built in records do
    try
      print "accepted %{built.render()}"
    catch UrlParseError as e => print "raw <%{e.raw}>"
"""
    out = _run(tmp_path, capsys, body)

    assert out == (
        "raw <>\n"
        "raw <-1>\n"
        "raw <65536>\n"
        "raw <a b>\n"
        "raw <Example.COM>\n"
        "raw <a:b>\n"
        "raw <FE80::1>\n"
        "raw <HTTPS>\n"
        "raw <1https>\n"
        "raw <ht tps>\n"
    )


# RFC 3986 section 5.4 reference resolution examples against `http://a/b/c/d;p?q`.
_JOIN_CASES = [
    # 5.4.1, normal examples.
    ("g:h", "g:h"),
    ("g", "http://a/b/c/g"),
    ("./g", "http://a/b/c/g"),
    ("g/", "http://a/b/c/g/"),
    ("/g", "http://a/g"),
    ("//g", "http://g"),
    ("?y", "http://a/b/c/d;p?y"),
    ("g?y", "http://a/b/c/g?y"),
    ("#s", "http://a/b/c/d;p?q#s"),
    ("g#s", "http://a/b/c/g#s"),
    ("g?y#s", "http://a/b/c/g?y#s"),
    (";x", "http://a/b/c/;x"),
    ("g;x", "http://a/b/c/g;x"),
    ("g;x?y#s", "http://a/b/c/g;x?y#s"),
    ("", "http://a/b/c/d;p?q"),
    (".", "http://a/b/c/"),
    ("./", "http://a/b/c/"),
    ("..", "http://a/b/"),
    ("../", "http://a/b/"),
    ("../g", "http://a/b/g"),
    ("../..", "http://a/"),
    ("../../", "http://a/"),
    ("../../g", "http://a/g"),
    # 5.4.2, abnormal examples.
    ("../../../g", "http://a/g"),
    ("../../../../g", "http://a/g"),
    ("/./g", "http://a/g"),
    ("/../g", "http://a/g"),
    ("g.", "http://a/b/c/g."),
    (".g", "http://a/b/c/.g"),
    ("g..", "http://a/b/c/g.."),
    ("..g", "http://a/b/c/..g"),
    ("./../g", "http://a/b/g"),
    ("./g/.", "http://a/b/c/g/"),
    ("g/./h", "http://a/b/c/g/h"),
    ("g/../h", "http://a/b/c/h"),
    ("g;x=1/./y", "http://a/b/c/g;x=1/y"),
    ("g;x=1/../y", "http://a/b/c/y"),
    ("g?y/./x", "http://a/b/c/g?y/./x"),
    ("g?y/../x", "http://a/b/c/g?y/../x"),
    ("g#s/./x", "http://a/b/c/g#s/./x"),
    ("g#s/../x", "http://a/b/c/g#s/../x"),
    # A scheme-relative reference resolves its own opaque path.
    ("g:./p", "g:p"),
    ("g:../p", "g:p"),
    ("g:.", "g:"),
    ("g:..", "g:"),
    # The strict-parser vector: a reference whose scheme matches the base's
    # own is still scheme-relative, never folded onto the base's authority.
    ("http:g", "http:g"),
]


def test_join_follows_rfc_3986_reference_resolution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  for reference in values do
    print url::join("http://a/b/c/d;p?q", reference)
"""
    out = _run(tmp_path, capsys, body, [reference for reference, _ in _JOIN_CASES])

    assert out.splitlines() == [expected for _, expected in _JOIN_CASES]


def test_join_merges_onto_other_schemes_and_an_empty_base_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  print url::join("foo://a/b", "c")
  print url::join("https://x", "y")
"""
    assert _run(tmp_path, capsys, body) == "foo://a/c\nhttps://x/y\n"


def test_join_rejects_a_bad_base_or_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A base that does not parse names the base; a reference with a textual
    defect names the reference; a resolved authority that does not parse
    names the resolved URL."""
    body = """\
  for reference in values do
    try
      print "accepted %{url::join("http://a/b/c/d;p?q", reference)}"
    catch UrlParseError as e => print(e.raw == reference)
  try
    print "accepted %{url::join("relative/path", "g")}"
  catch UrlParseError as e => print e.raw
  for reference in ["//u@h/x", "//[zz]/", "//h:99999/", "//"] do
    try
      print "accepted %{url::join("http://a/b/c/d;p?q", reference)}"
    catch UrlParseError as e => print e.raw
"""
    defective = ["g h", "%zz", "g\x00"]

    out = _run(tmp_path, capsys, body, defective)

    assert out == (
        "true\ntrue\ntrue\nrelative/path\nhttp://u@h/x\nhttp://[zz]/\nhttp://h:99999/\nhttp://\n"
    )


def test_encode_and_decode_percent_escape_as_utf8(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  print url::encode("a b/c?d#e")
  print url::encode("-._~")
  print url::encode("é")
  print url::decode("%C3%A9")
  print url::decode("a%20b%2Fc%3Fd%23e")
  print url::decode("a+b")
"""
    out = _run(tmp_path, capsys, body)

    assert out == "a%20b%2Fc%3Fd%23e\n-._~\n%C3%A9\né\na b/c?d#e\na+b\n"


def test_decode_and_parse_query_reject_a_malformed_escape_or_invalid_utf8(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = """\
  for value in values do
    try
      print "accepted %{url::decode(value)}"
    catch UrlParseError as e => print e.raw
  for value in ["%zz", "a=%c3%28"] do
    try
      print "accepted %{url::parse-query(value)}"
    catch UrlParseError as e => print e.raw
"""
    out = _run(tmp_path, capsys, body, ["%zz", "%", "a%F", "%c3%28"])

    assert out == "%zz\n%\na%F\n%c3%28\n%zz\na=%c3%28\n"


def test_query_encoding_is_form_encoding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``parse-query`` decodes both ``+`` and ``%20`` to a space, keeps a blank
    value and a bare key, skips an empty segment; ``encode-query`` writes a
    space as ``+``."""
    body = """\
  print url::parse-query("a+b=%20c&d=%26")
  print url::parse-query("x=1&x=2&y=&flag")
  print url::parse-query("a=1&&b=2")
  print url::parse-query("")
  print url::encode-query([Pair("a b", "c&d")])
  print url::encode-query(url::parse-query("x=1&x=2&y="))
  print url::encode-query([])
"""
    out = _run(tmp_path, capsys, body)

    assert out == (
        '[Pair(first = "a b", second = " c"), Pair(first = "d", second = "&")]\n'
        '[Pair(first = "x", second = "1"), Pair(first = "x", second = "2"), '
        'Pair(first = "y", second = ""), Pair(first = "flag", second = "")]\n'
        '[Pair(first = "a", second = "1"), Pair(first = "b", second = "2")]\n'
        "[]\n"
        "a+b=c%26d\n"
        "x=1&x=2&y=\n"
        "\n"
    )
