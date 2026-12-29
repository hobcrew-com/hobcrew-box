"""Authenticated one-time viewer on the existing Hermes Webapp origin."""

import asyncio
from contextlib import suppress
from html import escape
import json
import logging
from pathlib import Path
import subprocess
import time

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import authorization, mcp, mcp_result, read_markers, state
from .manual_browser import CLOSE_TIMEOUT, START_TIMEOUT, ManualBrowser

router = APIRouter()
logger = logging.getLogger(__name__)
PUBLIC = "/browser-handoff"
API = "/api/browser-handoff"
ASSETS = Path(__file__).resolve().parent / "static"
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
        "title": "Prohlížeč bota", "intro": "Prohlížeč se znovu otevře pro ruční přihlášení. Až budete hotovi, vraťte ovládání botovi.",
        "reason": "Pokyn od bota",
        "open": "Převzít prohlížeč", "back": "Vrátit ovládání",
        "closing": "Předáváme ovládání…", "closed": "Ovládání má zpět bot. Tuto kartu můžete zavřít.",
        "connecting": "Připojujeme prohlížeč…", "connected": "Prohlížeč ovládáte vy",
        "unavailable": "Prohlížeč se nepodařilo připojit. Požádejte bota v chatu o nový odkaz.",
        "failed": "Spojení s prohlížečem skončilo. Požádejte bota v chatu o nový odkaz.",
        "return_failed": "Předání se nepodařilo potvrdit. V chatu ověřte, zda bot může pokračovat.",
        "expired_title": "Odkaz už není aktivní",
        "expired": "Odkaz vypršel nebo byl použit. Požádejte bota v chatu o nový.",
        "paste": "Vložit text", "pasted": "Text vložen. Prohlížeč ovládáte vy.",
        "paste_failed": "Schránku se nepodařilo otevřít. Text můžete napsat přímo do prohlížeče.",
        "expand": "Celá obrazovka", "collapse": "Zmenšit zobrazení",
    },
    "en": {
        "title": "Bot’s browser", "intro": "The browser will reopen for manual sign-in. When you’re done, return control to the bot.",
        "reason": "The bot’s request",
        "open": "Take over browser", "back": "Return control",
        "closing": "Returning control…", "closed": "The bot has control again. You can close this tab.",
        "connecting": "Connecting to the browser…", "connected": "You control the browser",
        "unavailable": "Couldn’t connect to the browser. Ask the bot in chat for a new link.",
        "failed": "The browser connection ended. Ask the bot in chat for a new link.",
        "return_failed": "Couldn’t confirm the handoff. Check in chat whether the bot can continue.",
        "expired_title": "This link is no longer active",
        "expired": "The link expired or was already used. Ask the bot in chat for a new one.",
        "paste": "Paste text", "pasted": "Text pasted. You control the browser.",
        "paste_failed": "Couldn’t read the clipboard. You can type directly into the browser.",
        "expand": "Full screen", "collapse": "Exit full screen",
    },
}

# Regular glyphs from @phosphor-icons/react 2.1.10, embedded for the standalone viewer.
# MIT License
#
# Copyright (c) 2020 Phosphor Icons
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
ICONS = {
    "open": "M216,40H40A16,16,0,0,0,24,56V200a16,16,0,0,0,16,16H216a16,16,0,0,0,16-16V56A16,16,0,0,0,216,40Zm0,16V88H40V56Zm0,144H40V104H216v96Z",
    "back": "M232,200a8,8,0,0,1-16,0,88.1,88.1,0,0,0-88-88H51.31l34.35,34.34a8,8,0,0,1-11.32,11.32l-48-48a8,8,0,0,1,0-11.32l48-48A8,8,0,0,1,85.66,61.66L51.31,96H128A104.11,104.11,0,0,1,232,200Z",
    "paste": "M168,152a8,8,0,0,1-8,8H96a8,8,0,0,1,0-16h64A8,8,0,0,1,168,152Zm-8-40H96a8,8,0,0,0,0,16h64a8,8,0,0,0,0-16Zm56-64V216a16,16,0,0,1-16,16H56a16,16,0,0,1-16-16V48A16,16,0,0,1,56,32H92.26a47.92,47.92,0,0,1,71.48,0H200A16,16,0,0,1,216,48ZM96,64h64a32,32,0,0,0-64,0ZM200,48H173.25A47.93,47.93,0,0,1,176,64v8a8,8,0,0,1-8,8H88a8,8,0,0,1-8-8V64a47.93,47.93,0,0,1,2.75-16H56V216H200Z",
    "expand": "M216,48V88a8,8,0,0,1-16,0V56H168a8,8,0,0,1,0-16h40A8,8,0,0,1,216,48ZM88,200H56V168a8,8,0,0,0-16,0v40a8,8,0,0,0,8,8H88a8,8,0,0,0,0-16Zm120-40a8,8,0,0,0-8,8v32H168a8,8,0,0,0,0,16h40a8,8,0,0,0,8-8V168A8,8,0,0,0,208,160ZM88,40H48a8,8,0,0,0-8,8V88a8,8,0,0,0,16,0V56H88a8,8,0,0,0,0-16Z",
    "collapse": "M152,96V48a8,8,0,0,1,16,0V88h40a8,8,0,0,1,0,16H160A8,8,0,0,1,152,96ZM96,152H48a8,8,0,0,0,0,16H88v40a8,8,0,0,0,16,0V160A8,8,0,0,0,96,152Zm112,0H160a8,8,0,0,0-8,8v48a8,8,0,0,0,16,0V168h40a8,8,0,0,0,0-16ZM96,40a8,8,0,0,0-8,8V88H48a8,8,0,0,0,0,16H96a8,8,0,0,0,8-8V48A8,8,0,0,0,96,40Z",
}


