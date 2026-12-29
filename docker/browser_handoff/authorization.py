"""One-time PKCE renewal for installed applications. No callback enters a chat."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
import httpx

from . import state

# Only image or administrator-owned definitions decide where credentials may be sent.
# Each adapter uses an installed-client file and an authorized-user token.
PROVIDERS = {
    "google": {
        "label": "Google Workspace",
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "redirect": "http://localhost:1",
        "options": {"access_type": "offline", "prompt": "consent"},
    },
}


def _providers(path):
    providers = dict(PROVIDERS)
    try:
        extra = json.loads(path.read_bytes())
        if not isinstance(extra, dict):
            return providers
        for key, spec in extra.items():
            if key in providers or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", key):
                continue
            if not isinstance(spec, dict) or not isinstance(spec.get("label"), str):
                continue
            endpoints = [urlsplit(spec[field]) for field in ("authorize", "token")]
            if any(u.scheme != "https" or not u.hostname or u.username is not None
                   or u.query or u.fragment for u in endpoints):
                continue
            if not re.fullmatch(r"http://(?:localhost|127[.]0[.]0[.]1):[0-9]{1,5}(?:/[a-zA-Z0-9_/-]*)?",
                                spec["redirect"]):
                continue
            providers[key] = {**spec, "options": {}}
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return providers


PROVIDERS = _providers(Path("/etc/hermes/apps/oauth-providers.json"))

# The Webapp has one worker. A restart invalidates previously rendered forms.
_flows = {}
_lock = threading.Lock()


def _config(home, provider, folder):
    if not home or provider not in PROVIDERS or state.profile_home(home) != Path(home):
        raise ValueError
    home = Path(home)
    if folder != "." and not re.fullmatch(r"shared/[\w-]+(?:/[\w-]+)*", folder):
        raise ValueError
    directory = home / folder
    if str(directory.relative_to(home)) != folder:
        raise ValueError
    if directory.resolve() != directory:
        raise ValueError
    client = directory / f"{provider}_client_secret.json"
    token = directory / f"{provider}_token.json"
    if any(p.is_symlink() or not p.is_file() for p in (client, token)):
        raise ValueError
    app = json.loads(client.read_bytes())["installed"]
    previous = json.loads(token.read_bytes())
    spec = PROVIDERS[provider]
    if (not isinstance(app, dict) or not isinstance(previous, dict)
            or app["token_uri"] != spec["token"] or previous["client_id"] != app["client_id"]
            or not isinstance(app["client_id"], str) or not app["client_id"]
            or not isinstance(app.get("client_secret", ""), str)
            or not isinstance(previous["scopes"], list) or not previous["scopes"]
            or not all(isinstance(s, str) and re.fullmatch(r'[!#-\[\]-~]+', s) for s in previous["scopes"])):
        raise ValueError
    # Invalidate outstanding forms if the client, grant or trusted endpoints change.
    fingerprint = state.digest(json.dumps([spec, app, previous], sort_keys=True))
    return spec, app, previous["scopes"], token, fingerprint


def _links(db):
    db.execute("""CREATE TABLE IF NOT EXISTS authorization_links (
        id TEXT PRIMARY KEY, home TEXT, provider TEXT, folder TEXT, fingerprint TEXT,
        expires REAL, status TEXT, UNIQUE(home, provider, folder))""")
    db.execute("DELETE FROM authorization_links WHERE expires <= ?", (time.time(),))


def issue(home, provider, folder):
    if not state.origin() or not isinstance(provider, str) or not isinstance(folder, str):
        return None
    try:
        *_, fingerprint = _config(home, provider, folder)
    except (ValueError, KeyError, TypeError, OSError):
        return None
    with state.transaction() as db:
        _links(db)
        row = db.execute("""SELECT * FROM authorization_links WHERE home=? AND provider=?
                          AND folder=?""", (str(home), provider, folder)).fetchone()
        if row and row["status"] == "processing":
            return None
        if row and row["status"] == "pending" and row["fingerprint"] == fingerprint:
            ident = row["id"]
        else:
            ident = secrets.token_hex(16)
            db.execute("INSERT OR REPLACE INTO authorization_links VALUES (?,?,?,?,?,?,'pending')",
                       (ident, str(home), provider, folder, fingerprint, time.time() + state.LINK_TTL))
    return f"{state.public_origin()}/browser-handoff/{ident}"


def lookup(ident):
    if not state.ID_PATTERN.fullmatch(ident):
        return None
    with state.transaction() as db:
        _links(db)
        return db.execute("SELECT * FROM authorization_links WHERE id=?", (ident,)).fetchone()


def cancel(ident):
    with state.transaction() as db:
        db.execute("DELETE FROM authorization_links WHERE id=? AND status='pending'", (ident,))


def _current(row):
    try:
        config = _config(row["home"], row["provider"], row["folder"])
        if config[-1] == row["fingerprint"]:
            return config
    except (ValueError, KeyError, TypeError, OSError):
        pass
    raise HTTPException(410)


def start(row, principal):
    spec, app, scopes, _, _ = _current(row)
    with _lock:
        for key in list(_flows):
            if _flows[key][0] <= time.time():
                del _flows[key]
        _, owner, nonce, verifier = _flows.setdefault(
            row["id"], (row["expires"], principal, secrets.token_urlsafe(32), secrets.token_urlsafe(64)))
        if principal != owner:
            raise HTTPException(403)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return spec["authorize"] + "?" + urlencode({
        **spec["options"], "response_type": "code", "client_id": app["client_id"],
        "redirect_uri": spec["redirect"], "scope": " ".join(scopes), "state": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })


def _callback(raw, spec, nonce):
    try:
        url = urlsplit(raw.decode("ascii").strip())
        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=40)
        expected = urlsplit(spec["redirect"])
        if (url._replace(path=url.path or "/", query="") == expected._replace(path=expected.path or "/")
                and args.get("state") == [nonce]):
            if args.get("error") == ["access_denied"] and "code" not in args:
                return None
            if "error" not in args and len(args.get("code", [])) == 1 and args["code"][0]:
                return args["code"][0]
    except ValueError:
        pass
    raise HTTPException(400)


def _exchange(spec, app, scopes, code, verifier):
    with httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client:
        response = client.post(spec["token"], data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": spec["redirect"], "client_id": app["client_id"],
            "client_secret": app.get("client_secret", ""),
        })
        response.raise_for_status()
        result = response.json()
    if (not isinstance(result, dict) or not all(isinstance(result[key], str) and result[key]
                                                   for key in ("access_token", "refresh_token"))
            or int(result["expires_in"]) <= 0):
        raise ValueError
    expiry = datetime.now(timezone.utc) + timedelta(seconds=int(result["expires_in"]))
    granted = result["scope"].split() if "scope" in result else scopes
    if not granted or not set(granted).issubset(scopes):
        raise ValueError
    return {"type": "authorized_user", "token": result["access_token"],
            "refresh_token": result["refresh_token"], "token_uri": spec["token"],
            "client_id": app["client_id"], "client_secret": app.get("client_secret", ""),
            "scopes": granted, "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}


def finish(ident, principal, raw):
    row = lookup(ident)
    if not row or row["status"] != "pending":
        raise HTTPException(410)
    spec, app, scopes, token, _ = _current(row)
    with _lock:
        flow = _flows.get(ident)
        if not flow or flow[0] <= time.time():
            raise HTTPException(410)
        if principal != flow[1]:
            raise HTTPException(403)
        code = _callback(raw, spec, flow[2])
        del _flows[ident]
    with state.transaction() as db:
        if not db.execute("""UPDATE authorization_links SET status='processing'
            WHERE id=? AND status='pending' AND expires>?""", (ident, time.time())).rowcount:
            raise HTTPException(410)
    status = "failed"
    try:
        if code is None:
            status = "cancelled"
            raise HTTPException(409)
        payload = _exchange(spec, app, scopes, code, flow[3])
        _current(row)
        if row["expires"] <= time.time():
            raise HTTPException(410)
        with tempfile.NamedTemporaryFile(dir=token.parent, delete=False) as tmp:
            try:
                tmp.write(json.dumps(payload).encode())
                tmp.flush()
                os.replace(tmp.name, token)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        status = "completed"
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise HTTPException(502) from None
    finally:
        with state.transaction() as db:
            db.execute("UPDATE authorization_links SET status=? WHERE id=?", (status, ident))


def result(row, lang, headers):
    cs = lang == "cs"
    if row["status"] == "completed":
        title = "Připojení obnoveno" if cs else "Account reconnected"
        text = "Můžete se vrátit do chatu." if cs else "You can return to the chat."
    elif row["status"] == "processing":
        title = "Ověřujeme přístup" if cs else "Checking access"
        text = "Za chvíli stránku obnovte." if cs else "Reload this page in a moment."
    else:
        title = "Odkaz už není aktivní" if cs else "Link no longer active"
        text = "Požádejte v chatu o nový odkaz." if cs else "Ask for a new link in chat."
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title} | HobCrew</title><link rel="stylesheet" href="/browser-handoff/assets/viewer.css"></head>
<body><main><header class="brand">HobCrew</header><section id="entry">
<h1>{title}</h1><p class="intro">{text}</p></section></main></body></html>""",
                        headers=headers, status_code=410)


