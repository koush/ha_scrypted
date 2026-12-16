"""Tests for the Scrypted HTTP module."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import hdrs, web
from aiohttp.web_exceptions import (
    HTTPBadGateway,
    HTTPBadRequest,
    HTTPNotFound,
    HTTPUnauthorized,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.http import KEY_HASS_USER
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME

from custom_components.scrypted import http
from custom_components.scrypted.const import (
    CARDS_JS_FILENAME,
    CONF_SCRYPTED_NVR,
    DEFAULT_SCRYPTED_PORT,
    DOMAIN,
    ENTRYPOINT_HTML_FILENAME,
    ENTRYPOINT_JS_FILENAME,
    LIT_CORE_FILENAME,
    SESSION_COOKIE,
    SESSION_JS_FILENAME,
    SESSION_TTL_SECONDS,
)
from tests.const import (
    API_PATH,
    GENERIC_PATH,
    HOST_WITH_PORT,
    HOST_WITHOUT_PORT,
    PASSWORD,
    TOKEN,
    USERNAME,
)


def _assert_returned_401(response) -> None:
    """Check a refusal was returned as a 401, never raised.

    Home Assistant's ban middleware counts a raised HTTPUnauthorized as a
    failed login and bans the caller after a few. A page whose proxy session
    lapsed (a sleeping laptop, a phone in a pocket) fires several of these
    from the user's own device: they are not login attempts.
    """
    assert isinstance(response, web.Response)
    assert not isinstance(response, HTTPUnauthorized)
    assert response.status == 401


def _register_entry(
    hass, token: str = TOKEN, host: str = HOST_WITH_PORT, **kwargs
) -> MockConfigEntry:
    """Create and register a set-up config entry, as the view finds it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: host, **kwargs.get("data", {})},
        options=kwargs.get("options", {}),
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(token=token)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    return entry


def _body_text(response) -> str:
    """Decode the body from a Response regardless of how aiohttp stores it."""
    body = response.body
    if hasattr(body, "_value"):
        body = body._value
    return body.decode() if isinstance(body, (bytes, bytearray)) else str(body)


# ---------------------------------------------------------------------------
# retrieve_token tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "password", "expected_url"),
    [
        (HOST_WITH_PORT, PASSWORD, f"https://{HOST_WITH_PORT}/login"),
        (
            HOST_WITHOUT_PORT,
            None,
            f"https://{HOST_WITHOUT_PORT}:{DEFAULT_SCRYPTED_PORT}/login",
        ),
    ],
)
async def test_retrieve_token_builds_request(
    login_success_fixture, host, password, expected_url
):
    """Token retrieval should build the login request and return the token."""
    mock_response = AsyncMock()
    mock_response.json = AsyncMock(return_value=login_success_fixture)

    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.get = AsyncMock(return_value=mock_response)

    data = {CONF_HOST: host, CONF_USERNAME: USERNAME}
    if password is not None:
        data[CONF_PASSWORD] = password

    token = await http.retrieve_token(data, mock_session)

    assert token == login_success_fixture["token"]
    called_url = mock_session.get.call_args.args[0]
    assert called_url == expected_url
    headers = mock_session.get.call_args.kwargs["headers"]
    assert headers["authorization"].startswith("Basic ")


async def test_retrieve_token_encodes_credentials_as_utf8(login_success_fixture):
    """Credentials are sent UTF-8 encoded, which is how scrypted decodes them.

    aiohttp's deprecated BasicAuth defaulted to latin-1, so a non-ASCII password
    reached scrypted garbled and the login failed.
    """
    mock_response = AsyncMock()
    mock_response.json = AsyncMock(return_value=login_success_fixture)
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.get = AsyncMock(return_value=mock_response)

    await http.retrieve_token(
        {CONF_HOST: HOST_WITH_PORT, CONF_USERNAME: "user", CONF_PASSWORD: "pässwörd"},
        mock_session,
    )

    expected = "Basic " + base64.b64encode("user:pässwörd".encode()).decode()
    assert mock_session.get.call_args.kwargs["headers"]["authorization"] == expected


async def test_retrieve_token_no_token_in_response(login_error_not_logged_in_fixture):
    """Test ValueError is raised when response has no token."""
    mock_response = AsyncMock()
    mock_response.json = AsyncMock(return_value=login_error_not_logged_in_fixture)

    mock_session = AsyncMock(spec=aiohttp.ClientSession)
    mock_session.get = AsyncMock(return_value=mock_response)

    data = {
        CONF_HOST: HOST_WITH_PORT,
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: "wrongpass",
    }

    with pytest.raises(ValueError, match="No token in response"):
        await http.retrieve_token(data, mock_session)


