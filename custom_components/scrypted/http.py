"""The Scrypted integration."""

import asyncio
from collections.abc import Iterable
from ipaddress import ip_address
import json
import logging
from pathlib import Path
import secrets
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import ClientTimeout, hdrs, web
from aiohttp.web_exceptions import (
    HTTPBadGateway,
    HTTPBadRequest,
    HTTPNotFound,
)
from multidict import CIMultiDict
from yarl import URL

from homeassistant.components.http import (
    KEY_AUTHENTICATED,
    KEY_HASS_USER,
    HomeAssistantView,
)
from homeassistant.components.http.auth import SIGN_QUERY_PARAM
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import (
    CARDS_JS_FILENAME,
    CONF_SCRYPTED_NVR,
    DEFAULT_SCRYPTED_PORT,
    DOMAIN,
    ENTRYPOINT_HTML_FILENAME,
    ENTRYPOINT_JS_FILENAME,
    LIT_CORE_FILENAME,
    SESSION_COOKIE,
    SESSION_COOKIE_PATH,
    SESSION_JS_FILENAME,
    SESSION_TTL_SECONDS,
    SESSION_URL,
)

_LOGGER = logging.getLogger(__name__)

PUBLIC_FILENAMES = (
    LIT_CORE_FILENAME,
    ENTRYPOINT_JS_FILENAME,
    SESSION_JS_FILENAME,
    CARDS_JS_FILENAME,
)


async def retrieve_token(data: dict[str, Any], session: aiohttp.ClientSession) -> str:
    """Retrieve token from Scrypted server."""
    username = data[CONF_USERNAME]
    password = data.get(CONF_PASSWORD, "")
    resp = await session.get(
        f"{_entry_base_url(data[CONF_HOST])}/login",
        # UTF-8, which is how scrypted decodes Basic credentials.
        headers={"authorization": aiohttp.encode_basic_auth(username, password)},
        json={"username": username},
        raise_for_status=True,
        verify_ssl=False,
    )
    resp_json = await resp.json()
    if "token" not in resp_json:
        raise ValueError("No token in response")

    return resp_json["token"]


class ScryptedSessions:
    """Short-lived browser sessions for the proxy, one per Home Assistant login.

    The panel iframe, the NVR cards and media thumbnails are loaded by the
    browser itself, which can't attach Home Assistant's bearer token. Rather
    than putting a credential in their URLs, an authenticated call to
    ScryptedSessionView sets an HttpOnly cookie holding one of these random
    IDs, which the proxy accepts in place of Home Assistant auth.
    """

    def __init__(self) -> None:
        """Initialize an empty session store."""
        # session id -> (Home Assistant user id, expiry on the monotonic clock)
        self._sessions: dict[str, tuple[str, float]] = {}

    def _prune(self, now: float) -> None:
        for session_id in [s for s, (_, exp) in self._sessions.items() if exp <= now]:
            del self._sessions[session_id]

    def issue(self, user_id: str, current: str | None) -> str:
        """Extend the user's current session, or start a new one."""
        now = time.monotonic()
        self._prune(now)
        if current is None or self._sessions.get(current, ("", 0.0))[0] != user_id:
            current = secrets.token_urlsafe(32)
        self._sessions[current] = (user_id, now + SESSION_TTL_SECONDS)
        return current

    def is_valid(self, session_id: str | None) -> bool:
        """Return whether a session exists and has not expired."""
        if session_id is None or (session := self._sessions.get(session_id)) is None:
            return False
        if session[1] <= time.monotonic():
            del self._sessions[session_id]
            return False
        return True


class ScryptedSessionView(HomeAssistantView):
    """Issue the cookie that lets this browser use the proxy."""

    name = "api:scrypted_session"
    url = SESSION_URL
    requires_auth = True

    def __init__(self, sessions: ScryptedSessions) -> None:
        """Initialize the view."""
        self._sessions = sessions

    async def post(self, request: web.Request) -> web.Response:
        """Start or extend the caller's session."""
        session_id = self._sessions.issue(
            request[KEY_HASS_USER].id, request.cookies.get(SESSION_COOKIE)
        )
        response = web.json_response({"expires_in": SESSION_TTL_SECONDS})
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=SESSION_TTL_SECONDS,
            path=SESSION_COOKIE_PATH,
            secure=request.secure,
            httponly=True,
            samesite="Strict",
        )
        return response


def _entry_base_url(host: str) -> str:
    """Return the Scrypted server's base URL for a configured host."""
    ipport = host.split(":")
    if len(ipport) > 2:
        raise Exception("invalid Scrypted host")
    ip = ipport[0]
    port = ipport[1] if len(ipport) == 2 else DEFAULT_SCRYPTED_PORT
    return f"https://{ip}:{port}"


