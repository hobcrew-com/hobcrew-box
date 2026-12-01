"""Small, localized browser pages for the Vibee connection."""

from html import escape

from fastapi.responses import HTMLResponse

APP_LINK = "hobcrew://mcp/complete"

# title, description, main action
COPY = {
    "cs": {
        "connect": ("Připojte Vibee k Hobs", "Ve Vibee vyberte účet s přístupem k archivu a potvrďte připojení.", "Pokračovat do Vibee"),
        "pending": ("Dokončete připojení ve Vibee", "Potvrďte přístup ve Vibee. Pak se vraťte sem nebo do chatu.", "Otevřít Vibee"),
        "busy": ("Připojení už běží", "Někdo právě připojuje Vibee k tomuto Hobovi. Stav můžete za chvíli ověřit.", "Ověřit připojení"),
        "verifying": ("Ověřujeme přístup k archivu", "Hobs zkouší načíst archiv ve Vibee.", "Ověřit připojení"),
        "connected": ("Vibee je připojené", "Hob má přístup k archivu ve Vibee. Můžete pokračovat v chatu.", "Zpět do Hobs"),
        "access_required": ("Vyberte účet s přístupem", "Tento účet nemá přístup k archivu. Ve Vibee se přihlaste jiným účtem.", "Změnit účet"),
        "unavailable": ("Přístup teď nejde ověřit", "Zkuste za chvíli znovu ověřit, že Hob může načíst archiv.", "Ověřit připojení"),
        "retry": ("Připojení se nedokončilo", "Otevřete Vibee a znovu potvrďte přístup.", "Zkusit znovu"),
        "return": ("Ověřujeme připojení", "Hobs právě zkouší načíst archiv ve Vibee.", "Ověřit připojení"),
        "app_return": ("Pokračujte v Hobs", "Stav připojení uvidíte v chatu.", "Otevřít v prohlížeči"),
        "sign_in": ("Přihlaste se do Hobs", "Po přihlášení budete pokračovat k připojení Vibee.", "Přihlásit se"),
        "fields": ("Uživatelské jméno", "Heslo", "Uživatelské jméno nebo heslo nesouhlasí.",
                   "Příliš mnoho pokusů. Zkuste to za chvíli.", "Přihlášení se nepodařilo. Zkuste to znovu.",
                   "Přihlašujeme…"),
    },
    "en": {
        "connect": ("Connect Vibee to Hobs", "In Vibee, choose an account with archive access and confirm the connection.", "Continue to Vibee"),
        "pending": ("Finish connecting in Vibee", "Approve access in Vibee, then return here or to your chat.", "Open Vibee"),
        "busy": ("Connection in progress", "Someone is connecting Vibee to this Hob. You can check again shortly.", "Check connection"),
        "verifying": ("Checking archive access", "Hobs is trying to open the archive in Vibee.", "Check connection"),
        "connected": ("Vibee is connected", "Your Hob can access the Vibee archive. You can continue in your chat.", "Back to Hobs"),
        "access_required": ("Choose an account with access", "This account cannot open the archive. Sign in to Vibee with another account.", "Switch account"),
        "unavailable": ("Archive access is unavailable", "Check again in a moment to see if your Hob can open the archive.", "Check connection"),
        "retry": ("The connection didn’t finish", "Open Vibee and approve access again.", "Try again"),
        "return": ("Checking the connection", "Hobs is opening the Vibee archive to check access.", "Check connection"),
        "app_return": ("Continue in Hobs", "You can check the connection in your chat.", "Open in browser"),
        "sign_in": ("Sign in to Hobs", "After signing in, you can continue connecting Vibee.", "Sign in"),
        "fields": ("Username", "Password", "Check your username and password.",
                   "Too many attempts. Try again shortly.", "Sign-in failed. Try again.", "Signing in…"),
    },
}


def _language(request):
    return "cs" if request.headers.get("accept-language", "").lower().startswith(("cs", "sk")) else "en"


def _message(title, description, content):
    return (
        f'<h1 id="heading">{escape(title)}</h1>'
        f'<p class="description">{escape(description)}</p>{content}'
    )


def page(request, status, *, path, assets, return_status, headers):
    lang = _language(request)
    copy = COPY[lang]
    title, description, label = copy[status]
    script = ""
    if status == "sign_in":
        username, password, invalid, limited, failed, loading = (escape(value) for value in copy["fields"])
        script = f'<script src="{assets}/sign-in.js" defer></script>'
        content = f'''
          <form class="sign-in" method="post" action="/auth/password-login"
                data-invalid="{invalid}" data-limited="{limited}" data-failed="{failed}" data-loading="{loading}">
            <input type="hidden" name="next" value="{path}">
            <div class="field">
              <label for="username">{username}</label>
              <input id="username" name="username" autocomplete="username" autocapitalize="none" spellcheck="false" required>
            </div>
            <div class="field">
              <label for="password">{password}</label>
              <input id="password" name="password" type="password" autocomplete="current-password" required>
            </div>
            <p class="feedback" role="alert" tabindex="-1" hidden></p>
            <button type="submit" class="button">{escape(label)}</button>
          </form>'''
    elif status == "return":
        script = f'<script src="{assets}/check-connection.js" defer></script>'
        back = escape(copy["connected"][2])
        content = (
            f'<div class="actions"><a class="secondary" href="{APP_LINK}">{back}</a>'
            f'<noscript><a class="button" href="{path}">{escape(label)}</a></noscript></div>'
        )

        def outcome(key, actions):
            heading, details, _ = copy[key]
            return f'<template id="{key}">' + _message(
                heading, details, f'<div class="actions">{actions}</div>'
            ) + '</template>'

        content = (
            f'<div id="connection-check" aria-live="polite" data-status-url="{return_status}"'
            f' data-connection-url="{path}">{_message(title, description, content)}</div>'
            + outcome("connected", f'<a class="button" href="{APP_LINK}">{back}</a>')
            + outcome("unavailable",
                      f'<a class="button" href="{path}">{escape(copy["unavailable"][2])}</a>'
                      f'<a class="secondary" href="{APP_LINK}">{back}</a>')
            + outcome("app_return",
                      f'<a class="button" href="{APP_LINK}">{back}</a>'
                      f'<a class="secondary" href="{path}">{escape(copy["app_return"][2])}</a>')
        )
    else:
        if status == "connected":
            action = f'<a class="button" href="{APP_LINK}">{escape(label)}</a>'
        elif status in ("busy", "verifying", "unavailable"):
            action = f'<a class="button" href="{path}">{escape(label)}</a>'
        else:
            action = (f'<form method="post" action="{path}">'
                      f'<button type="submit" class="button">{escape(label)}</button></form>')
        content = f'<div class="actions">{action}</div>'

    if status != "return":
        content = _message(title, description, content)
    return HTMLResponse(f'''<!doctype html>
<html lang="{lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)} | Hobs</title>
  <link rel="icon" href="{assets}/hobs.png" type="image/png">
  <link rel="stylesheet" href="{assets}/connect.css">
  {script}
</head>
<body>
  <div class="shell">
    <header class="brand"><img src="{assets}/hobs.png" width="32" height="32" alt="">Hobs</header>
    <main class="panel" aria-labelledby="heading">
      {content}
    </main>
  </div>
</body>
</html>''', headers=headers)