async def test_retrieve_token_invalid_host_too_many_colons():
    """Test exception is raised for invalid host with multiple colons."""
    mock_session = AsyncMock(spec=aiohttp.ClientSession)

    data = {
        CONF_HOST: f"{HOST_WITH_PORT}:extra",
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: PASSWORD,
    }

    with pytest.raises(Exception, match="invalid Scrypted host"):
        await http.retrieve_token(data, mock_session)


# ---------------------------------------------------------------------------
# ScryptedView tests
# ---------------------------------------------------------------------------


async def test_view_attributes(scrypted_view):
    """Test ScryptedView has correct attributes."""
    assert scrypted_view.name == "api:scrypted"
    assert scrypted_view.url == "/api/scrypted/{entry_id}/{path:.*}"
    assert scrypted_view.requires_auth is False


@pytest.mark.parametrize(
    ("host", "path", "expected"),
    [
        (HOST_WITH_PORT, GENERIC_PATH, f"https://{HOST_WITH_PORT}/{GENERIC_PATH}"),
        (
            HOST_WITHOUT_PORT,
            "path",
            f"https://{HOST_WITHOUT_PORT}:{DEFAULT_SCRYPTED_PORT}/path",
        ),
    ],
)
async def test_create_url_builds_https_urls(hass, scrypted_view, host, path, expected):
    """Ensure _create_url applies default port and quoting rules."""
    entry = _register_entry(hass, host=host)

    assert scrypted_view._create_url(entry, path) == expected


async def test_create_url_invalid_host(hass, scrypted_view):
    """Test URL creation fails for invalid host."""
    entry = _register_entry(hass, host=f"{HOST_WITH_PORT}:extra")

    with pytest.raises(Exception, match="invalid Scrypted host"):
        scrypted_view._create_url(entry, "path")


async def test_create_url_raises_on_invalid_url(hass, scrypted_view):
    """Test _create_url raises HTTPBadRequest for malformed URLs."""
    entry = _register_entry(hass)

    with patch(
        "custom_components.scrypted.http.URL", side_effect=ValueError("invalid")
    ):
        with pytest.raises(HTTPBadRequest):
            scrypted_view._create_url(entry, GENERIC_PATH)


async def test_create_url_rejects_path_outside_base(hass, scrypted_view):
    """Test _create_url rejects paths that don't stay within base path."""
    entry = _register_entry(hass)

    fake_url = SimpleNamespace(path="badpath")
    with patch("custom_components.scrypted.http.URL", return_value=fake_url):
        with pytest.raises(HTTPBadRequest):
            scrypted_view._create_url(entry, GENERIC_PATH)


# ---------------------------------------------------------------------------
# Helper function tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({hdrs.CONNECTION: "Upgrade", hdrs.UPGRADE: "websocket"}, True),
        ({hdrs.CONNECTION: "keep-alive"}, False),
        ({hdrs.CONNECTION: "Upgrade", hdrs.UPGRADE: "h2c"}, False),
        ({hdrs.CONNECTION: "UPGRADE", hdrs.UPGRADE: "WEBSOCKET"}, True),
    ],
)
def test_is_websocket(mock_web_request, headers, expected):
    """_is_websocket should detect upgrade headers case-insensitively."""
    request = mock_web_request(headers=headers)
    assert http._is_websocket(request) is expected


def test_response_header_filters_headers():
    """Test _response_header filters out certain headers."""
    mock_response = MagicMock(spec=aiohttp.ClientResponse)
    mock_response.headers = {
        hdrs.CONTENT_TYPE: "application/json",
        hdrs.CONTENT_LENGTH: "100",
        hdrs.TRANSFER_ENCODING: "chunked",
        hdrs.CONTENT_ENCODING: "gzip",
        "X-Custom-Header": "value",
        "Cache-Control": "no-cache",
    }

    headers = http._response_header(mock_response)

    # These should be filtered out
    assert hdrs.CONTENT_TYPE not in headers
    assert hdrs.CONTENT_LENGTH not in headers
    assert hdrs.TRANSFER_ENCODING not in headers
    assert hdrs.CONTENT_ENCODING not in headers

    # These should remain
    assert headers["X-Custom-Header"] == "value"
    assert headers["Cache-Control"] == "no-cache"


# ---------------------------------------------------------------------------
# _init_header tests
# ---------------------------------------------------------------------------


