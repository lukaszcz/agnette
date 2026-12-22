"""HTTP transport seam over ``requests``.

Builds and streams one request through a pooled session, classifies transport
failures into a small typed error, and applies the strict charset-decoding
rule the standard library's HTTP companion relies on. A saved body may also
be digested and size-capped as it streams, which is what the package fetcher
verifies an archive with.
"""

from __future__ import annotations

import codecs
import email.message
import email.utils
import hashlib
import http.cookiejar
import re
import time
import warnings
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, cast
from urllib.parse import parse_qsl, urlsplit

import requests
import requests.auth
import requests.cookies
import requests.exceptions
import requests.structures
import requests.utils
import urllib3.exceptions

from agnette.core import fs

TransportErrorKind = Literal["url", "connection", "timeout", "tls", "redirect", "request"]

_CHUNK_SIZE = 64 * 1024

# RFC 9110 tchar: the only characters a method token may contain.
_METHOD_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# Canonical Python codec names for every WHATWG Encoding Standard text encoding,
# excluding its ``replacement``/``x-user-defined`` pseudo-encodings. A label the
# standard lists gets Python's own same-named codec where it has one -- so
# ``iso-8859-1``, ``iso-8859-9`` and ``iso-8859-11`` decode as themselves rather
# than as the windows-125x the standard maps them to, and ``windows-31j`` and
# ``cp949`` name the codecs Python resolves those labels to. UTF-7 and UTF-32
# are excluded: the standard forbids both, and UTF-7 is stateful base64 that
# Python decodes into lone surrogates. No codec in this set can produce a
# surrogate, so a decoded body needs no scan for one.
_TEXT_CHARSETS: frozenset[str] = frozenset(
    {
        "utf-8",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "cp866",
        "iso8859-2",
        "iso8859-3",
        "iso8859-4",
        "iso8859-5",
        "iso8859-6",
        "iso8859-7",
        "iso8859-8",
        "iso8859-9",
        "iso8859-11",
        "iso8859-10",
        "iso8859-13",
        "iso8859-14",
        "iso8859-15",
        "iso8859-16",
        "koi8-r",
        "koi8-u",
        "mac-roman",
        "mac-cyrillic",
        "cp874",
        "tis-620",
        "cp1250",
        "cp1251",
        "cp1252",
        "cp1253",
        "cp1254",
        "cp1255",
        "cp1256",
        "cp1257",
        "cp1258",
        "gbk",
        "gb2312",
        "gb18030",
        "big5",
        "big5hkscs",
        "euc_jp",
        "iso2022_jp",
        "shift_jis",
        "cp932",
        "euc_kr",
        "cp949",
        "iso8859-1",
        "ascii",
    }
)


class _Received(Protocol):
    """What receiving a body reads of a ``requests.Response``."""

    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def url(self) -> str: ...
    @property
    def content(self) -> bytes: ...
    def iter_content(self, chunk_size: int) -> Iterator[bytes]: ...


@dataclass(frozen=True, slots=True)
class _Reply:
    """A response decided locally, its body at hand."""

    status_code: int
    headers: Mapping[str, str]
    url: str
    content: bytes

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]


class _NoNetrcAuth(requests.auth.AuthBase):
    """A present-but-inert session auth that blocks ``requests``' ``.netrc`` lookup.

    ``Session.prepare_request`` only consults ``~/.netrc`` when neither the
    request nor the session declares an auth; installing this as the
    session's auth defeats that check without adding anything to the
    request. An explicit request-level auth still overrides it.
    """

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        return r


