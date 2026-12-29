"""Ask the user to take over the Chromium the current profile already uses."""

import http.client
import json
import time

from . import authorization, state

SCHEMA = {
    "name": "hobcrew_browser_handoff",
    "description": (
        "For an existing installed app use renew_app and optionally auth_folder. "
        "Only for user-requested renewal. It can announce the link and wait. If a link is returned, send it once. "
        "For OAuth sign-in to an existing HTTPS MCP server, supply mcp_server and reason. "
        "Only on user request. Send the exact returned link once. Never compose or reuse a URL. "
        "This does not require opening Chromium. For all other requests: "
        "Request manual sign-in or 2FA in the current bot's Chromium. The browser restarts in manual mode "
        "during the handoff and returns to automation with the same profile when the user finishes. First open the exact login page "
        "in the local browser with browser_exec. The tool shows the authenticated takeover link and "
        "waits in a live Hobcrew chat. If it returns a link without waiting, show the exact link in your "
        "reply and pause. Never ask for credentials in chat. Only continue after completed or the user "
        "returns and you verify the page. After completed, inspect the existing browser and continue the task. "
        "For still_waiting, wait on the same request. A new handoff requires a new user turn."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "renew_app": {"type": "string", "enum": sorted(authorization.PROVIDERS),
                          "description": "Existing installed app. ID is the prefix in <id>_token.json."},
            "auth_folder": {"type": "string", "description": "Existing credential directory relative to this profile, "
                            "either . (default) or shared/<folder>/... . Never pass credentials or a URL."},
            "mcp_server": {"type": "string", "description": "Exact configured MCP server name for OAuth only."},
            "reason": {"type": "string", "maxLength": 240,
                       "description": "Short instructions for the user in their language. Do not include secrets."},
        },
        "required": ["reason"],
    },
}


def available():
    return bool(state.origin())


def browser_is_ready(home):
    from bots.desktop import runtime
    from browser import desktop_profile as browser
    from browser.session_cloud import is_headed_mode, is_local_backend, use_real_profile

    if not is_headed_mode() or not is_local_backend() or use_real_profile() or not runtime.host_published_env().get("DISPLAY"):
        return False
    profile = browser.profile_dir().resolve()
    if not profile.is_relative_to(home):
        return False
    connection = None
    try:
        with (profile / "DevToolsActivePort").open() as stream:
            port = int(stream.readline(12).strip())
            browser_path = stream.readline(128).strip()
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        connection.request("GET", "/json/version")
        response = connection.getresponse()
        if response.status != 200 or not browser_path.startswith("/devtools/browser/"):
            return False
        meta = json.loads(response.read(8192))
        return meta.get("webSocketDebuggerUrl", "").endswith(browser_path)
    except (OSError, ValueError, OverflowError, http.client.HTTPException):
        return False
    finally:
        if connection:
            connection.close()


def _announce(session_ids, text):
    from gateway.session_plugin_rpc import publish_session_event

    # This is a chat message for the active conversation, never a broadcast to the crew.
    return any(publish_session_event(sid, "message.interim", {"text": text, "already_streamed": False})
               for sid in dict.fromkeys(value for value in session_ids if value))


def _recover_expired_lease(home):
    from bots.desktop import lease

    held = lease.get(profile_key=str(home))
    if held.holder != lease.HUMAN:
        return
    name = held.viewer_id or ""
    if not name.startswith("hobcrew-"):
        return
    previous = state.lookup(name.removeprefix("hobcrew-"))
    # A disconnected process cannot clean up its lease. Let the old stream's
    # expiry watchdog close first in the normal case.
    if previous is None or previous["expires"] + 5 < time.time():
        lease.release(name, profile_key=str(home), epoch=held.epoch)