def test_init_header_filters_and_sets_forwarding(mock_web_request):
    """Headers should be cleaned and forwarded headers applied."""
    request = mock_web_request(
        headers={
            hdrs.CONTENT_LENGTH: "100",
            hdrs.CONTENT_ENCODING: "gzip",
            hdrs.TRANSFER_ENCODING: "chunked",
            hdrs.CONNECTION: "Upgrade",
            hdrs.SEC_WEBSOCKET_EXTENSIONS: "permessage-deflate",
            hdrs.SEC_WEBSOCKET_PROTOCOL: "graphql-ws",
            hdrs.SEC_WEBSOCKET_VERSION: "13",
            hdrs.SEC_WEBSOCKET_KEY: "abc123",
            hdrs.X_FORWARDED_FOR: "10.0.0.1",
            "X-Custom-Header": "value",
        },
        host="myhost.local:8123",
        scheme="https",
    )

    headers = http._init_header(request)

    assert headers[hdrs.X_FORWARDED_FOR] == "10.0.0.1, 192.168.1.50"
    assert headers[hdrs.X_FORWARDED_HOST] == "myhost.local:8123"
    assert headers[hdrs.X_FORWARDED_PROTO] == "https"
    assert hdrs.CONTENT_LENGTH not in headers
    assert hdrs.CONNECTION not in headers
    assert hdrs.SEC_WEBSOCKET_VERSION not in headers
    assert headers["X-Custom-Header"] == "value"


def test_init_header_respects_existing_forwarded_headers(mock_web_request):
    """Existing forwarded headers should be preserved when present."""
    request = mock_web_request(
        headers={
            hdrs.X_FORWARDED_HOST: "original.host",
            hdrs.X_FORWARDED_PROTO: "http",
            hdrs.X_FORWARDED_FOR: "10.0.0.1",
        },
        scheme="https",
    )
    headers = http._init_header(request)
    assert headers[hdrs.X_FORWARDED_HOST] == "original.host"
    assert headers[hdrs.X_FORWARDED_PROTO] == "http"
    assert headers[hdrs.X_FORWARDED_FOR] == "10.0.0.1, 192.168.1.50"


def test_init_header_sets_forwarded_for_when_missing(mock_web_request):
    """When X-Forwarded-For is absent, it should be set from the peername."""
    request = mock_web_request(headers={})
    headers = http._init_header(request)
    assert headers[hdrs.X_FORWARDED_FOR] == "192.168.1.50"


def test_init_header_raises_on_missing_peername(mock_web_request):
    """Test _init_header raises HTTPBadRequest when peername is missing."""
    request = mock_web_request(peername=None)
    with pytest.raises(HTTPBadRequest):
        http._init_header(request)


# ---------------------------------------------------------------------------
# ScryptedView._handle tests (static file serving)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (LIT_CORE_FILENAME, "lit-core-content"),
        (ENTRYPOINT_JS_FILENAME, "scrypted js-content"),
        (SESSION_JS_FILENAME, "scrypted_session session-content"),
        (CARDS_JS_FILENAME, "cards-content"),
    ],
)
async def test_handle_static_js(scrypted_view, mock_web_request, path, expected):
    """Public modules are served without auth, for any entry, with cache disabled."""
    request = mock_web_request(authenticated=False)
    response = await scrypted_view._handle(request, "unknown-entry", path)

    assert _body_text(response) == expected
    assert response.headers["Content-Type"] == "text/javascript"
    assert response.headers["Cache-Control"] == "no-store, max-age=0"
    scrypted_view._session.request.assert_not_called()


@pytest.mark.parametrize(
    ("entry_kwargs", "ui"),
    [
        ({}, "core"),
        ({"options": {CONF_SCRYPTED_NVR: True}}, "nvr"),
        ({"data": {CONF_SCRYPTED_NVR: True}}, "nvr"),
        (
            {"data": {CONF_SCRYPTED_NVR: True}, "options": {CONF_SCRYPTED_NVR: False}},
            "core",
        ),
    ],
)
async def test_handle_entrypoint_html(
    hass, scrypted_view, mock_web_request, entry_kwargs, ui
):
    """entrypoint.html names the registered entry and the UI its options select."""
    entry = _register_entry(hass, **entry_kwargs)

    request = mock_web_request()
    response = await scrypted_view._handle(
        request, entry.entry_id, ENTRYPOINT_HTML_FILENAME
    )

    assert _body_text(response) == (
        f"scrypted /api/scrypted/{entry.entry_id.lower()}/ {ui} html-content"
    )
    assert response.headers["Content-Type"] == "text/html"
    assert response.headers["Cache-Control"] == "no-store, max-age=0"


async def test_handle_entrypoint_html_lowercases_entry_id(
    hass, scrypted_view, mock_web_request
):
    """Regression: entry IDs are uppercase ULIDs; proxy URLs are lowercase."""
    entry = _register_entry(hass)
    assert entry.entry_id == entry.entry_id.upper()

    response = await scrypted_view._handle(
        mock_web_request(), entry.entry_id.lower(), ENTRYPOINT_HTML_FILENAME
    )

    assert _body_text(response) == (
        f"scrypted /api/scrypted/{entry.entry_id.lower()}/ core html-content"
    )