class _Session(requests.Session):
    """A session that never re-derives credentials from ``~/.netrc`` on redirect."""

    def __init__(self) -> None:
        super().__init__()
        self._caller_cookies: weakref.WeakKeyDictionary[
            requests.PreparedRequest, tuple[str, str]
        ] = weakref.WeakKeyDictionary()

    def track_caller_cookies(self, request: requests.PreparedRequest, cookie_header: str) -> None:
        """Associate a prepared request with caller cookies limited to its hostname."""
        host = urlsplit(request.url).hostname
        if host is not None and cookie_header:
            self._caller_cookies[request] = (host, cookie_header)

    def rebuild_auth(
        self, prepared_request: requests.PreparedRequest, response: requests.Response
    ) -> None:
        """Strip caller credentials whenever a redirect changes hostname."""
        headers = prepared_request.headers
        previous_request = response.request
        # requests rebuilds auth only for a redirect response, which carries its request.
        assert previous_request is not None
        previous_url = previous_request.url
        caller_cookies = self._caller_cookies.get(previous_request)
        if caller_cookies is not None:
            host, cookie_header = caller_cookies
            if urlsplit(prepared_request.url).hostname == host:
                existing = headers.get("Cookie")
                headers["Cookie"] = (
                    f"{existing}; {cookie_header}" if existing is not None else cookie_header
                )
                self._caller_cookies[prepared_request] = caller_cookies
            else:
                # Redirect construction may rebuild the original header from
                # its cookie jar; drop caller cookies before this request sends.
                headers.pop("Cookie", None)
        elif urlsplit(previous_url).hostname != urlsplit(prepared_request.url).hostname:
            headers.pop("Cookie", None)
        if "Authorization" in headers and self.should_strip_auth(
            previous_url, prepared_request.url
        ):
            del headers["Authorization"]


def open_session() -> _Session:
    """Build a pooled session for one interpreter run.

    Honours environment proxy variables and the CA-bundle variables
    (``requests``' own environment defaults, which is what the SRT sandbox
    injects) but never consults ``~/.netrc`` for credentials (see
    ``_Session``/``_NoNetrcAuth``), and never persists a cookie across calls:
    its cookie jar rejects every domain, and each call sends exactly the
    cookies :func:`perform` is given.
    """
    session = _Session()
    session.auth = _NoNetrcAuth()
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    return session


@dataclass(frozen=True, slots=True)
class Decode:
    """Accumulate the response body and decode it once."""


@dataclass(frozen=True, slots=True)
class Ignore:
    """Stream the response body and drop it."""


@dataclass(frozen=True, slots=True)
class Save:
    """Stream the response body to ``path``, overwriting it atomically.

    ``max_bytes`` caps the transfer: :class:`SizeLimitExceeded` is raised
    before the first byte past the cap is written, so an oversized body is
    never completed nor left behind. ``sha256`` digests the body as it
    streams, into :attr:`StreamedResponse.body_sha256`.
    """

    path: Path
    max_bytes: int | None = None
    sha256: bool = False


ReceiveSpec = Decode | Ignore | Save


class SaveFailure(Exception):
    """A ``Save`` destination that could not be written; wraps the ``OSError`` cause."""

    def __init__(self, path: Path, error: OSError) -> None:
        super().__init__(str(error))
        self.path = path
        self.error = error


class SizeLimitExceeded(Exception):
    """A ``Save`` body that grew past its declared ``max_bytes``."""

    def __init__(self, path: Path, limit: int) -> None:
        super().__init__(f"response body exceeds {limit} bytes")
        self.path = path
        self.limit = limit


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestSpec:
    """One request to perform, already unwrapped from AgL values.

    ``auth`` is either an already-rendered ``Authorization`` header value or
    a ``(user, password)`` basic-auth pair, which ``requests`` renders
    itself. ``params`` is appended to any query the url already carries.
    ``method`` is sent verbatim (never case-normalised), so an ``Other``
    method travels exactly as given. ``timeout_seconds`` has no default: the
    standard library's HTTP module owns the default inactivity timeout. It is
    positive, or ``None`` to disable the inactivity bound; the caller rejects
    a non-positive value before building a spec.
    """

    method: str
    url: str
    params: Sequence[tuple[str, str]] | Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    content_type: str | None = None
    auth: str | tuple[str, str] | None = None
    cookies: Mapping[str, str] = field(default_factory=dict)
    follow_redirects: bool = True
    verify_tls: bool = True
    timeout_seconds: float | None
    receive: ReceiveSpec = field(default_factory=Decode)


