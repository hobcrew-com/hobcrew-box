"""Presentation only. Hermes validates and consumes the OAuth callback."""

from html import escape
from inspect import signature
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse

LOGO = (Path(__file__).parent / "static" / "hobcrew.svg").read_text()
CSS = "/api/hobcrew/mcp-result.css"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}
COPY = {
    "cs": {
        "received": ("Souhlas jsme přijali", "HobCrew dokončuje připojení ke službě {service}. Můžete se vrátit do chatu."),
        "cancelled": ("Přihlášení zrušeno", "Pokud chcete pokračovat, požádejte v chatu o nový odkaz."),
        "expired": ("Odkaz už není aktivní", "Pokud připojení ještě není hotové, požádejte v chatu o nový odkaz."),
        "failed": ("Přihlášení se nezdařilo", "Vraťte se do chatu a požádejte o nový odkaz."),
        "back": "Zpět do Hobs",
    },
    "en": {
        "received": ("Permission received", "HobCrew is finishing the connection to {service}. You can return to the chat."),
        "cancelled": ("Sign-in cancelled", "Ask for a new link in the chat if you want to continue."),
        "expired": ("Link no longer active", "If the connection is still incomplete, ask for a new link in the chat."),
        "failed": ("Sign-in failed", "Return to the chat and ask for a new link."),
        "back": "Back to Hobs",
    },
}


async def callback(request: Request, server_name: str, code: str | None = None,
                   state: str | None = None, error: str | None = None, iss: str | None = None):
    from hermes_cli.web_routers.mcp import mcp_oauth_callback
    from hermes_cli.web_server_surface import surface

    # Hermes 1.1.3 needs the request to resolve callbacks owned by the gateway.
    # Choose the signature before dispatch so a one-time code is never replayed.
    context = {"request": request} if "request" in signature(mcp_oauth_callback).parameters else {}
    response = await mcp_oauth_callback(server_name=server_name, code=code, state=state, error=error, iss=iss, **context)
    if surface(request.app.state) != "webapp":
        return response

    status = response.status_code
    if status == 200:
        outcome = "received"
    elif status in (404, 409):
        outcome = "expired"
    elif status == 400 and error == "access_denied":
        outcome = "cancelled"
    else:
        outcome = "failed"

    lang = "cs" if request.headers.get("accept-language", "").lower().startswith(("cs", "sk")) else "en"
    copy = COPY[lang]
    title, description = copy[outcome]
    message = description.format(service=f"<bdi>{escape(server_name)}</bdi>")
    icon = "M5 12l5 5L20 7" if status == 200 else "M12 5v9m0 4v1"
    tone = "status" if status == 200 else "status notice"
    return HTMLResponse(f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} | HobCrew</title><link rel="stylesheet" href="{CSS}"></head>
<body><main><header><span aria-hidden="true">{LOGO}</span>HobCrew</header>
<section aria-labelledby="result-title">
<svg class="{tone}" width="48" height="48" viewBox="0 0 24 24" aria-hidden="true">
<path d="{icon}" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
<h1 id="result-title">{title}</h1><p>{message}</p>
<a href="hobcrew://mcp/complete" rel="noreferrer">{copy['back']}</a>
</section></main></body></html>""", status_code=status, headers=HEADERS)
