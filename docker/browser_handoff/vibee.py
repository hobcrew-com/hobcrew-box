"""Profile-scoped Vibee OAuth for the Hob's chat."""

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import state, vibee_ui

router = APIRouter()
logger = logging.getLogger(__name__)
API = "/api/hobcrew/vibee"
RETURN_STATUS = API + "/return-status"
PAGE = "/browser-handoff/vibee-connect"
CALLBACK = "/api/mcp/oauth/callback/hobcrew-vibee"
RETURN = CALLBACK + "/return"
SIGN_IN = CALLBACK + "/sign-in"
ASSETS = CALLBACK + "/assets"
ASSET_FILES = {
    "connect.css": "text/css",
    "sign-in.js": "text/javascript",
    "check-connection.js": "text/javascript",
    "hobs.png": "image/png",
}
SERVER = "vibee"
CLIENT_NAME = "HobCrew"
MCP_URL = "https://vibee.one/mcp"
ISSUER = "https://vibee.one"
AUTHORITY = ISSUER + "/oauth/authorize"
MAX_AGE = 360
SAFE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
}


@dataclass
class Connection:
    owner: str
    flow: object
    started: float
    returned_state: str | None = None

    @property
    def returned(self):
        return self.returned_state is not None and self.returned_state == self.flow.expected_state


_pending: dict[str, Connection] = {}
_lock = threading.Lock()


def _settings():
    profile = os.environ.get("HOBCREW_VIBEE_PROFILE", "")
    table = os.environ.get("HOBCREW_VIBEE_TABLE", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_]{0,127}", table
    ) or not state.origin():
        raise HTTPException(404)
    return profile, table


async def advertise(request, call_next):
    """Advertise the optional card with the app's normal profile list."""
    response = await call_next(request)
    if request.url.path == PAGE and response.status_code in (302, 303):
        target = urlsplit(response.headers.get("location", ""))
        if not target.netloc and target.path == "/login":
            try:
                _settings()
            except HTTPException:
                return response
            response.headers["location"] = SIGN_IN
            response.headers["Cache-Control"] = "no-store"
    advertised_on = {("GET", "/api/profiles"), ("POST", "/api/auth/ws-ticket")}
    if (request.method, request.url.path) not in advertised_on or response.status_code != 200:
        return response
    from .routes import _authorize

    try:
        profile, _ = _settings()
        _authorize(request)
    except HTTPException:
        return response
    response.headers["X-HobCrew-Vibee-Profile"] = profile
    response.headers["Cache-Control"] = "no-store"
    return response


def _access(request, profile, *, write=False):
    from .routes import _authorize

    configured, table = _settings()
    owner = _authorize(request)
    if write and request.headers.get("origin") not in {state.origin(), state.public_origin()}:
        raise HTTPException(403)
    if profile != configured:
        raise HTTPException(404)
    root = Path(os.environ.get("HOBCREW_HANDOFF_HOME", "/opt/data")).resolve()
    home = root / "profiles" / profile
    if home.resolve() != home or not (home / "config.yaml").is_file():
        raise HTTPException(404)
    return owner, home, table


def _current(profile):
    connection = _pending.get(profile)
    if connection and time.monotonic() - connection.started >= MAX_AGE:
        connection.flow.mark_error("Sign-in expired", cancelled=True)
        if connection.flow.worker_done:
            _pending.pop(profile)
            return None
    return connection


def _oauth_config():
    return {
        "url": MCP_URL,
        "auth": "oauth",
        "oauth": {"redirect_uri": state.public_origin() + CALLBACK, "client_name": CLIENT_NAME},
    }


def _new_flow(home):
    try:
        from tools.mcp.dashboard_oauth import DashboardOAuthFlow
    except ModuleNotFoundError as exc:
        if exc.name not in {"tools.mcp", "tools.mcp.dashboard_oauth"}:
            raise
        from tools.mcp_dashboard_oauth import DashboardOAuthFlow

    return DashboardOAuthFlow(
        flow_id=secrets.token_urlsafe(24),
        server_name=SERVER,
        hermes_home=str(home),
        redirect_uri=state.public_origin() + CALLBACK,
        reconnect_live=False,
    )


def _run_flow(flow, config):
    from hermes_cli.web_server_mcp import _run_dashboard_mcp_oauth

    _run_dashboard_mcp_oauth(flow, config)