@dataclass(frozen=True, slots=True)
class StreamedResponse:
    """The result of one exchange, before the companion builds an AgL response."""

    status: int
    headers: dict[str, str]
    text: str
    body_bytes: int
    url: str
    method: str
    cookies: dict[str, str]
    elapsed: float
    body_sha256: str


class TransportError(Exception):
    """A classified transport failure, raised by :func:`perform`."""

    def __init__(self, kind: TransportErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class RedirectError(TransportError):
    """A ``redirect``-kind :class:`TransportError`, with the redirects actually followed."""

    def __init__(self, message: str, *, redirects: int) -> None:
        super().__init__("redirect", message)
        self.redirects = redirects


class DecodeFailure(Exception):
    """A response body that could not be decoded under the strict charset rule."""

    def __init__(self, *, status: int, headers: Mapping[str, str], encoding: str, url: str) -> None:
        super().__init__(f"cannot decode response body as {encoding!r}")
        self.status = status
        self.headers = dict(headers)
        self.encoding = encoding
        self.url = url


def resolve_charset(content_type: str | None) -> str:
    """The charset declared in a ``Content-Type`` header, else UTF-8.

    Never guesses statistically: only a body with no ``charset`` parameter at
    all is read as UTF-8. A present but empty one is returned empty, and fails
    to decode rather than falling back. ``email.message`` parses the
    parameters, covering a quoted value, an escaped quote and an RFC 2231
    extended parameter; a single-quoted value, which that grammar has no
    place for, is unwrapped here. The label keeps its case: only
    ``codecs.lookup`` reads it.
    """
    if content_type is None:
        return "utf-8"
    message = email.message.Message()
    message["Content-Type"] = content_type
    charset = email.utils.collapse_rfc2231_value(message.get_param("charset", "utf-8"))
    return charset.strip("'")


def _response_headers(response: _Received) -> dict[str, str]:
    """Lowercase *response*'s header names; ``requests`` already joins repeats with ``", "``."""
    return {name.lower(): value for name, value in response.headers.items()}


def _validate_method(method: str) -> None:
    """Raise a ``request``-kind failure for a method that is not a single RFC 9110 token."""
    if not _METHOD_TOKEN.fullmatch(method):
        raise TransportError("request", f"invalid HTTP method token: {method!r}")


def _validate_headers(headers: Mapping[str, str]) -> None:
    """Raise a ``request``-kind failure naming only the header NAME for an invalid entry.

    Applies ``requests``' own header rules before any header reaches it, but
    reports only the name: ``requests``' exception quotes the value -- unsafe
    when that value is a credential such as a bearer token or session cookie.
    """
    for name, value in headers.items():
        try:
            name.encode("ascii")
            value.encode("latin-1")
            requests.utils.check_header_validity((name, value))
        except (UnicodeEncodeError, requests.exceptions.InvalidHeader):
            raise TransportError("request", f"invalid HTTP header: {name!r}") from None


def _cookie_header(cookies: Mapping[str, str]) -> str:
    """Render caller cookies exactly as the HTTP ``Cookie`` header sends them."""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def _validate_cookies(cookies: Mapping[str, str]) -> str:
    """Reject caller cookies that would make an invalid HTTP ``Cookie`` header."""
    cookie_header = _cookie_header(cookies)
    if cookie_header:
        _validate_headers({"Cookie": cookie_header})
    return cookie_header


def perform(
    session: _Session, spec: RequestSpec, *, on_headers: Callable[[], None] | None = None
) -> StreamedResponse:
    """Send *spec* through *session* and stream its body per ``spec.receive``.

    Uses ``timeout=(t, t)``: both the connect and every subsequent read are
    bounded by the same inactivity budget, so a stalled transfer of any size
    fails as a timeout while a healthy transfer of any size completes.
    Redirects (uniform for every method, ``HEAD`` included) and TLS
    verification are ``requests``' own. The request is built and sent
    manually (``prepare_request``/``send``, reproducing what
    ``Session.request`` does) rather than through ``Session.request``, whose
    ``Request`` construction upper-cases the method; this seam sends it
    verbatim instead.

    *on_headers* marks the boundary between the two phases of an exchange: it
    runs once the final response's headers are in -- after ``requests`` has
    resolved the whole redirect chain, so every connect and name resolution
    the exchange performs is behind it -- and before a single body byte is
    streamed. A caller bounding the connect phase by something other than the
    transport's own timeout releases that bound here.
    """
    started = time.monotonic()
    prepared, _ = _prepare(session, spec)
    timeout = None if spec.timeout_seconds is None else (spec.timeout_seconds, spec.timeout_seconds)
    try:
        settings = session.merge_environment_settings(prepared.url, {}, True, spec.verify_tls, None)
        with _insecure_warning_suppressed(spec.verify_tls):
            response = session.send(
                prepared,
                timeout=timeout,
                allow_redirects=spec.follow_redirects,
                **settings,
            )
            try:
                if on_headers is not None:
                    on_headers()
                final_request = cast(requests.PreparedRequest, response.request)
                final_method = final_request.method
                body = _consume(response, spec.receive, final_method)
            finally:
                response.close()
    except requests.exceptions.RequestException as exc:
        raise _classify(exc, session) from exc
    elapsed = time.monotonic() - started
    cookies = {
        name: value for name, value in response.cookies.get_dict().items() if value is not None
    }
    return StreamedResponse(
        status=response.status_code,
        headers=_response_headers(response),
        text=body.text,
        body_bytes=body.byte_count,
        url=response.url,
        method=final_method,
        cookies=cookies,
        elapsed=elapsed,
        body_sha256=body.sha256,
    )


def _prepare(
    session: _Session, spec: RequestSpec
) -> tuple[requests.PreparedRequest, dict[str, str]]:
    """Check *spec* and prepare it; return the request and the headers *spec* gives it."""
    _validate_method(spec.method)
    headers = _headers_for(spec)
    _validate_headers(headers)
    rendered_cookies = _validate_cookies(spec.cookies)
    existing_cookies = "; ".join(
        headers.pop(name) for name in tuple(headers) if name.lower() == "cookie"
    )
    if existing_cookies:
        headers["Cookie"] = existing_cookies
    if rendered_cookies:
        headers["Cookie"] = (
            f"{existing_cookies}; {rendered_cookies}" if existing_cookies else rendered_cookies
        )
    try:
        request = requests.Request(
            method=spec.method,
            url=spec.url,
            params=spec.params,
            headers=headers,
            data=spec.body,
            auth=spec.auth if isinstance(spec.auth, tuple) else None,
        )
        prepared = session.prepare_request(request)
        session.get_adapter(prepared.url)  # rejects a scheme nothing can send
    except requests.exceptions.RequestException as exc:
        raise _classify(exc, session) from exc
    prepared.method = spec.method
    session.track_caller_cookies(prepared, headers.get("Cookie", ""))
    return prepared, headers


@dataclass(frozen=True, slots=True)
class OutgoingRequest:
    """What :func:`perform` would send: the given headers and the whole query."""

    headers: dict[str, str]
    params: list[tuple[str, str]]


def outgoing(session: _Session, spec: RequestSpec) -> OutgoingRequest:
    """Describe *spec* without sending it, raising as :func:`perform` does for an invalid one.

    Header names are lowercased.
    """
    prepared, headers = _prepare(session, spec)
    query = urlsplit(prepared.url).query
    return OutgoingRequest(
        headers={name.lower(): value for name, value in headers.items()},
        params=parse_qsl(query, keep_blank_values=True),
    )


def receive_reply(
    spec: RequestSpec,
    *,
    status: int,
    headers: Mapping[str, str],
    text: str,
    url: str,
    method: str,
    cookies: dict[str, str],
    elapsed: float,
) -> StreamedResponse:
    """Receive a response decided locally as :func:`perform` receives one from a server.

    Header names are lowercase. *text* travels in the charset *headers* declare, or in UTF-8 when
    that cannot carry it.
    """
    response = _Reply(
        status, requests.structures.CaseInsensitiveDict(headers), url, _encode(text, headers)
    )
    body = _consume(response, spec.receive, method)
    return StreamedResponse(
        status=status,
        headers=_response_headers(response),
        text=body.text,
        body_bytes=body.byte_count,
        url=url,
        method=method,
        cookies=cookies,
        elapsed=elapsed,
        body_sha256=body.sha256,
    )


def _encode(text: str, headers: Mapping[str, str]) -> bytes:
    """Encode *text* in the charset lowercase *headers* declare, else in UTF-8."""
    try:
        return text.encode(resolve_charset(headers.get("content-type")))
    except (LookupError, ValueError):
        return text.encode("utf-8")


def _headers_for(spec: RequestSpec) -> dict[str, str]:
    """Merge the content type and a string-rendered auth into *spec*'s headers."""
    headers = dict(spec.headers)
    if spec.content_type is not None:
        headers["Content-Type"] = spec.content_type
    if isinstance(spec.auth, str):
        headers["Authorization"] = spec.auth
    return headers


@dataclass(frozen=True, slots=True, kw_only=True)
class _Body:
    """One consumed response body, before the response is assembled."""

    text: str = ""
    byte_count: int = 0
    sha256: str = ""


def _consume(response: _Received, receive: ReceiveSpec, method: str) -> _Body:
    """Stream *response*'s body per *receive*.

    A ``HEAD`` response body is never read, regardless of *receive*: a server
    may still send one, but ``HEAD`` has none by definition, so it is forced
    empty rather than decoded, dropped, or saved.
    """
    if method == "HEAD":
        return _Body()
    if isinstance(receive, Ignore):
        body_bytes = sum(len(chunk) for chunk in response.iter_content(chunk_size=_CHUNK_SIZE))
        return _Body(byte_count=body_bytes)
    if isinstance(receive, Save):
        return _save(response, receive)
    data = response.content
    encoding = resolve_charset(response.headers.get("Content-Type"))
    try:
        if codecs.lookup(encoding).name not in _TEXT_CHARSETS:
            raise LookupError(encoding)
        text = data.decode(encoding)
    except (LookupError, UnicodeDecodeError, ValueError) as exc:
        raise DecodeFailure(
            status=response.status_code,
            headers=_response_headers(response),
            encoding=encoding,
            url=response.url,
        ) from exc
    return _Body(text=text, byte_count=len(data))


def _save(response: _Received, receive: Save) -> _Body:
    """Stream *response*'s body to *receive*'s path, digesting and capping it as it goes.

    The cap is enforced on the way in, so the atomic write is abandoned --
    leaving the destination untouched -- before an oversized body is committed.
    """
    digest = hashlib.sha256() if receive.sha256 else None
    body_bytes = 0

    def chunks() -> Iterator[bytes]:
        nonlocal body_bytes
        for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
            body_bytes += len(chunk)
            if receive.max_bytes is not None and body_bytes > receive.max_bytes:
                raise SizeLimitExceeded(receive.path, receive.max_bytes)
            if digest is not None:
                digest.update(chunk)
            yield chunk

    try:
        fs.write_bytes_atomic(receive.path, chunks())
    except requests.exceptions.RequestException:
        # ``requests.exceptions.RequestException`` is itself an ``OSError``
        # subclass; a network failure raised while iterating *chunks* must
        # still reach :func:`perform`'s own classifier, not this catch.
        raise
    except OSError as exc:
        raise SaveFailure(receive.path, exc) from exc
    return _Body(byte_count=body_bytes, sha256="" if digest is None else digest.hexdigest())


_CLASSIFIERS: tuple[tuple[type[requests.exceptions.RequestException], TransportErrorKind], ...] = (
    (requests.exceptions.MissingSchema, "url"),
    (requests.exceptions.InvalidSchema, "url"),
    (requests.exceptions.InvalidURL, "url"),
    (requests.exceptions.SSLError, "tls"),
    (requests.exceptions.Timeout, "timeout"),
)


# urllib3's rendering of the pool or connection a failure belongs to.
_ENDPOINT = re.compile(r"HTTPS?Connection(?:Pool)?\(host='([^']*)', port=(\d+)\): ")
# Python's ``OSError`` rendering inside urllib3's text.
_ERRNO = re.compile(r"\[Errno -?\d+\] ")


def _failure_text(exc: BaseException) -> str:
    """Say why a request failed, in the underlying cause's own words.

    ``requests`` and ``urllib3`` nest the cause in wrappers whose text is their
    ``repr``s (``HTTPConnectionPool(...): Max retries exceeded ... (Caused by
    NewConnectionError("..."))``); this keeps the cause and the ``host:port`` it concerns.
    """
    endpoint = _ENDPOINT.search(str(exc))
    cause = exc
    while True:
        args: tuple[object, ...] = cause.args
        nested: object = getattr(cause, "reason", None)
        if not isinstance(nested, BaseException):
            if any(isinstance(arg, str) for arg in args):
                break
            nested = next((arg for arg in args if isinstance(arg, BaseException)), None)
            if nested is None:
                break
        cause = nested
    text = next((arg for arg in reversed(args) if isinstance(arg, str)), str(cause))
    text = _ERRNO.sub("", _ENDPOINT.sub("", text))
    return text if endpoint is None else f"{endpoint[1]}:{endpoint[2]}: {text}"


def _classify(
    exc: requests.exceptions.RequestException, session: requests.Session
) -> TransportError:
    """Map a ``requests``/``urllib3`` failure onto one of the six transport kinds.

    ``requests`` wraps a read timeout raised mid-stream (while a body is
    being iterated) as a plain ``ConnectionError``, losing its timeout
    identity; recover it from the wrapped ``urllib3`` exception before
    falling back to the ordered classification below. ``InvalidHeader`` is
    classified without its own message, which quotes the offending value;
    ``_validate_headers`` catches the ordinary case earlier and names only
    the header, so this is just a safety net. ``_CLASSIFIERS`` lists only the
    exception types that need a kind other than the ``connection`` fallback:
    ``ConnectTimeout``/``ReadTimeout`` are ``Timeout`` subclasses and need no
    row of their own, and a bare ``ConnectionError`` or
    ``ChunkedEncodingError`` already falls through to ``connection``. Any
    ``RequestException`` matching none of them (an unlisted ``requests``
    failure) still classifies as ``connection``, the catch-all kind.
    """
    message = _failure_text(exc)
    if isinstance(exc, requests.exceptions.TooManyRedirects):
        redirects = len(exc.response.history) if exc.response is not None else session.max_redirects
        return RedirectError(message, redirects=redirects)
    if isinstance(exc, requests.exceptions.InvalidHeader):
        return TransportError("request", "invalid HTTP header")
    if isinstance(exc, requests.exceptions.ConnectionError) and isinstance(
        exc.__context__, urllib3.exceptions.ReadTimeoutError
    ):
        return TransportError("timeout", message)
    for exc_type, kind in _CLASSIFIERS:
        if isinstance(exc, exc_type):
            return TransportError(kind, message)
    return TransportError("connection", message)


@contextmanager
def _insecure_warning_suppressed(verify_tls: bool) -> Iterator[None]:
    """Suppress urllib3's insecure-request warning for one call, when TLS is off."""
    if verify_tls:
        yield
        return
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=urllib3.exceptions.InsecureRequestWarning)
        yield
