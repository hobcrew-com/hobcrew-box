"""Authenticated one-time viewer on the existing Hermes Webapp origin."""

import asyncio
from contextlib import suppress
from html import escape
import json
import logging
from pathlib import Path
import time

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import state

router = APIRouter()
logger = logging.getLogger(__name__)
PUBLIC = "/browser-handoff"
API = "/api/browser-handoff"
ASSETS = Path(__file__).parent / "static"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}
# One Webapp worker serves this origin. SQLite makes admission and revocation
# authoritative even when the tool is running in another process.
_viewers: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

TEXT = {
    "cs": {
        "title": "Přihlášení v prohlížeči bota", "intro": "Po přihlášení předáte ovládání zpět botovi.",
        "open": "Převzít prohlížeč", "back": "Předat ovládání botovi",
        "closing": "Ukončuji přístup…", "closed": "Přístup skončil. Tuto kartu můžete zavřít.",
        "connecting": "Připojuji prohlížeč…", "connected": "Prohlížeč ovládáte vy.",
        "failed": "Přístup se nepodařilo otevřít. Požádejte bota o nový odkaz.",
        "expired": "Odkaz vypršel nebo už byl použit. Požádejte bota o nový odkaz.",
        "paste": "Vložit text do prohlížeče",
    },
    "en": {
        "title": "Sign in to the bot’s browser", "intro": "Hand control back to the bot when you’re done.",
        "open": "Take over browser", "back": "Hand control back",
        "closing": "Ending access…", "closed": "Access ended. You can close this tab.",
        "connecting": "Connecting to the browser…", "connected": "You control the browser.",
        "failed": "Could not open the browser. Ask the bot for a new link.",
        "expired": "This link expired or has already been used. Ask the bot for a new link.",
        "paste": "Paste into browser",
    },
}


def _enabled(app):
    from hermes_cli.web_server_surface import surface

    return bool(state.origin() and getattr(app.state, "auth_required", False)
                and surface(app.state) == "webapp")


def _principal(session):
    if session is None or session.provider == "session-token" or not session.user_id:
        return None
    return state.digest(json.dumps([session.provider, session.issuer, session.org_id, session.user_id]))


def _authorize(request, *, write=False):
    if not _enabled(request.app):
        raise HTTPException(404)
    principal = _principal(getattr(request.state, "session", None))
    if not principal:
        raise HTTPException(401)
    if write and request.headers.get("origin") != state.origin():
        raise HTTPException(403)
    return principal


@router.get(PUBLIC + "/assets/{asset:path}")
async def asset(request: Request, asset: str):
    _authorize(request)
    path = (ASSETS / asset).resolve()
    if not path.is_relative_to(ASSETS) or not path.is_file() or path.suffix not in {".js", ".css", ".txt"}:
        raise HTTPException(404)
    return FileResponse(path, headers=HEADERS)