@pytest.mark.parametrize(
    "path", [ENTRYPOINT_HTML_FILENAME, GENERIC_PATH, "login", "unknown.js"]
)
async def test_handle_rejects_unauthenticated(
    hass, scrypted_view, mock_web_request, path
):
    """Without Home Assistant auth or a session nothing entry-specific is served."""
    entry = _register_entry(hass)
    scrypted_view._session.ws_connect = MagicMock()
    request = mock_web_request(
        authenticated=False,
        headers={"Connection": "Upgrade", "Upgrade": "websocket"},
    )

    response = await scrypted_view._handle(request, entry.entry_id, path)

    _assert_returned_401(response)
    scrypted_view._session.request.assert_not_called()
    scrypted_view._session.ws_connect.assert_not_called()


async def test_handle_rejects_unknown_session(hass, scrypted_view, mock_web_request):
    """A cookie that isn't a live session is no better than none."""
    entry = _register_entry(hass)
    request = mock_web_request(authenticated=False, cookies={SESSION_COOKIE: "made-up"})

    response = await scrypted_view._handle(request, entry.entry_id, GENERIC_PATH)

    _assert_returned_401(response)


async def test_handle_rejects_unauthenticated_before_the_entry_lookup(
    scrypted_view, mock_web_request
):
    """Unauthenticated callers can't probe which entry IDs exist."""
    request = mock_web_request(authenticated=False)

    response = await scrypted_view._handle(request, "unknown-entry", GENERIC_PATH)

    _assert_returned_401(response)


async def test_handle_unknown_entry_is_not_found(scrypted_view, mock_web_request):
    """An authenticated request for an entry that isn't set up gets a 404."""
    with pytest.raises(HTTPNotFound):
        await scrypted_view._handle(
            mock_web_request(), "unknown-entry", ENTRYPOINT_HTML_FILENAME
        )
    scrypted_view._session.request.assert_not_called()


async def test_handle_unknown_entry_without_domain_data(
    hass, scrypted_view, mock_web_request
):
    """With no entry set up at all the proxy still answers 404."""
    hass.data.pop(DOMAIN)
    with pytest.raises(HTTPNotFound):
        await scrypted_view._handle(mock_web_request(), "unknown-entry", GENERIC_PATH)


async def test_handle_accepts_a_session_cookie(
    hass, scrypted_view, mock_web_request, proxy_sessions
):
    """A live session stands in for Home Assistant auth."""
    entry = _register_entry(hass)
    session_id = proxy_sessions.issue("user", None)
    request = mock_web_request(
        authenticated=False,
        headers={"Connection": "keep-alive"},
        cookies={SESSION_COOKIE: session_id},
    )

    with patch(
        "custom_components.scrypted.http.ScryptedView._handle_request",
        new_callable=AsyncMock,
        return_value="proxied",
    ) as mock_req:
        response = await scrypted_view._handle(request, entry.entry_id, API_PATH)

    mock_req.assert_called_once_with(request, entry, API_PATH)
    assert response == "proxied"


async def test_handle_proxies_to_websocket(hass, scrypted_view, mock_web_request):
    """Test _handle delegates to _handle_websocket for websocket requests."""
    entry = _register_entry(hass)
    request = mock_web_request(
        headers={"Connection": "Upgrade", "Upgrade": "websocket"}
    )

    mock_ws_response = MagicMock()
    with patch(
        "custom_components.scrypted.http.ScryptedView._handle_websocket",
        new_callable=AsyncMock,
        return_value=mock_ws_response,
    ) as mock_ws:
        response = await scrypted_view._handle(request, entry.entry_id, GENERIC_PATH)

    mock_ws.assert_called_once_with(request, entry, GENERIC_PATH)
    assert response == mock_ws_response


async def test_handle_proxies_to_request(hass, scrypted_view, mock_web_request):
    """Test _handle delegates to _handle_request for regular requests."""
    entry = _register_entry(hass)
    request = mock_web_request(headers={"Connection": "keep-alive"})

    mock_response = MagicMock()
    with patch(
        "custom_components.scrypted.http.ScryptedView._handle_request",
        new_callable=AsyncMock,
        return_value=mock_response,
    ) as mock_req:
        response = await scrypted_view._handle(request, entry.entry_id, API_PATH)

    mock_req.assert_called_once_with(request, entry, API_PATH)
    assert response == mock_response


async def test_handle_raises_bad_gateway_on_client_error(
    hass, scrypted_view, mock_web_request
):
    """Test _handle raises HTTPBadGateway on aiohttp.ClientError."""
    entry = _register_entry(hass)
    request = mock_web_request(headers={"Connection": "keep-alive"})

    with patch(
        "custom_components.scrypted.http.ScryptedView._handle_request",
        new_callable=AsyncMock,
        side_effect=aiohttp.ClientError(),
    ):
        with pytest.raises(HTTPBadGateway):
            await scrypted_view._handle(request, entry.entry_id, API_PATH)