def _icon(action):
    return (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 256 256" fill="currentColor">'
        f'<path d="{ICONS[action]}"/></svg>'
    )


def _button_label(text, action):
    return f'{_icon(action)}<span>{text[action]}</span>'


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


@router.post("/api/hobcrew/read-markers")
def sync_reads(request: Request, body: read_markers.ReadMarkers):
    principal = _authorize(request, write=True)
    markers = read_markers.exchange(principal, body.markers)
    return JSONResponse({"markers": markers}, headers={"Cache-Control": "no-store"})


@router.get(mcp_result.CSS)
def mcp_stylesheet():
    return FileResponse(ASSETS / "mcp-result.css", media_type="text/css",
                        headers={"X-Content-Type-Options": "nosniff"})


@router.get(PUBLIC + "/assets/{asset:path}")
async def asset(request: Request, asset: str):
    _authorize(request)
    path = (ASSETS / asset).resolve()
    if not path.is_relative_to(ASSETS) or not path.is_file() or path.suffix not in {".js", ".css", ".txt"}:
        raise HTTPException(404)
    return FileResponse(path, headers=HEADERS)


@router.get(PUBLIC + "/{ident}")
def page(request: Request, ident: str):
    principal = _authorize(request)
    entry = state.lookup(ident)
    active = entry and entry["status"] == "pending" and entry["expires"] > time.time()
    lang = "cs" if request.headers.get("accept-language", "").split(",")[0].lower().startswith("cs") else "en"
    text = TEXT[lang]
    if not entry and (link := mcp.lookup(ident)):
        return mcp.page(link, lang, HEADERS)
    if not entry and (link := authorization.lookup(ident)):
        if link["status"] != "pending":
            return authorization.result(link, lang, HEADERS)
        return authorization.page(link, principal, lang, HEADERS)
    heading = text["title"] if active else text["expired_title"]
    if active:
        body = f"""
        <section id="entry" aria-labelledby="heading">
          <div class="entry-icon">{_icon("open")}</div>
          <h1 id="heading">{heading}</h1>
          <div class="request">
            <p class="request-label">{text["reason"]}</p>
            <p class="request-text">{escape(entry["reason"])}</p>
          </div>
          <button type="button" id="open" class="primary" disabled>{_button_label(text, "open")}</button>
          <p class="intro">{text["intro"]}</p>
        </section>
        <div id="viewer" hidden>
          <div class="toolbar">
            <p id="status" role="status" aria-live="polite" tabindex="-1" hidden></p>
            <div class="actions" hidden>
              <button type="button" id="paste" hidden>{_button_label(text, "paste")}</button>
              <button type="button" id="fullscreen" aria-controls="screen">
                <span id="expand" class="button-label">{_button_label(text, "expand")}</span>
                <span id="collapse" class="button-label" hidden>{_button_label(text, "collapse")}</span>
              </button>
              <button type="button" id="back" class="primary">{_button_label(text, "back")}</button>
            </div>
          </div>
          <div id="screen" aria-label="{text["title"]}" hidden></div>
        </div>
        """
    else:
        body = f"""
        <section id="entry" aria-labelledby="heading">
          <div class="entry-icon">{_icon("open")}</div>
          <h1 id="heading">{heading}</h1>
          <p class="intro">{text["expired"]}</p>
        </section>"""
    attributes = " ".join(f'data-{key}="{escape(text[key], quote=True)}"'
                          for key in ("closing", "closed", "connecting", "connected", "unavailable",
                                      "failed", "return_failed", "pasted", "paste_failed"))
    script = f'<script type="module" src="{PUBLIC}/assets/viewer.js"></script>' if active else ""
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{heading} | HobCrew</title><link rel="stylesheet" href="{PUBLIC}/assets/viewer.css">
{script}</head>
<body><main {attributes}><header class="brand">HobCrew</header>{body}</main></body></html>""",
                        status_code=200 if active else 410, headers=HEADERS)


@router.post(API + "/{ident}/authorize")
async def authorize_account(request: Request, ident: str):
    principal = _authorize(request, write=True)
    if request.headers.get("content-type", "").split(";")[0] != "text/plain":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413)
        body.extend(chunk)
    await run_in_threadpool(authorization.finish, ident, principal, body)
    return JSONResponse({"status": "completed"}, headers=HEADERS)


@router.post(API + "/{ident}/mcp")
async def start_mcp(request: Request, ident: str):
    _authorize(request, write=True)
    return await mcp.begin(request, ident, HEADERS)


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
        await asyncio.wait_for(closed.wait(), CLOSE_TIMEOUT + START_TIMEOUT + 5)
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
    from bots.desktop import lease, rfb_filter

    ident = record["id"]
    home = state.profile_home(record["home"])
    viewer_id = f"hobcrew-{ident}"
    stop, closed = asyncio.Event(), asyncio.Event()
    _viewers[ident] = (stop, closed)
    accepted = False
    acquired = False
    manual = None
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
        manual = ManualBrowser(home)
        await run_in_threadpool(manual.start)
        if (time.time() >= signed_in_until or not browser_credential.is_current(generation)
                or not state.connection_allowed(state.lookup(ident))
                or not lease.viewer_may_send_input(viewer_id, profile_key=str(home))):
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
                    restored = True
                    if manual is not None:
                        try:
                            await run_in_threadpool(manual.close)
                        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                            restored = False
                            logger.warning("Could not restore the bot browser: %s", type(exc).__name__)
                    if acquired:
                        lease.release(viewer_id, profile_key=str(home), epoch=held.epoch)
                    state.finish(ident, success=restored)
                finally:
                    _viewers.pop(ident, None)
                    closed.set()
