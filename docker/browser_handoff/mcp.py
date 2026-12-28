"""One-time links to the Webapp's existing MCP OAuth flow."""

from html import escape
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import state


def _https_host(url):
    if not isinstance(url, str) or "\\" in url or any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and parts.username is None and not parts.fragment:
            return parts.hostname
    except ValueError:
        pass
    return None


def _server_host(name):
    from hermes_cli.mcp_config import _get_mcp_servers

    cfg = _get_mcp_servers().get(name)
    if not isinstance(cfg, dict) or cfg.get("enabled") is False:
        return None
    if cfg.get("auth") != "oauth" and (cfg.get("auth") or cfg.get("headers")):
        return None
    oauth = cfg.get("oauth") or {}
    if oauth.get("flow", "browser") != "browser" or (oauth.get("client_id") and oauth.get("redirect_port")):
        return None
    return _https_host(cfg.get("url"))


def issue(home, name):
    if not home or not state.origin() or not isinstance(name, str) or not name.strip():
        return None
    host = _server_host(name)
    if not host:
        return None
    ident = secrets.token_hex(16)
    with state.transaction() as db:
        db.execute("DELETE FROM mcp_links WHERE expires <= ? OR (home = ? AND server = ?)",
                   (time.time(), str(home), name))
        db.execute("INSERT INTO mcp_links VALUES (?, ?, ?, ?, ?)",
                   (ident, str(home), name, host, time.time() + state.LINK_TTL))
    return f"{state.public_origin()}/browser-handoff/{ident}"


def lookup(ident, *, consume=False):
    if not state.ID_PATTERN.fullmatch(ident):
        return None
    with state.transaction() as db:
        row = db.execute("SELECT * FROM mcp_links WHERE id = ? AND expires > ?",
                         (ident, time.time())).fetchone()
        if row and consume:
            db.execute("DELETE FROM mcp_links WHERE id = ?", (ident,))
        return row


def page(link, lang, headers):
    if lang == "cs":
        title, action = "Připojit účet", "Pokračovat k přihlášení"
        note = "Pokračujte, jen pokud jste o připojení této služby požádali v chatu."
        error = "Přihlášení se nepodařilo spustit. Požádejte v chatu o nový odkaz."
    else:
        title, action = "Connect account", "Continue to sign in"
        note = "Continue only if you asked to connect this service in the chat."
        error = "Could not start sign-in. Ask for a new link in the chat."
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title} | HobCrew</title><link rel="stylesheet" href="/browser-handoff/assets/viewer.css">
<script defer src="/browser-handoff/assets/mcp.js"></script></head>
<body><main><header class="brand">HobCrew</header><section id="entry">
<h1>{title}</h1><div class="request"><p class="request-label">{escape(link['server'])}</p>
<p class="request-text">{escape(link['host'])}</p></div>
<p class="intro">{note}</p><button class="primary" type="button" data-id="{link['id']}">{action}</button>
<p role="alert" hidden>{error}</p></section></main></body></html>""", headers=headers)


def _profile(link):
    from hermes_cli.web_server_profiles import _config_profile_scope
    from hermes_constants import get_hermes_home, get_process_hermes_home

    home = Path(link["home"])
    profile = None if home == get_process_hermes_home().resolve() else home.name
    with _config_profile_scope(profile):
        if (state.profile_home(get_hermes_home()) != home
                or _server_host(link["server"]) != link["host"]):
            raise HTTPException(410)
    return profile


async def begin(request, ident, headers):
    import asyncio
    from hermes_cli.web_routers.mcp import auth_mcp_server

    link = lookup(ident, consume=True)
    if not link:
        raise HTTPException(410)
    profile = await asyncio.to_thread(_profile, link)
    flow = await auth_mcp_server(link["server"], request, profile)
    url = flow.get("authorization_url")
    if flow["status"] != "authorization_required" or not _https_host(url):
        raise HTTPException(502)
    return JSONResponse({"url": url}, headers=headers)