def handle(args, *, session_id=None, conversation_id=None, task_id=None, turn_id=None, **_kwargs):
    from approval.context import _approval_turn_id
    from hermes_constants import get_hermes_home
    from tools.context import is_interrupted

    def reply(status, **extra):
        return json.dumps({"status": status, **extra}, ensure_ascii=False)

    def settled(status):
        if status == "completed":
            return reply("completed", message="The user has returned control. Inspect the same browser and continue "
                         "the task without requesting another handoff in this turn.")
        return reply(status)

    reason = args.get("reason") if isinstance(args, dict) else None
    origin = state.origin()
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 240:
        return reply("error", message="Describe briefly what the user should do.")
    home = state.profile_home(get_hermes_home())
    if "renew_app" in args or "auth_folder" in args:
        if "mcp_server" in args:
            return reply("error", message="Select one authorization method.")
        url = authorization.issue(home, args.get("renew_app"), args.get("auth_folder", "."))
        if not url:
            return reply("unavailable", message="Check the supported provider and existing profile folder. "
                         "Do not request a callback in chat or store it as a credential.")
        if (conversation_id or session_id) and _announce((conversation_id, session_id), url):
            ident = url.rsplit("/", 1)[-1]
            until = time.monotonic() + 60
            while time.monotonic() < until:
                current = authorization.lookup(ident)
                if not current:
                    return reply("expired")
                if current["status"] == "completed":
                    return reply("completed", message="Verify access using the original integration.")
                if current["status"] == "cancelled":
                    return reply("cancelled")
                if current["status"] == "failed":
                    return reply("failed", message="Renewal did not finish. Check access before retrying.")
                if is_interrupted():
                    authorization.cancel(ident)
                    return reply("cancelled")
                time.sleep(0.75)
            return reply("still_waiting", message="Link already shown. Wait for the user to confirm, "
                         "then verify access with the original integration. Do not send another link.")
        return reply("requested", url=url, message="Show this link once. After confirmation verify access "
                     "with the original integration. Do not start a parallel sign-in.")
    if "mcp_server" in args:
        from . import mcp
        url = mcp.issue(home, args["mcp_server"])
        if not url:
            return reply("unavailable", message="No browser OAuth link available for this MCP server.")
        return reply("requested", url=url, message="Show this exact one-time link. Verify access after sign-in.")
    if origin and home:
        _recover_expired_lease(home)
    if not origin or not home or not browser_is_ready(home):
        return reply("unavailable", message="Open the login page in this bot's local headed Chromium first. "
                     "This feature needs the bot's own active screen and browser profile.")
    key = conversation_id or session_id or task_id
    if not isinstance(key, str) or not key:
        return reply("unavailable", message="There is no conversation to attach the request to.")
    # Plugin dispatch can supply the turn ID through the approval context.
    entry = state.create(home, key, reason.strip(), turn_id=turn_id or _approval_turn_id.get())
    if not entry:
        return reply("busy", message="This bot already has a handoff for another conversation.")
    ident = entry["id"]
    if entry["status"] not in state.ACTIVE_STATES:
        return settled(entry["status"])
    url = f"{state.public_origin()}/browser-handoff/{ident}"
    # The URL is just a request locator. It carries neither sign-in nor stream credentials.
    if entry.get("notify") and not _announce(
            (conversation_id, session_id, task_id), url):
        return reply("requested", url=url, message="Show the exact link in your reply and pause until the user returns.")
    # Leave margin for Hermes' tool deadline. This also lets the model return
    # a visible message if an interactive viewer went away.
    until = min(entry["expires"], time.time() + 60)
    while time.time() < until:
        if is_interrupted():
            state.cancel(ident, key)
            return reply("cancelled")
        current = state.lookup(ident)
        if not current or current["status"] not in state.ACTIVE_STATES:
            return settled(current["status"] if current else "expired")
        time.sleep(0.25)
    if time.time() >= entry["expires"]:
        return reply("expired")
    return reply("still_waiting", message="The existing handoff is still open. Wait for the user to return control.")