@router.get(PUBLIC + "/{ident}")
def page(request: Request, ident: str):
    _authorize(request)
    entry = state.lookup(ident)
    active = entry and entry["status"] == "pending" and entry["expires"] > time.time()
    lang = "cs" if request.headers.get("accept-language", "").split(",")[0].lower().startswith("cs") else "en"
    text = TEXT[lang]
    if not active:
        body = f'<p role="status">{text["expired"]}</p>'
    else:
        body = f"""
        <p>{escape(entry["reason"])}</p><p>{text["intro"]}</p>
        <div class="actions">
          <button type="button" id="open" disabled>{text["open"]}</button>
          <button type="button" id="back" hidden>{text["back"]}</button>
          <button type="button" id="paste" hidden>{text["paste"]}</button>
        </div>
        <p id="status" role="status" aria-live="polite"></p>
        <div id="screen" aria-label="{text["title"]}" hidden></div>"""
    attributes = " ".join(f'data-{key}="{escape(text[key], quote=True)}"'
                          for key in ("closing", "closed", "connecting", "connected", "failed"))
    script = f'<script type="module" src="{PUBLIC}/assets/viewer.js"></script>' if active else ""
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{text["title"]} · Hobcrew</title><link rel="stylesheet" href="{PUBLIC}/assets/viewer.css">
{script}</head>
<body><main {attributes}><h1>{text["title"]}</h1>{body}</main></body></html>""",
                        status_code=200 if active else 410, headers=HEADERS)


@router.post(API + "/{ident}/claim")
def claim(request: Request, ident: str):
    principal = _authorize(request, write=True)
    ticket = state.claim(ident, principal)
    if ticket is None:
        raise HTTPException(410)
    return JSONResponse({"ticket": ticket}, headers=HEADERS)


@router.post(API + "/{ident}/complete")
async def complete(request: Request, ident: str):
    principal = _authorize(request, write=True)
    ticket = request.headers.get("x-hobcrew-handoff", "")
    viewer = _viewers.get(ident)
    if viewer is None or not state.hand_back(ident, principal, ticket):
        raise HTTPException(410)
    stop, closed = viewer
    stop.set()
    try:
        await asyncio.wait_for(closed.wait(), 5)
    except asyncio.TimeoutError:
        raise HTTPException(503, "Stream is closing") from None
    result = state.lookup(ident)
    if not result or result["status"] != "completed":
        raise HTTPException(409)
    return JSONResponse({"status": "completed"}, headers=HEADERS)


@router.websocket(API + "/{ident}/stream")
async def stream(ws: WebSocket, ident: str):
    from hermes_cli import browser_credential
    from hermes_cli.dashboard_auth.middleware import peek_session
    from hermes_cli.web_server_chat import _ws_request_is_allowed, _ws_request_view

    if (not _enabled(ws.app) or ws.headers.get("origin") != state.origin()
            or not _ws_request_is_allowed(ws)):
        await ws.close(code=4403)
        return
    generation = browser_credential.generation()
    session = await run_in_threadpool(peek_session, _ws_request_view(ws, ws.app))
    principal = _principal(session)
    protocols = ws.scope.get("subprotocols", ())
    ticket = next((p.removeprefix("hobcrew.") for p in protocols if p.startswith("hobcrew.")), "")
    # Through both the authenticated HTTP claim and the upgrade we enforce
    # the same principal. The admission credential is not in the URL.
    record = state.connect(ident, principal, ticket) if principal and "binary" in protocols else None
    if record is None:
        await ws.close(code=4401)
        return
    await _serve(ws, record, generation, session.expires_at)


async def _serve(ws, record, generation, signed_in_until):
    from hermes_cli import browser_credential, web_session_sockets
    from hermes_cli.web_routers.display import _open_rfb
    from tools.bot_desktop import lease, rfb_filter

    ident = record["id"]
    home = state.profile_home(record["home"])
    viewer_id = f"hobcrew-{ident}"
    stop, closed = asyncio.Event(), asyncio.Event()
    _viewers[ident] = (stop, closed)
    accepted = False
    acquired = False
    writer = relay = None
    pumps = []
    try:
        if home is None or lease.human_holds(str(home)) or not browser_credential.is_current(generation):
            return
        reader, writer, relay = await _open_rfb(home)
        held = lease.acquire(viewer_id, profile_key=str(home), unless_human=True)
        acquired = held.viewer_id == viewer_id
        if not acquired:
            return
        if not state.connection_allowed(state.lookup(ident)):
            return
        await ws.accept(subprotocol="binary")
        accepted = True
        web_session_sockets.track(ws, generation)
        gate = rfb_filter.RfbClientFilter(lambda: not stop.is_set() and
                                           lease.viewer_may_send_input(viewer_id, profile_key=str(home)))

        async def from_browser():
            while not stop.is_set():
                data = await ws.receive_bytes()
                if stop.is_set():
                    return
                allowed = gate.feed(data)
                if allowed:
                    writer.write(allowed)
                    await writer.drain()

        async def from_screen():
            while not stop.is_set():
                data = await reader.read(64 * 1024)
                if (not data or stop.is_set()
                        or not lease.viewer_may_send_input(viewer_id, profile_key=str(home))):
                    return
                await ws.send_bytes(data)

        async def watch():
            while not stop.is_set():
                if (time.time() >= signed_in_until or not browser_credential.is_current(generation)
                        or not state.connection_allowed(state.lookup(ident))
                        or not lease.viewer_may_send_input(viewer_id, profile_key=str(home))):
                    return
                await asyncio.sleep(0.25)

        pumps = [asyncio.create_task(pump()) for pump in (from_browser, from_screen, watch, stop.wait)]
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (OSError, RuntimeError, ValueError, WebSocketDisconnect) as exc:
        logger.debug("Hobcrew browser stream closed: %s", type(exc).__name__)
    finally:
        with CancelScope(shield=True):
            stop.set()
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), 0.5)
                except (OSError, asyncio.TimeoutError):
                    writer.transport.abort()
            if relay is not None:
                with suppress(ProcessLookupError):
                    relay.kill()
            try:
                with suppress(OSError, RuntimeError, WebSocketDisconnect):
                    await asyncio.wait_for(ws.close(code=1000 if accepted else 4403), 2)
            finally:
                try:
                    if acquired:
                        lease.release(viewer_id, profile_key=str(home))
                    state.finish(ident)
                finally:
                    _viewers.pop(ident, None)
                    closed.set()
