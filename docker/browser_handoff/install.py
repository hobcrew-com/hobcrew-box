"""Wire the bundled handoff into the pinned Hermes Webapp at image build time."""

from pathlib import Path


def replace_once(path, old, new):
    source = path.read_text()
    if source.count(old) != 1:
        raise RuntimeError(f"{path}: expected one browser handoff integration point: {old!r}")
    path.write_text(source.replace(old, new, 1))


def install(root):
    cli = root / "hermes_cli"
    replace_once(
        cli / "web_server.py",
        "app.include_router(_display_routes.router)",
        "app.include_router(_display_routes.router)\n"
        "from hobcrew_browser_handoff.routes import router as _hobcrew_handoff_router\n"
        "app.include_router(_hobcrew_handoff_router)",
    )
    # The Webapp listener can have an internal TLS name behind the crew proxy.
    # Leave explicit OAuth client redirects and the loopback dashboard alone.
    # Wrap the stable function signature, keeping Hermes' URL resolution intact
    # whether it uses resolve_public_url (1.1.2) or browser_base (1.1.3).
    signature = "def _mcp_oauth_callback_url(request: Request, server_name: str) -> str:"
    replace_once(cli / "web_routers" / "mcp.py", signature,
                 signature + "\n"
                 "    from urllib.parse import quote\n"
                 "    from hobcrew_browser_handoff import state as handoff_state\n"
                 "    from hermes_cli.web_server_surface import surface\n"
                 "    if surface(request.app.state) == 'webapp' and (proxy := handoff_state.proxy_origin()):\n"
                 "        return proxy + '/api/mcp/oauth/callback/' + quote(server_name, safe='')\n"
                 "    return _native_mcp_oauth_callback_url(request, server_name)\n\n\n"
                 "def _native_mcp_oauth_callback_url(request: Request, server_name: str) -> str:")
    # Keep Hermes' callback implementation intact. Register a Webapp presentation
    # wrapper at the same path and expose only its fixed, cookie-free stylesheet.
    replace_once(cli / "web_routers" / "mcp.py",
                 '@router.get("/api/mcp/oauth/callback/{server_name:path}")',
                 'from hobcrew_browser_handoff.mcp_result import callback as _hobcrew_callback\n'
                 'router.get("/api/mcp/oauth/callback/{server_name:path}")(_hobcrew_callback)\n\n')
    replace_once(cli / "dashboard_auth" / "public_paths.py", '    "/api/health",',
                 '    "/api/health",\n    "/api/hobcrew/mcp-result.css",')
    defaults = cli / "config_defaults.py"
    replace_once(defaults, "from hermes_cli.config_defaults_auxiliary import _aux",
                 "import os\n\nfrom hermes_cli.config_defaults_auxiliary import _aux")
    replace_once(defaults, '        "headed": False,',
                 '        "headed": bool(os.environ.get("HOBCREW_HANDOFF_ORIGIN")),')
    replace_once(defaults, '        "auto_start": False,\n        # Refuse to start',
                 '        "auto_start": bool(os.environ.get("HOBCREW_HANDOFF_ORIGIN")),\n        # Refuse to start')
    browser = root / "browser"
    desktop = root / "bots" / "desktop"
    cloud = browser / "session_cloud.py"
    lifecycle = browser / "session_lifecycle.py"
    if not cloud.is_file():
        cloud = root / "tools" / "browser_session_cloud.py"
        lifecycle = root / "tools" / "browser_session_lifecycle.py"
    if not desktop.is_dir():
        desktop = root / "tools" / "bot_desktop"
    replace_once(cloud, '    return _memo("headed", lambda: browser_cfg("headed", False, ',
                 '    from hobcrew_browser_handoff.state import origin\n'
                 '    return _memo("headed", lambda: browser_cfg("headed", bool(origin()), ')
    replace_once(
        lifecycle,
        "    return bool(session_info) and bs.human_holds_shared_browser(session_info)",
        "    if not session_info:\n"
        "        return False\n"
        "    from hermes_constants import get_hermes_home\n"
        "    from hobcrew_browser_handoff.state import open_for_profile\n"
        "    return bs.human_holds_shared_browser(session_info) or (\n"
        '        session_info.get("shared_profile") and open_for_profile(get_hermes_home())\n'
        "    )",
    )
    lease = desktop / "lease.py"
    # Keep Hermes' screen-specific ownership checks (1.1.3+) and make the
    # handoff refuse an existing human owner under the same file lock.
    replace_once(lease, 'def acquire(viewer_id: str, *, profile_key:',
                 'def acquire(viewer_id: str, *, unless_human: bool = False, profile_key:')
    owner_check = '        if lease.holder == HUMAN and lease.viewer_id == viewer_id'
    replace_once(lease, owner_check,
                 '        if unless_human and lease.holder == HUMAN:\n'
                 '            return False\n' + owner_check)
    # The built-in Desktop observer normally stays connected during human control.
    # A Hobcrew sign-in is private to the short-lived viewer, so existing native
    # watchers must stop receiving frames too.
    display = cli / "web_routers" / "display.py"
    replace_once(display, "    async def rfb_to_ws() -> None:\n",
                 "    def _hobcrew_sign_in_active() -> bool:\n"
                 "        current = _lease.get(profile_key=profile_home)\n"
                 '        return current.holder == _lease.HUMAN and (current.viewer_id or "").startswith("hobcrew-")\n'
                 "\n"
                 "    async def rfb_to_ws() -> None:\n")
    replace_once(display, "    def _may_send_input() -> bool:\n",
                 "    def _may_send_input() -> bool:\n"
                 "        if _hobcrew_sign_in_active():\n"
                 "            return False\n")
    replace_once(display, "            _stamp_activity()\n            await ws.send_bytes(chunk)",
                 "            if _hobcrew_sign_in_active():\n"
                 '                await ws.close(code=4403, reason="Private browser handoff")\n'
                 "                return\n"
                 "            _stamp_activity()\n            await ws.send_bytes(chunk)")


if __name__ == "__main__":
    install(Path("/opt/hermes"))