def page(row, principal, lang, headers):
    url = start(row, principal)
    label = escape(PROVIDERS[row["provider"]]["label"])
    if lang == "cs":
        title, action = "Obnovit připojení", "Přihlásit se"
        intro = "V nové kartě vyberte původní účet a potvrďte přístup. Pokračujte jen tehdy, pokud jste o připojení požádali."
        note = ("Po potvrzení se může objevit chyba načtení stránky. Zkopírujte celou adresu "
                "z adresního řádku nové karty a vložte ji sem. Do chatu ji neposílejte.")
        field, submit = "Adresa po přihlášení", "Dokončit připojení"
    else:
        title, action = "Reconnect account", "Sign in"
        intro = "Choose the original account and approve access in the new tab. Continue only if you requested this connection."
        note = ("The page may fail to load after approval. Copy the full address from the new tab’s address "
                "bar and paste it here. Keep it out of the chat.")
        field, submit = "Address after sign-in", "Finish connecting"
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title} | HobCrew</title><link rel="stylesheet" href="/browser-handoff/assets/viewer.css">
<link rel="stylesheet" href="/browser-handoff/assets/authorization.css">
<script defer src="/browser-handoff/assets/authorization.js"></script></head>
<body><main><header class="brand">HobCrew</header><section id="entry" data-id="{row['id']}">
<p class="request-label">{label}</p><h1>{title}</h1>
<div id="steps"><p class="intro">{intro}</p>
<a target="_blank" rel="noopener noreferrer" href="{escape(url)}">{action} ↗</a>
<p class="intro" id="note">{note}</p><label for="address">{field}</label>
<input id="address" type="password" autocomplete="off" spellcheck="false" aria-describedby="note">
<button type="button" class="primary" disabled>{submit}</button></div>
<p role="status" tabindex="-1" hidden></p></section></main></body></html>""", headers=headers)