def proxy_entry_id(entry_id: str) -> str:
    """Return an entry ID as it appears in browser-facing proxy URLs.

    Home Assistant generates config entry IDs as uppercase ULIDs, but the
    side panel is registered under a lowercase path and the Scrypted NVR UI
    derives that panel path from the proxy URL it was loaded from. Lowercasing
    the ID everywhere keeps the two in agreement.
    """
    return entry_id.lower()


class ScryptedView(HomeAssistantView):
    """Proxy a config entry's Scrypted server for the panel, cards and media.

    Keyed by config entry ID. The Scrypted token never leaves Home Assistant:
    it is only added to the upstream request. Callers need Home Assistant auth
    (a bearer token or a signed path) or a session cookie from
    ScryptedSessionView. requires_auth is off only so the cookie can count.
    """

    name = "api:scrypted"
    url = "/api/scrypted/{entry_id}/{path:.*}"
    requires_auth = False

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        sessions: ScryptedSessions,
    ) -> None:
        """Initialize the proxy view."""
        self.hass = hass
        self._session = session
        self._sessions = sessions
        # Served without auth: Home Assistant loads these modules before any
        # session exists. Nothing in them is entry-specific or secret.
        self._public_files: dict[str, asyncio.Future[str]] = {
            filename: asyncio.Future[str]() for filename in PUBLIC_FILENAMES
        }
        self.entrypoint_html = asyncio.Future[str]()
        loop = asyncio.get_running_loop()
        hass.async_add_executor_job(lambda: self.load_files(loop))

    def load_files(self, loop: asyncio.AbstractEventLoop):
        """Load static files from disk and set futures with results."""
        base_dir = Path(__file__).parent
        files = {
            **self._public_files,
            ENTRYPOINT_HTML_FILENAME: self.entrypoint_html,
        }
        for filename, future in files.items():
            text = (base_dir / filename).read_text(encoding="utf-8")
            loop.call_soon_threadsafe(future.set_result, text)

    def _is_authorized(self, request: web.Request) -> bool:
        """Return whether the caller is a Home Assistant user."""
        return bool(request.get(KEY_AUTHENTICATED)) or self._sessions.is_valid(
            request.cookies.get(SESSION_COOKIE)
        )

    def _get_entry(self, entry_id: str) -> ConfigEntry:
        """Return a set-up entry, or 404 without echoing the ID into logs.

        Browser-facing URLs use the lowercase form from proxy_entry_id while
        the configured entries use Home Assistant's generated ID, so compare
        case-insensitively.
        """
        wanted = proxy_entry_id(entry_id)
        for configured_id, entry in self.hass.data.get(DOMAIN, {}).items():
            if proxy_entry_id(configured_id) == wanted:
                return entry
        raise HTTPNotFound()

    @staticmethod
    def _create_url(entry: ConfigEntry, path: str) -> str:
        """Create URL to service."""
        base_path = "/"
        url = f"{_entry_base_url(entry.data[CONF_HOST])}/{quote(path)}"

        try:
            if not URL(url).path.startswith(base_path):
                raise HTTPBadRequest()
        except ValueError as err:
            raise HTTPBadRequest() from err

        return url

    async def _handle(
        self, request: web.Request, entry_id: str, path: str
    ) -> web.Response | web.StreamResponse | web.WebSocketResponse:
        """Route data to Hass.io ingress service."""
        try:
            if (public_file := self._public_files.get(path)) is not None:
                return web.Response(
                    body=(await public_file).replace("__DOMAIN__", DOMAIN),
                    headers={
                        "Content-Type": "text/javascript",
                        "Cache-Control": "no-store, max-age=0",
                    },
                )

            # Returned, never raised: Home Assistant's ban middleware counts a
            # raised 401 as a failed login and bans the caller after a few,
            # and a page whose session lapsed (a laptop waking, a phone in a
            # pocket) sends several of these from the user's own device.
            if not self._is_authorized(request):
                return web.Response(status=401, text="401: Unauthorized")
            entry = self._get_entry(entry_id)

            if path == ENTRYPOINT_HTML_FILENAME:
                nvr = entry.options.get(
                    CONF_SCRYPTED_NVR, entry.data.get(CONF_SCRYPTED_NVR, False)
                )
                body = (
                    (await self.entrypoint_html)
                    .replace("__DOMAIN__", DOMAIN)
                    # The registered ID, never the request's: it lands in a
                    # script. Lowercased like every proxy URL it is compared
                    # against.
                    .replace("__ENTRY_ID__", proxy_entry_id(entry.entry_id))
                    .replace("__UI__", "nvr" if nvr else "core")
                )
                return web.Response(
                    body=body,
                    headers={
                        "Content-Type": "text/html",
                        "Cache-Control": "no-store, max-age=0",
                    },
                )

            # Websocket
            if _is_websocket(request):
                return await self._handle_websocket(request, entry, path)

            # Request
            return await self._handle_request(request, entry, path)

        except aiohttp.ClientError as err:
            _LOGGER.debug("Ingress error with %s: %s", path, err)

        raise HTTPBadGateway() from None

    get = _handle
    post = _handle
    put = _handle
    delete = _handle
    patch = _handle
    # options = _handle

    async def _handle_websocket(
        self, request: web.Request, entry: ConfigEntry, path: str
    ) -> web.WebSocketResponse:
        """Ingress route for websocket."""
        req_protocols: Iterable[str]
        if hdrs.SEC_WEBSOCKET_PROTOCOL in request.headers:
            req_protocols = [
                str(proto.strip())
                for proto in request.headers[hdrs.SEC_WEBSOCKET_PROTOCOL].split(",")
            ]
        else:
            req_protocols = ()

        ws_server = web.WebSocketResponse(
            protocols=req_protocols,
            autoclose=False,
            autoping=False,
            max_msg_size=4194304 * 4,
        )
        await ws_server.prepare(request)

        # Preparing
        url = self._create_url(entry, path)
        source_header = _init_header(request)
        source_header[hdrs.AUTHORIZATION] = f"Bearer {entry.runtime_data.token}"

        # Support GET query
        if query := _upstream_query(request):
            url = str(URL(url).with_query(query))

        # Start proxy
        async with self._session.ws_connect(
            url,
            verify_ssl=False,
            headers=source_header,
            protocols=req_protocols,
            autoclose=False,
            autoping=False,
            max_msg_size=4194304 * 4,
        ) as ws_client:
            # Proxy requests
            await asyncio.wait(
                [
                    asyncio.create_task(_websocket_forward(ws_server, ws_client)),
                    asyncio.create_task(_websocket_forward(ws_client, ws_server)),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )

        return ws_server

    async def _handle_request(
        self, request: web.Request, entry: ConfigEntry, path: str
    ) -> web.Response | web.StreamResponse:
        """Ingress route for request."""
        url = self._create_url(entry, path)
        source_header = _init_header(request)
        source_header[hdrs.AUTHORIZATION] = f"Bearer {entry.runtime_data.token}"

        async with self._session.request(
            request.method,
            url,
            verify_ssl=False,
            headers=source_header,
            params=_upstream_query(request),
            allow_redirects=False,
            data=request.content,
            timeout=ClientTimeout(total=None),
            skip_auto_headers={hdrs.CONTENT_TYPE},
        ) as result:
            headers = _response_header(result)

            if _is_login_path(path) and result.content_type == "application/json":
                return web.Response(
                    headers=headers,
                    status=result.status,
                    content_type=result.content_type,
                    body=_redact_login_body(await result.read()),
                )

            # Simple request
            if (
                hdrs.CONTENT_LENGTH in result.headers
                and int(result.headers.get(hdrs.CONTENT_LENGTH, 0)) < 4194000
            ) or result.status in (204, 304):
                # Return Response
                body = await result.read()
                return web.Response(
                    headers=headers,
                    status=result.status,
                    content_type=result.content_type,
                    body=body,
                )

            # Stream response
            response = web.StreamResponse(status=result.status, headers=headers)
            response.content_type = result.content_type

            try:
                await response.prepare(request)
                async for data in result.content.iter_chunked(4096):
                    await response.write(data)

            except (
                aiohttp.ClientError,
                aiohttp.ClientPayloadError,
                ConnectionResetError,
            ) as err:
                _LOGGER.debug("Stream error %s: %s", path, err)

            return response


# Scrypted authenticates a signed login cookie ahead of the bearer token this
# proxy adds, and sets that cookie with path "/". Forwarded as-is, one login in
# any panel on this Home Assistant origin would override the configured user of
# every Scrypted entry, including one set up with restricted permissions. The
# proxy's own session cookie is Home Assistant's business, not Scrypted's.
UNFORWARDED_COOKIES = frozenset(
    {"login_user_token", "login_user_token_insecure", SESSION_COOKIE}
)


def _strip_login_cookies(cookie_header: str) -> str:
    """Drop Scrypted's login cookies and the proxy session, keeping any others."""
    kept = []
    for part in cookie_header.split(";"):
        cookie = part.strip()
        if cookie and cookie.split("=", 1)[0].strip() not in UNFORWARDED_COOKIES:
            kept.append(cookie)
    return "; ".join(kept)


def _is_login_path(path: str) -> bool:
    """Return whether a proxied path is Scrypted's login endpoint.

    Express matches routes case-insensitively and ignores a trailing slash.
    Empty segments are dropped too, so a doubled slash can't hide it either.
    """
    segments = [s for s in URL("http://h/" + quote(path)).path.lower().split("/") if s]
    return segments == ["login"]


def _redact_login_body(body: bytes) -> bytes:
    """Drop the user's permanent token from a Scrypted login response.

    Scrypted's GET /login returns it to any authenticated caller. Through the
    proxy that caller is a Home Assistant user, who would keep Scrypted
    access with it after losing Home Assistant access. The proxied UI never
    needs it: the proxy authenticates every request itself.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return body
    if isinstance(data, dict) and data.pop("token", None) is not None:
        return json.dumps(data).encode()
    return body


def _upstream_query(request: web.Request) -> list[tuple[str, str]]:
    """Return the query to forward, without Home Assistant's path signature."""
    return [(k, v) for k, v in request.query.items() if k != SIGN_QUERY_PARAM]


def _init_header(request: web.Request) -> CIMultiDict | dict[str, str]:
    """Create initial header."""
    headers = {}

    # filter flags
    for name, value in request.headers.items():
        if name in (
            hdrs.CONTENT_LENGTH,
            hdrs.CONTENT_ENCODING,
            hdrs.TRANSFER_ENCODING,
            hdrs.CONNECTION,
            hdrs.SEC_WEBSOCKET_EXTENSIONS,
            hdrs.SEC_WEBSOCKET_PROTOCOL,
            hdrs.SEC_WEBSOCKET_VERSION,
            hdrs.SEC_WEBSOCKET_KEY,
            hdrs.HOST,
        ):
            continue
        # Home Assistant's own credential: the proxy sets Scrypted's below,
        # and a differently-cased copy would reach Scrypted alongside it.
        if name.lower() == "authorization":
            continue
        # Compared case-insensitively: this must not depend on the parser
        # having canonicalised the header name.
        if name.lower() == "cookie":
            value = _strip_login_cookies(value)
            if not value:
                continue
        headers[name] = value

    # Set X-Forwarded-For
    forward_for = request.headers.get(hdrs.X_FORWARDED_FOR)
    assert request.transport
    if (peername := request.transport.get_extra_info("peername")) is None:
        _LOGGER.error("Can't set forward_for header, missing peername")
        raise HTTPBadRequest()

    connected_ip = ip_address(peername[0])
    if forward_for:
        forward_for = f"{forward_for}, {connected_ip!s}"
    else:
        forward_for = f"{connected_ip!s}"
    headers[hdrs.X_FORWARDED_FOR] = forward_for

    # Set X-Forwarded-Host
    if not (forward_host := request.headers.get(hdrs.X_FORWARDED_HOST)):
        forward_host = request.host
    headers[hdrs.X_FORWARDED_HOST] = forward_host

    # Set X-Forwarded-Proto
    forward_proto = request.headers.get(hdrs.X_FORWARDED_PROTO)
    if not forward_proto:
        forward_proto = request.url.scheme
    headers[hdrs.X_FORWARDED_PROTO] = forward_proto

    return headers


def _response_header(response: aiohttp.ClientResponse) -> dict[str, str]:
    """Create response header."""
    headers = {}

    skip_headers = (
        hdrs.TRANSFER_ENCODING,
        hdrs.CONTENT_LENGTH,
        hdrs.CONTENT_TYPE,
        hdrs.CONTENT_ENCODING,
        "Access-Control-Allow-Origin",
        "Access-Control-Allow-Credentials",
        "Access-Control-Allow-Methods",
        "Access-Control-Allow-Headers",
        "Access-Control-Expose-Headers",
        "Access-Control-Max-Age",
    )

    for name, value in response.headers.items():
        if name in skip_headers:
            continue
        headers[name] = value

    return headers


def _is_websocket(request: web.Request) -> bool:
    """Return True if request is a websocket."""
    headers = request.headers

    if (
        "upgrade" in headers.get(hdrs.CONNECTION, "").lower()
        and headers.get(hdrs.UPGRADE, "").lower() == "websocket"
    ):
        return True
    return False


async def _websocket_forward(ws_from, ws_to):
    """Handle websocket message directly."""
    try:
        async for msg in ws_from:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await ws_to.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                await ws_to.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.PING:
                await ws_to.ping()
            elif msg.type == aiohttp.WSMsgType.PONG:
                await ws_to.pong()
            elif ws_to.closed:
                await ws_to.close(code=ws_to.close_code, message=msg.extra)
    except RuntimeError:
        _LOGGER.debug("Ingress Websocket runtime error")
    except ConnectionResetError:
        _LOGGER.debug("Ingress Websocket Connection Reset")