@pytest.mark.parametrize(
    ("headers", "expected_protocols"),
    [
        ({hdrs.SEC_WEBSOCKET_PROTOCOL: "proto1, proto2"}, ["proto1", "proto2"]),
        ({}, ()),
    ],
)
@pytest.mark.parametrize(
    ("query", "expected_suffix"),
    [
        ({"a": "1", "authSig": "signature"}, "?a=1"),
        ({"authSig": "signature"}, ""),
        ({}, ""),
    ],
)
async def test_handle_websocket_builds_headers_and_query(
    hass,
    scrypted_view,
    mock_web_request,
    headers,
    expected_protocols,
    query,
    expected_suffix,
):
    """_handle_websocket sets Scrypted's auth and protocols, forwarding the query."""
    entry = _register_entry(hass)
    request = mock_web_request(
        headers={**headers, "authorization": "Bearer ha-access-token"}, query=query
    )

    fake_server_ws = AsyncMock()
    fake_server_ws.closed = False
    fake_server_ws.close_code = None

    class DummyContextManager:
        def __init__(self, ws):
            self.ws = ws

        async def __aenter__(self):
            return self.ws

        async def __aexit__(self, exc_type, exc, tb):
            return False

    client_ws = AsyncMock()

    def fake_ws_connect(*args, **kwargs):
        return DummyContextManager(client_ws)

    scrypted_view._session.ws_connect = MagicMock(side_effect=fake_ws_connect)

    with (
        patch(
            "custom_components.scrypted.http.web.WebSocketResponse",
            return_value=fake_server_ws,
        ),
        patch(
            "custom_components.scrypted.http._websocket_forward",
            AsyncMock(return_value=None),
        ) as forward,
    ):
        response = await scrypted_view._handle_websocket(request, entry, API_PATH)

    expected_url = f"https://{HOST_WITH_PORT}/{API_PATH}{expected_suffix}"
    scrypted_view._session.ws_connect.assert_called_once()
    call_args = scrypted_view._session.ws_connect.call_args
    assert call_args.args[0] == expected_url
    forwarded = call_args.kwargs["headers"]
    assert [v for k, v in forwarded.items() if k.lower() == "authorization"] == [
        f"Bearer {TOKEN}"
    ]
    assert call_args.kwargs["protocols"] == expected_protocols
    fake_server_ws.prepare.assert_awaited_once_with(request)
    assert response == fake_server_ws
    assert forward.await_count == 2


class _FakeUpstreamResponse:
    """Minimal stand-in for an aiohttp.ClientResponse used as a context manager."""

    def __init__(
        self,
        headers,
        chunks=(),
        body=b"",
        error=None,
        status=200,
        content_type="application/json",
    ):
        self.headers = headers
        self.status = status
        self.content_type = content_type
        self.content = self
        self._chunks = chunks
        self._body = body
        self._error = error

    async def read(self):
        return self._body

    async def iter_chunked(self, size):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _proxy_request(mock_web_request, **kwargs):
    """Build a mock request suitable for _handle_request."""
    request = mock_web_request(**kwargs)
    request.method = "GET"
    request.content = b""
    return request


async def test_handle_request_returns_buffered_small_response(
    hass, scrypted_view, mock_web_request
):
    """_handle_request should buffer small responses into a plain web.Response."""
    entry = _register_entry(hass)
    request = _proxy_request(mock_web_request)
    upstream = _FakeUpstreamResponse(
        {hdrs.CONTENT_LENGTH: "5", "X-Test": "1"}, body=b"hello"
    )
    scrypted_view._session.request = MagicMock(return_value=upstream)

    response = await scrypted_view._handle_request(request, entry, API_PATH)

    assert isinstance(response, web.Response)
    assert response.status == 200
    assert response.body == b"hello"
    assert response.headers["X-Test"] == "1"


async def test_handle_request_streams_large_responses(
    hass, scrypted_view, mock_web_request
):
    """_handle_request should stream large responses."""
    entry = _register_entry(hass)
    request = _proxy_request(mock_web_request)
    upstream = _FakeUpstreamResponse(
        {hdrs.CONTENT_LENGTH: "5000000", "X-Test": "1"}, chunks=(b"chunk1", b"chunk2")
    )
    scrypted_view._session.request = MagicMock(return_value=upstream)

    fake_stream = MagicMock()
    fake_stream.prepare = AsyncMock()
    fake_stream.write = AsyncMock()

    with patch(
        "custom_components.scrypted.http.web.StreamResponse", return_value=fake_stream
    ):
        response = await scrypted_view._handle_request(request, entry, API_PATH)

    scrypted_view._session.request.assert_called_once()
    fake_stream.prepare.assert_awaited_once_with(request)
    fake_stream.write.assert_any_await(b"chunk1")
    fake_stream.write.assert_any_await(b"chunk2")
    assert response == fake_stream