def _check_config(profile):
    from hermes_cli.mcp_config import _get_mcp_servers
    from hermes_cli.web_server_profiles import _config_profile_scope
    from tui_gateway.mcp_rpc_helpers import server_configs_with_sources

    with _config_profile_scope(profile):
        servers, plugins = server_configs_with_sources(_get_mcp_servers())
    current = servers.get(SERVER)
    expected = _oauth_config()
    # Existing grants still use the originally registered client until the next consent.
    legacy = {**expected, "oauth": {"redirect_uri": expected["oauth"]["redirect_uri"]}}
    if plugins.get(SERVER) or (current and current not in (expected, legacy)):
        raise HTTPException(409)
    return current is not None


def _read_succeeded(result):
    from tools.mcp_tool_common import mcp_field

    if mcp_field(result, "is_error", "isError", False):
        return False
    data = mcp_field(result, "structured_content", "structuredContent")
    if data is None and len(result.content) == 1 and result.content[0].type == "text":
        try:
            data = json.loads(result.content[0].text)
        except ValueError:
            return False
    if isinstance(data, dict):
        data = data.get("rows", data.get("result"))
    return isinstance(data, list)


def _auth_rejected(exc):
    if isinstance(exc, BaseExceptionGroup):
        return any(_auth_rejected(inner) for inner in exc.exceptions)
    from tools.mcp_oauth import OAuthNonInteractiveError

    return isinstance(exc, OAuthNonInteractiveError) or getattr(
        getattr(exc, "response", None), "status_code", None
    ) in (401, 403)


async def _verify_archive(home, table):
    """Use the profile's stored credentials for a read-only check."""
    import anyio
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from tools.mcp_oauth import HermesTokenStorage, suppress_interactive_oauth
    from tools.mcp_oauth_manager import get_manager
    from tools.mcp_tool import sdk_httpx

    if not await HermesTokenStorage(SERVER, hermes_home=home).get_tokens():
        return "connect"
    context = set_hermes_home_override(str(home))
    try:
        with suppress_interactive_oauth(), anyio.fail_after(12):
            auth = get_manager().get_or_build_provider(SERVER, MCP_URL, _oauth_config()["oauth"])
            if auth is None:
                return "unavailable"
            async with sdk_httpx().AsyncClient(auth=auth, follow_redirects=False, timeout=10) as client:
                async with streamable_http_client(MCP_URL, http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool(
                            "query", {
                                "table": table, "select": ["id"], "limit": 1,
                                "cursor": True, "order": [{"column": "id", "dir": "asc"}],
                            },
                        )
                        return "connected" if _read_succeeded(result) else "access_required"
    except Exception as exc:
        # Remote errors can contain private URLs or response data.
        logger.info("Vibee read check failed (%s)", type(exc).__name__)
        return "retry" if _auth_rejected(exc) else "unavailable"
    finally:
        reset_hermes_home_override(context)


def _response(status, **extra):
    return JSONResponse({"status": status, **extra}, headers=SAFE_HEADERS)


async def _connection_status(request, profile):
    owner, home, table = _access(request, profile)
    with _lock:
        current = _current(profile)
        if current:
            snapshot = current.flow.snapshot()
            if not current.flow.worker_done:
                if current.owner != owner:
                    return "busy"
                return "verifying" if current.returned else "pending"
            if current.owner == owner and snapshot["status"] == "error":
                return "retry"
    if not await asyncio.to_thread(_check_config, profile):
        return "connect"
    return await _verify_archive(home, table)


async def _begin_connection(request, profile):
    owner, home, table = _access(request, profile, write=True)
    configured = await asyncio.to_thread(_check_config, profile)
    if configured:
        status = await _verify_archive(home, table)
        if status in ("connected", "unavailable"):
            return {"status": status}
    with _lock:
        current = _current(profile)
        if current and not current.flow.worker_done:
            if current.owner != owner:
                return {"status": "busy"}
            if current.returned:
                return {"status": "verifying"}
            flow = current.flow
        else:
            flow = _new_flow(home)
            _pending[profile] = Connection(owner, flow, time.monotonic())
            threading.Thread(target=_run_flow, args=(flow, _oauth_config()), daemon=True).start()
    try:
        await flow.wait_for_authorization_url(timeout=25)
    except Exception:
        snapshot = flow.snapshot()
        status = await _verify_archive(home, table) if snapshot["status"] == "approved" else "retry"
        return {"status": status}
    snapshot = flow.snapshot()
    url = snapshot["authorization_url"]
    if snapshot["status"] != "authorization_required" or not url:
        return {"status": "pending"}
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}{parts.path}" != AUTHORITY or parts.fragment:
        flow.mark_error("Unexpected authorization address", cancelled=True)
        return {"status": "retry"}
    return {"status": "pending", "authorization_url": url}