@pytest.mark.parametrize(
    "error", [aiohttp.ClientPayloadError(), ConnectionResetError()]
)
async def test_handle_request_stream_error_returns_partial_response(
    hass, scrypted_view, mock_web_request, error
):
    """_handle_request should swallow upstream stream errors and return the response."""
    entry = _register_entry(hass)
    request = _proxy_request(mock_web_request)
    upstream = _FakeUpstreamResponse(
        {hdrs.CONTENT_LENGTH: "5000000"}, chunks=(b"chunk1",), error=error
    )
    scrypted_view._session.request = MagicMock(return_value=upstream)

    fake_stream = MagicMock()
    fake_stream.prepare = AsyncMock()
    fake_stream.write = AsyncMock()

    with patch(
        "custom_components.scrypted.http.web.StreamResponse", return_value=fake_stream
    ):
        response = await scrypted_view._handle_request(request, entry, API_PATH)

    fake_stream.write.assert_awaited_once_with(b"chunk1")
    assert response == fake_stream


class _DummyMsg:
    """Minimal websocket message."""

    def __init__(self, msg_type, data=b"", extra=None):
        self.type = msg_type
        self.data = data
        self.extra = extra


class _DummyWS:
    """Minimal websocket that records what was sent to it."""

    def __init__(self, messages=(), error=None, closed=False, close_code=None):
        self._messages = messages
        self._error = error
        self.sent = []
        self.closed = closed
        self.close_code = close_code

    def __aiter__(self):
        async def _gen():
            for msg in self._messages:
                yield msg
            if self._error is not None:
                raise self._error

        return _gen()

    async def send_str(self, data):
        self.sent.append(("str", data))

    async def send_bytes(self, data):
        self.sent.append(("bytes", data))

    async def ping(self):
        self.sent.append(("ping", None))

    async def pong(self):
        self.sent.append(("pong", None))

    async def close(self, code=None, message=None):
        self.sent.append(("close", code, message))


async def test_websocket_forward_handles_message_types():
    """_websocket_forward should route text, binary, ping, and pong frames."""
    source = _DummyWS(
        [
            _DummyMsg(aiohttp.WSMsgType.TEXT, "hi"),
            _DummyMsg(aiohttp.WSMsgType.BINARY, b"bytes"),
            _DummyMsg(aiohttp.WSMsgType.PING),
            _DummyMsg(aiohttp.WSMsgType.PONG),
        ]
    )
    target = _DummyWS()

    await http._websocket_forward(source, target)

    assert target.sent == [
        ("str", "hi"),
        ("bytes", b"bytes"),
        ("ping", None),
        ("pong", None),
    ]


async def test_websocket_forward_closes_target_when_closed():
    """_websocket_forward should propagate close when the target is already closed."""
    source = _DummyWS([_DummyMsg(aiohttp.WSMsgType.CLOSE, extra="bye")])
    target = _DummyWS(closed=True, close_code=1000)

    await http._websocket_forward(source, target)

    assert target.sent == [("close", 1000, "bye")]


@pytest.mark.parametrize("error", [RuntimeError(), ConnectionResetError()])
async def test_websocket_forward_swallows_connection_errors(error):
    """_websocket_forward should log and return on runtime/connection errors."""
    source = _DummyWS([_DummyMsg(aiohttp.WSMsgType.TEXT, "hi")], error=error)
    target = _DummyWS()

    await http._websocket_forward(source, target)

    assert target.sent == [("str", "hi")]


# ---------------------------------------------------------------------------
# ScryptedView.load_files tests
# ---------------------------------------------------------------------------


def test_load_files():
    """Test load_files reads files and sets futures."""
    loop = asyncio.new_event_loop()

    public = [
        LIT_CORE_FILENAME,
        ENTRYPOINT_JS_FILENAME,
        SESSION_JS_FILENAME,
        CARDS_JS_FILENAME,
    ]
    view = SimpleNamespace(
        _public_files={name: loop.create_future() for name in public},
        entrypoint_html=loop.create_future(),
    )

    def fake_read_text(self, encoding="utf-8"):
        return f"{self.name} content"

    try:
        with patch("pathlib.Path.read_text", side_effect=fake_read_text, autospec=True):
            http.ScryptedView.load_files(view, loop)

        loop.run_until_complete(asyncio.sleep(0))

        for name in public:
            assert view._public_files[name].result() == f"{name} content"
        assert view.entrypoint_html.result() == f"{ENTRYPOINT_HTML_FILENAME} content"
    finally:
        loop.close()


@pytest.mark.parametrize(
    ("cookie", "expected"),
    [
        ("login_user_token=s%3Aabc; theme=dark", "theme=dark"),
        ("theme=dark; login_user_token_insecure=s%3Aabc", "theme=dark"),
        # values may contain "=", and whitespace around names is tolerated
        (" a=b=c ;  login_user_token = x ; d=e", "a=b=c; d=e"),
        # only other cookies' names that merely contain the word are kept
        ("my_login_user_token=keep", "my_login_user_token=keep"),
        ("login_user_token=only", ""),
        # the proxy's own session is never Scrypted's business
        ("scrypted_session=abc; theme=dark", "theme=dark"),
    ],
)
def test_strip_login_cookies(cookie, expected):
    """Only Scrypted's own login cookies are removed."""
    assert http._strip_login_cookies(cookie) == expected


@pytest.mark.parametrize("header_name", ["Cookie", "cookie", "COOKIE"])
def test_init_header_drops_scrypted_login_cookie(mock_web_request, header_name):
    """The per-entry bearer token must decide the Scrypted user, not a browser cookie."""
    request = mock_web_request(
        headers={header_name: "login_user_token=s%3Afull-user; theme=dark"}
    )

    headers = http._init_header(request)

    forwarded = {name.lower(): value for name, value in headers.items()}
    assert forwarded["cookie"] == "theme=dark"


def test_init_header_omits_cookie_holding_only_the_login(mock_web_request):
    """With nothing left after stripping, no Cookie header is forwarded at all."""
    request = mock_web_request(headers={hdrs.COOKIE: "login_user_token=s%3Afull-user"})

    headers = http._init_header(request)

    assert all(name.lower() != "cookie" for name in headers)


# ---------------------------------------------------------------------------
# Proxy sessions
# ---------------------------------------------------------------------------


def test_sessions_issue_and_validate():
    """An issued session is valid; unknown and missing IDs are not."""
    sessions = http.ScryptedSessions()
    session_id = sessions.issue("user", None)

    assert len(session_id) >= 32
    assert sessions.is_valid(session_id)
    assert not sessions.is_valid("made-up")
    assert not sessions.is_valid(None)


def test_sessions_extend_the_same_users_session():
    """Refreshing keeps the ID and pushes the expiry out."""
    sessions = http.ScryptedSessions()
    with patch("custom_components.scrypted.http.time.monotonic", return_value=1000.0):
        session_id = sessions.issue("user", None)
    with patch(
        "custom_components.scrypted.http.time.monotonic",
        return_value=1000.0 + SESSION_TTL_SECONDS - 1,
    ):
        assert sessions.issue("user", session_id) == session_id
    with patch(
        "custom_components.scrypted.http.time.monotonic",
        return_value=1000.0 + SESSION_TTL_SECONDS + 1,
    ):
        assert sessions.is_valid(session_id)


def test_sessions_never_extend_another_users_session():
    """A cookie from another user, or an expired one, gets a fresh ID."""
    sessions = http.ScryptedSessions()
    theirs = sessions.issue("other", None)

    mine = sessions.issue("user", theirs)
    assert mine != theirs
    assert sessions.issue("user", "made-up") not in (mine, theirs, "made-up")


def test_sessions_expire():
    """Sessions lapse after the TTL and are forgotten."""
    sessions = http.ScryptedSessions()
    with patch("custom_components.scrypted.http.time.monotonic", return_value=1000.0):
        session_id = sessions.issue("user", None)
    with patch(
        "custom_components.scrypted.http.time.monotonic",
        return_value=1000.0 + SESSION_TTL_SECONDS,
    ):
        assert not sessions.is_valid(session_id)
    assert session_id not in sessions._sessions


def test_sessions_prune_expired_on_issue():
    """Issuing drops expired sessions, so the store can't grow without bound."""
    sessions = http.ScryptedSessions()
    with patch("custom_components.scrypted.http.time.monotonic", return_value=1000.0):
        stale = sessions.issue("user", None)
    with patch(
        "custom_components.scrypted.http.time.monotonic",
        return_value=1000.0 + SESSION_TTL_SECONDS,
    ):
        fresh = sessions.issue("user", stale)

    assert fresh != stale
    assert list(sessions._sessions) == [fresh]


def _session_request(user_id="user", cookies=None, secure=True):
    request = MagicMock(spec=web.Request)
    request.__getitem__.side_effect = {KEY_HASS_USER: SimpleNamespace(id=user_id)}.get
    request.cookies = cookies or {}
    request.secure = secure
    return request


def test_session_view_attributes():
    """The session endpoint requires Home Assistant auth."""
    view = http.ScryptedSessionView(http.ScryptedSessions())
    assert view.url == "/api/scrypted_session"
    assert view.name == "api:scrypted_session"
    assert view.requires_auth is True