@router.get(API)
async def connection_status(request: Request, profile: str):
    return _response(await _connection_status(request, profile))


@router.get(RETURN_STATUS)
async def return_status(request: Request):
    profile, _ = _settings()
    return _response(await _connection_status(request, profile))


@router.post(API)
async def connect(request: Request, profile: str):
    return JSONResponse(await _begin_connection(request, profile), headers=SAFE_HEADERS)


def _page(request, status):
    policy = SAFE_HEADERS["Content-Security-Policy"] + "; style-src 'self'; img-src 'self'"
    if status == "sign_in":
        policy += "; script-src 'self'; connect-src 'self'; form-action 'self'"
    elif status == "return":
        policy += "; script-src 'self'; connect-src 'self'"
    else:
        policy += "; form-action 'self' https://vibee.one"
    return vibee_ui.page(request, status, path=PAGE, assets=ASSETS, return_status=RETURN_STATUS, headers={
        **SAFE_HEADERS,
        "Referrer-Policy": "no-referrer" if status == "return" else "same-origin",
        "Content-Security-Policy": policy,
    })


@router.get(ASSETS + "/{name}")
async def asset(name: str):
    _settings()
    if name not in ASSET_FILES:
        raise HTTPException(404)
    return FileResponse(
        Path(__file__).parent / "static" / "vibee" / name,
        media_type=ASSET_FILES[name],
        headers={**SAFE_HEADERS, "Cache-Control": "public, max-age=300"},
    )


@router.get(SIGN_IN)
async def sign_in(request: Request):
    from hermes_cli.dashboard_auth.login_page import render_login_html
    from hermes_cli.dashboard_auth.routes import api_auth_providers

    _settings()
    discovery = await api_auth_providers(request)
    providers = discovery.get("providers", []) if isinstance(discovery, dict) else []
    if len(providers) == 1 and providers[0]["name"] == "basic" and providers[0]["supports_password"]:
        return _page(request, "sign_in")
    return HTMLResponse(
        render_login_html(next_path=PAGE),
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get(PAGE)
async def connection_page(request: Request):
    profile, _ = _settings()
    return _page(request, await _connection_status(request, profile))


@router.post(PAGE)
async def begin_from_browser(request: Request):
    profile, _ = _settings()
    result = await _begin_connection(request, profile)
    return RedirectResponse(result.get("authorization_url", PAGE), status_code=303, headers=SAFE_HEADERS)


@router.delete(API)
async def cancel(request: Request, profile: str):
    owner, _, _ = _access(request, profile, write=True)
    with _lock:
        current = _current(profile)
        if current and current.owner == owner and not current.flow.worker_done:
            if current.returned:
                return _response("verifying")
            current.flow.mark_error("Cancelled by user", cancelled=True)
    return _response("retry")


@router.get(CALLBACK)
async def callback(code: str = "", state: str = "", iss: str = "", error: str = ""):
    profile, _ = _settings()
    with _lock:
        current = _current(profile)
        if not current or current.flow.snapshot()["status"] != "authorization_required":
            raise HTTPException(410, headers=SAFE_HEADERS)
        if iss != ISSUER or bool(code) == bool(error) or not state.isascii():
            raise HTTPException(400, headers=SAFE_HEADERS)
        try:
            current.flow.deliver_callback(code=code, state=state, iss=iss, error=error or None)
            current.returned_state = state
        except ValueError:
            raise HTTPException(400, headers=SAFE_HEADERS) from None
    return RedirectResponse(RETURN, status_code=303, headers=SAFE_HEADERS)


@router.get(RETURN)
async def return_page(request: Request):
    _settings()
    return _page(request, "return")