@pytest.mark.parametrize("secure", [True, False])
async def test_session_view_sets_the_cookie(secure):
    """The cookie is HttpOnly, SameSite=Strict, scoped to the proxy, and short-lived."""
    sessions = http.ScryptedSessions()
    view = http.ScryptedSessionView(sessions)

    response = await view.post(_session_request(secure=secure))

    cookie = response.cookies[SESSION_COOKIE]
    assert sessions.is_valid(cookie.value)
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Strict"
    assert cookie["path"] == "/api/scrypted/"
    assert cookie["max-age"] == str(SESSION_TTL_SECONDS)
    assert bool(cookie["secure"]) is secure
    assert json.loads(response.body) == {"expires_in": SESSION_TTL_SECONDS}


async def test_session_view_extends_the_callers_session():
    """A refresh from the same user keeps the cookie's session."""
    sessions = http.ScryptedSessions()
    view = http.ScryptedSessionView(sessions)
    session_id = sessions.issue("user", None)

    response = await view.post(_session_request(cookies={SESSION_COOKIE: session_id}))

    assert response.cookies[SESSION_COOKIE].value == session_id


async def test_session_view_replaces_another_users_session():
    """A browser switching Home Assistant users gets a session of its own."""
    sessions = http.ScryptedSessions()
    view = http.ScryptedSessionView(sessions)
    theirs = sessions.issue("other", None)

    response = await view.post(_session_request(cookies={SESSION_COOKIE: theirs}))

    assert response.cookies[SESSION_COOKIE].value != theirs


# ---------------------------------------------------------------------------
# What reaches Scrypted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header_name", ["Authorization", "authorization", "AUTHORIZATION"]
)
def test_init_header_drops_home_assistant_authorization(mock_web_request, header_name):
    """Home Assistant's bearer token is never forwarded to Scrypted."""
    request = mock_web_request(headers={header_name: "Bearer ha-access-token"})

    headers = http._init_header(request)

    assert all(name.lower() != "authorization" for name in headers)


async def test_handle_request_forwards_scrypted_auth_only(
    hass, scrypted_view, mock_web_request
):
    """The upstream request carries the entry's token and none of the caller's auth."""
    entry = _register_entry(hass)
    request = _proxy_request(
        mock_web_request,
        headers={
            "authorization": "Bearer ha-access-token",
            hdrs.COOKIE: f"{SESSION_COOKIE}=abc; login_user_token=x; theme=dark",
        },
        query={"a": "1", "authSig": "signature"},
    )
    upstream = _FakeUpstreamResponse({hdrs.CONTENT_LENGTH: "2"}, body=b"{}")
    scrypted_view._session.request = MagicMock(return_value=upstream)

    await scrypted_view._handle_request(request, entry, API_PATH)

    kwargs = scrypted_view._session.request.call_args.kwargs
    headers = {name.lower(): value for name, value in kwargs["headers"].items()}
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert len([n for n in kwargs["headers"] if n.lower() == "authorization"]) == 1
    assert headers["cookie"] == "theme=dark"
    assert kwargs["params"] == [("a", "1")]


@pytest.mark.parametrize(
    "path", ["login", "login/", "LOGIN", "Login/", "/login", "//login//"]
)
async def test_handle_request_redacts_the_login_token(
    hass, scrypted_view, mock_web_request, path
):
    """Scrypted's login response reaches the browser without the permanent token."""
    entry = _register_entry(hass)
    request = _proxy_request(mock_web_request)
    upstream = _FakeUpstreamResponse(
        {"X-Test": "1"},
        body=json.dumps(
            {"username": USERNAME, "token": TOKEN, "authorization": "Bearer x"}
        ).encode(),
    )
    scrypted_view._session.request = MagicMock(return_value=upstream)

    response = await scrypted_view._handle_request(request, entry, path)

    assert json.loads(response.body) == {
        "username": USERNAME,
        "authorization": "Bearer x",
    }
    assert response.headers["X-Test"] == "1"


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2]", b'{"username": "testuser"}', b'{"token": null}'],
)
def test_redact_login_body_passes_other_bodies_through(body):
    """Bodies without a token to remove are returned untouched."""
    assert http._redact_login_body(body) == body


async def test_handle_request_only_redacts_json_login(
    hass, scrypted_view, mock_web_request
):
    """A non-JSON login response, or another path's JSON, is passed through."""
    entry = _register_entry(hass)
    body = json.dumps({"token": TOKEN}).encode()
    for path, content_type in (
        ("login", "text/html"),
        ("endpoint/login", "application/json"),
    ):
        upstream = _FakeUpstreamResponse(
            {hdrs.CONTENT_LENGTH: str(len(body))}, body=body, content_type=content_type
        )
        scrypted_view._session.request = MagicMock(return_value=upstream)

        response = await scrypted_view._handle_request(
            _proxy_request(mock_web_request), entry, path
        )

        assert response.body == body
