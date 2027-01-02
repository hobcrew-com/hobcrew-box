from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hobcrew_browser_handoff import mcp, routes, state, tool
from bots.desktop import lease
from hermes_cli import mcp_config

ORIGIN = "https://crew.example.test"


def identity(request):
    user = request.headers.get("x-test-user")
    if not user:
        return None
    return SimpleNamespace(provider="basic", issuer="", org_id="", user_id=user,
                           expires_at=time.time() + 600)


class HandoffCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="handoff-test-")
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name)
        env = patch.dict(os.environ, {"HOBCREW_HANDOFF_HOME": str(self.home),
                                     "HOBCREW_HANDOFF_ORIGIN": ORIGIN,
                                     "HOBCREW_HANDOFF_PUBLIC_ORIGIN": "",
                                     "HERMES_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def create(self, reason="Přihlaste se do testovacího účtu."):
        return state.create(self.home, "conversation", reason)["id"]


class StateTests(HandoffCase):
    def test_profile_and_origin_validation(self):
        self.assertEqual(state.profile_home(self.home), self.home)
        self.assertIsNone(state.profile_home(self.home.parent))
        self.assertIsNone(state.lookup("../../etc/passwd"))
        for unsafe in ("http://example.test", "https://a@b.test", "https://example.test/path"):
            with patch.dict(os.environ, {"HOBCREW_HANDOFF_ORIGIN": unsafe}):
                self.assertIsNone(state.origin())

    def test_handoff_cannot_take_control_from_an_existing_viewer(self):
        profile = str(self.home)
        current = lease.acquire("owner", profile_key=profile)
        blocked = lease.acquire("hobcrew-test", profile_key=profile, unless_human=True)
        self.assertEqual(blocked.viewer_id, "owner")
        self.assertEqual(blocked.epoch, current.epoch)
        lease.release("owner", profile_key=profile)
        acquired = lease.acquire("hobcrew-test", profile_key=profile, unless_human=True)
        self.assertEqual(acquired.viewer_id, "hobcrew-test")
        lease.release("hobcrew-test", profile_key=profile)

    def test_only_one_claim_wins(self):
        ident = self.create()
        with ThreadPoolExecutor(6) as pool:
            claims = list(pool.map(lambda index: state.claim(ident, str(index)), range(6)))
        winners = [(str(i), secret) for i, secret in enumerate(claims) if secret]
        self.assertEqual(len(winners), 1)
        principal, secret = winners[0]
        self.assertIsNone(state.connect(ident, "other", secret))
        self.assertTrue(state.connect(ident, principal, secret))
        self.assertIsNone(state.connect(ident, principal, secret))
        self.assertFalse(state.hand_back(ident, "other", secret))
        self.assertTrue(state.hand_back(ident, principal, secret))
        self.assertFalse(state.connection_allowed(state.lookup(ident)))
        state.finish(ident)
        self.assertEqual(state.lookup(ident)["status"], "completed")
        self.assertIsNone(state.claim(ident, principal))

    def test_expired_connection_can_be_replaced(self):
        ident = self.create()
        self.assertIsNone(state.create(self.home, "other", "Another request"))
        secret = state.claim(ident, "owner")
        with patch.object(state.time, "time", return_value=time.time() + state.CONNECT_TTL + 1):
            self.assertIsNone(state.connect(ident, "owner", secret))
            self.assertNotEqual(self.create(), ident)
        with patch.object(state.time, "time", return_value=time.time() + state.LINK_TTL + 1):
            self.assertIsNone(state.claim(ident, "owner"))

    def test_tool_publishes_only_to_the_current_chat_and_waits(self):
        public = "https://crew.apps.example.test"

        def announce(ids, url):
            self.assertEqual(ids, ("conversation", "session", None))
            self.assertTrue(url.startswith(f"{public}/browser-handoff/"))
            ident = url.rsplit("/", 1)[1]
            secret = state.claim(ident, "owner")
            state.connect(ident, "owner", secret)
            state.hand_back(ident, "owner", secret)
            state.finish(ident)
            return True

        with (patch.dict(os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": public}),
              patch("hermes_constants.get_hermes_home", return_value=self.home),
              patch.object(tool, "browser_is_ready", return_value=True),
              patch.object(tool, "_announce", side_effect=announce)):
            result = tool.handle({"reason": "Sign in"}, conversation_id="conversation", session_id="session")
        self.assertIn('"completed"', result)

    def test_public_origin_does_not_change_request_origin(self):
        self.assertEqual(state.public_origin(), ORIGIN)
        with patch.dict(os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": "https://public.example.test/"}):
            self.assertEqual(state.public_origin(), "https://public.example.test")
            self.assertEqual(state.origin(), ORIGIN)
        with patch.dict(os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": "https://bad.example.test/path"}):
            self.assertEqual(state.public_origin(), ORIGIN)

    def test_repeated_tool_calls_return_completion_without_a_new_link(self):
        from approval.context import reset_current_observability_context, set_current_observability_context

        def complete(ids, url):
            ident = url.rsplit("/", 1)[1]
            secret = state.claim(ident, "owner")
            self.assertTrue(state.connect(ident, "owner", secret))
            self.assertTrue(state.hand_back(ident, "owner", secret))
            state.finish(ident)
            return True

        with (patch("hermes_constants.get_hermes_home", return_value=self.home),
              patch.object(tool, "browser_is_ready", return_value=True),
              patch.object(tool, "_announce", side_effect=complete) as announce):
            for turn, expected_announcements in (("first", 1), ("second", 2)):
                tokens = set_current_observability_context(turn_id=turn)
                try:
                    for reason in ("Sign in", "Try to verify sign-in"):
                        result = json.loads(tool.handle({"reason": reason}, conversation_id="conversation"))
                        self.assertEqual(result["status"], "completed")
                        self.assertNotIn("url", result)
                    self.assertEqual(announce.call_count, expected_announcements)
                finally:
                    reset_current_observability_context(tokens)
        self.assertNotEqual(announce.call_args_list[0].args[1], announce.call_args_list[1].args[1])

    def test_interrupt_revokes_the_pending_link(self):
        from tools.context import set_interrupt

        self.addCleanup(set_interrupt, False)
        with (patch("hermes_constants.get_hermes_home", return_value=self.home),
              patch.object(tool, "browser_is_ready", return_value=True),
              patch.object(tool, "_announce", return_value=True) as announce,
              patch.object(tool.time, "sleep", side_effect=AssertionError("interrupt ignored"))):
            set_interrupt(True)
            result = json.loads(tool.handle({"reason": "Sign in"}, conversation_id="conversation"))
        self.assertEqual(result["status"], "cancelled")
        ident = announce.call_args.args[1].rsplit("/", 1)[1]
        self.assertEqual(state.lookup(ident)["status"], "cancelled")
        self.assertIsNone(state.claim(ident, "owner"))

    def test_waiting_on_pending_link_does_not_announce_it_twice(self):
        with (patch("hermes_constants.get_hermes_home", return_value=self.home),
              patch.object(tool, "browser_is_ready", return_value=True),
              patch.object(tool, "_announce", return_value=True) as announce,
              patch.object(tool.time, "sleep", side_effect=lambda _: None),
              patch.object(tool.time, "time", side_effect=[100, 100, 160, 160, 160, 160, 220, 220])):
            for _ in range(2):
                result = json.loads(tool.handle({"reason": "Sign in"}, conversation_id="conversation", turn_id="turn"))
                self.assertEqual(result["status"], "still_waiting")
                self.assertNotIn("url", result)
        announce.assert_called_once()


class WebTests(HandoffCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.state.ui_surface = "webapp"
        app.state.auth_required = True

        @app.middleware("http")
        async def session(request: Request, call_next):
            request.state.session = identity(request)
            return await call_next(request)

        @app.websocket("/test-native-observer")
        async def native_observer(ws: WebSocket):
            from hermes_cli.web_routers.display import _bridge
            await ws.accept()
            await _bridge(ws, {"hermes_home": str(self.home), "viewer_id": "native-observer"})

        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN))
        self.enterContext(patch("hermes_cli.dashboard_auth.middleware.peek_session", side_effect=identity))
        self.enterContext(patch("hermes_cli.web_server_chat._ws_request_is_allowed", return_value=True))
        self.enterContext(patch("hermes_cli.browser_credential.generation", return_value="current"))
        self.enterContext(patch("hermes_cli.browser_credential.is_current", return_value=True))
        self.headers = {"origin": ORIGIN, "x-test-user": "owner"}

    def mcp_link(self, server="calendar"):
        result = json.loads(tool.handle({"reason": "Connect", "mcp_server": server}))
        return result.get("url")

    def test_mcp_link_is_bound_to_server_profile_and_expiry(self):
        servers = {"calendar": {"url": "https://calendar.test/mcp"},
                   "local": {"command": "local"}, "key": {"url": ORIGIN, "headers": {"X-Key": "x"}}}
        with patch.object(mcp_config, "_get_mcp_servers", return_value=servers):
            for name in ("local", "key", "missing", "../calendar"):
                self.assertIsNone(self.mcp_link(name))
            old = self.mcp_link()
            url = self.mcp_link()
            self.assertEqual(self.client.get(old, headers=self.headers).status_code, 410)
            self.assertEqual(self.client.get(url).status_code, 401)
            self.assertIn("calendar.test", self.client.get(url, headers=self.headers).text)
            path = "/api/browser-handoff/" + url.split("/")[-1] + "/mcp"
            self.assertEqual(self.client.post(path, headers={**self.headers, "origin": "https://other.test"}).status_code, 403)
            with patch("hermes_constants.get_hermes_home", return_value=self.home / "profiles" / "other"):
                self.assertEqual(self.client.post(path, headers=self.headers).status_code, 410)
            stale = self.mcp_link()
            with patch.object(time, "time", return_value=time.time() + state.LINK_TTL + 1):
                self.assertEqual(self.client.get(stale, headers=self.headers).status_code, 410)

    def test_named_mcp_profile_uses_its_own_config(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override

        home = self.home / "profiles" / "research"
        home.mkdir(parents=True)
        config = home / "config.yaml"
        config.write_text("mcp_servers:\n  notes:\n    auth: oauth\n    url: https://notes.test/mcp\n")
        with patch("hermes_cli.profiles._get_profiles_root", return_value=home.parent):
            token = set_hermes_home_override(str(home))
            try:
                url = mcp.issue(home, "notes")
            finally:
                reset_hermes_home_override(token)
            link = mcp.lookup(url.split("/")[-1])
            self.assertEqual(mcp._profile(link), "research")
            self.assertEqual(link["host"], "notes.test")
            with patch.object(mcp, "_server_host", return_value="changed.test"):
                with self.assertRaises(routes.HTTPException) as refused:
                    mcp._profile(link)
                self.assertEqual(refused.exception.status_code, 410)

    def test_callback_proxy_is_only_used_by_the_webapp(self):
        from hermes_cli.web_routers.mcp import _mcp_oauth_callback_url

        app = FastAPI()
        app.state.listener_public_url = "https://local.example.test/prefix"
        request = Request({"type": "http", "app": app})
        proxy = "https://proxy.example.test:8443"
        for surface, configured, expected in (
            ("webapp", proxy, proxy),
            ("webapp", "", app.state.listener_public_url),
            ("webapp", "http://invalid.test", app.state.listener_public_url),
            ("dashboard", proxy, app.state.listener_public_url),
        ):
            with self.subTest(surface=surface, configured=configured), patch.dict(
                os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": configured}
            ):
                app.state.ui_surface = surface
                self.assertEqual(_mcp_oauth_callback_url(request, "a/b c"),
                                 expected + "/api/mcp/oauth/callback/a%2Fb%20c")

    def test_mcp_uses_native_oauth_and_public_callback_once(self):
        from hermes_cli.web_routers import mcp as native
        from hermes_cli.web_server_mcp import _mcp_oauth_flows
        app = FastAPI()
        app.state.ui_surface = "webapp"
        app.include_router(native.router)
        callbacks = self.enterContext(TestClient(app))
        public = "https://public.example.test"
        servers = {name: {"url": f"https://{name}.example/mcp", "auth": "oauth"}
                   for name in ("calendar", "notes")}
        def worker(flow, cfg):
            asyncio.run(flow.publish_authorization_url("https://id.example/authorize?state=" + flow.flow_id))
        with (patch.dict(os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": public}),
              patch.object(mcp_config, "_get_mcp_servers", return_value=servers),
              patch.object(native, "_run_dashboard_mcp_oauth", side_effect=worker),
              patch.dict(_mcp_oauth_flows, {}, clear=True)):
            for name in servers:
                url = self.mcp_link(name)
                self.assertRegex(url, "^" + public + "/browser-handoff/[0-9a-f]{32}$")
                path = "/api/browser-handoff/" + url.split("/")[-1] + "/mcp"
                self.assertEqual(self.client.get(url, headers=self.headers).status_code, 200)
                response = self.client.post(path, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                flow = _mcp_oauth_flows[response.json()["url"].split("state=")[1]]
                self.assertEqual(flow.server_name, name)
                self.assertEqual(flow.hermes_home, str(self.home))
                self.assertEqual(flow.redirect_uri, public + "/api/mcp/oauth/callback/" + name)
                self.assertEqual(self.client.post(path, headers=self.headers).status_code, 410)
                callback = "/api/mcp/oauth/callback/" + name
                for token, status in (("wrong", 404), (flow.flow_id, 200), (flow.flow_id, 409)):
                    result = callbacks.get(callback, params={"code": "code", "state": token})
                    self.assertEqual(result.status_code, status, result.text)

    def test_return_page_handles_success_and_errors_without_disclosing_credentials(self):
        from fastapi.responses import HTMLResponse
        from hermes_cli.web_routers import mcp as native
        from hobcrew_browser_handoff import mcp_result

        app = FastAPI()
        app.state.ui_surface = "webapp"
        app.include_router(native.router)
        client = TestClient(app)
        for status, error, heading in (
            (200, "", "Souhlas jsme přijali"),
            (400, "access_denied", "Přihlášení zrušeno"),
            (400, "invalid_request", "Přihlášení se nezdařilo"),
            (404, "", "Odkaz už není aktivní"),
            (409, "", "Odkaz už není aktivní"),
        ):
            with self.subTest(status=status, error=error), patch.object(
                    native, "mcp_oauth_callback", autospec=True, return_value=HTMLResponse("original", status_code=status)
            ) as handler:
                query = dict(code="private-code", state="private-state", error=error, iss="private-issuer")
                result = client.get("/api/mcp/oauth/callback/%3Ctest%3E", params=query,
                                    headers={"accept-language": "cs-CZ,cs;q=0.9"})
                handler.assert_awaited_once()
                arguments = dict(handler.await_args.kwargs)
                if "request" in arguments:
                    self.assertIs(arguments.pop("request").app, app)
                self.assertEqual(arguments, {"server_name": "<test>", **query})
                self.assertEqual(result.status_code, status)
                self.assertIn(heading, result.text)
                self.assertIn(mcp_result.CSS, result.text)
                self.assertIn('href="hobcrew://mcp/complete"', result.text)
                self.assertNotIn("private-", result.text)
                self.assertNotIn("<test>", result.text)
                if status == 200:
                    self.assertIn("&lt;test&gt;", result.text)
                self.assertEqual(result.headers["referrer-policy"], "no-referrer")
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertIn("frame-ancestors 'none'", result.headers["content-security-policy"])

    def test_anonymous_callback_can_load_only_public_result_styles(self):
        from hermes_cli.web_server import app
        from hobcrew_browser_handoff import mcp_result

        with patch.object(app.state, "ui_surface", "webapp", create=True), \
                patch.object(app.state, "auth_required", True, create=True):
            client = TestClient(app, base_url="https://localhost", follow_redirects=False)
            result = client.get("/api/mcp/oauth/callback/expired")
            self.assertEqual(result.status_code, 404)
            self.assertIn("Link no longer active", result.text)
            css = client.get(mcp_result.CSS)
            self.assertEqual(css.status_code, 200)
            self.assertTrue(css.headers["content-type"].startswith("text/css"))
            self.assertEqual(client.get("/api/mcp/servers").status_code, 401)
            self.assertNotEqual(client.get("/browser-handoff/assets/viewer.js").status_code, 200)
        with patch.object(app.state, "ui_surface", "dashboard", create=True):
            result = client.get("/api/mcp/oauth/callback/expired")
            self.assertEqual(result.status_code, 404)
            self.assertNotIn("hobcrew://", result.text)
            self.assertIn("Sign-in link expired", result.text)

    def start_rfb(self):
        manual = self.enterContext(patch.object(routes, "ManualBrowser")).return_value

        def verify_private_lease():
            self.assertTrue(lease.human_holds(str(self.home)))

        manual.start.side_effect = verify_private_lease
        manual.close.side_effect = verify_private_lease

        class Screen(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.sendall(b"RFB 003.008\n")
                while self.request.recv(4096):
                    pass

        directory = self.home / "bot-desktop"
        directory.mkdir()
        screen = socketserver.ThreadingUnixStreamServer(str(directory / "rfb.sock"), Screen)
        screen.daemon_threads = True
        threading.Thread(target=screen.serve_forever, daemon=True).start()
        self.addCleanup(screen.server_close)
        self.addCleanup(screen.shutdown)
        return manual

    def test_authentication_and_html(self):
        ident = self.create('<script>alert("no")</script>')
        url = f"/browser-handoff/{ident}"
        self.assertEqual(self.client.get(url).status_code, 401)
        page = self.client.get(url, headers={**self.headers, "accept-language": "cs"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Převzít prohlížeč", page.text)
        self.assertIn('id="fullscreen" aria-controls="screen"', page.text)
        self.assertIn('id="viewer" hidden', page.text)
        self.assertIn("Celá obrazovka", page.text)
        self.assertIn("Zmenšit zobrazení", page.text)
        self.assertIn('<svg aria-hidden="true" focusable="false"', page.text)
        self.assertIn("Exit full screen", self.client.get(url, headers=self.headers).text)
        self.assertIn("&lt;script&gt;", page.text)
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/browser-handoff/assets/viewer.js", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/browser-handoff/assets/viewer.css", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/browser-handoff/{ident}/claim").status_code, 401)
        self.assertEqual(self.client.post(f"/api/browser-handoff/{ident}/claim",
                                         headers={**self.headers, "origin": "https://other.example.test"}).status_code, 403)

    def test_hand_back_closes_socket_before_returning_control_and_revokes_link(self):
        manual = self.start_rfb()
        ident = self.create()
        api = f"/api/browser-handoff/{ident}"
        ticket = self.client.post(api + "/claim", headers=self.headers).json()["ticket"]
        protocols = ["binary", f"hobcrew.{ticket}"]
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(api + "/stream", headers={**self.headers, "x-test-user": "other"},
                                               subprotocols=protocols):
                self.fail("another account opened the stream")
        with self.client.websocket_connect(api + "/stream", headers=self.headers, subprotocols=protocols) as socket:
            self.assertEqual(socket.receive_bytes(), b"RFB 003.008\n")
            manual.start.assert_called_once_with()
            self.assertTrue(lease.human_holds(str(self.home)))
            with self.client.websocket_connect("/test-native-observer") as observer:
                self.assertEqual(observer.receive(), {"type": "websocket.close", "code": 4403,
                                                      "reason": "Private browser handoff"})
            self.assertEqual(self.client.post(api + "/complete", headers=self.headers).status_code, 410)
            complete = self.client.post(api + "/complete",
                                        headers={**self.headers, "X-Hobcrew-Handoff": ticket})
            self.assertEqual(complete.json(), {"status": "completed"})
            manual.close.assert_called_once_with()
            self.assertEqual(socket.receive()["type"], "websocket.close")
        self.assertFalse(lease.human_holds(str(self.home)))
        expired = self.client.get(f"/browser-handoff/{ident}", headers=self.headers)
        self.assertEqual(expired.status_code, 410)
        self.assertIn("This link is no longer active", expired.text)
        self.assertNotIn('id="viewer"', expired.text)
        self.assertEqual(self.client.post(api + "/claim", headers=self.headers).status_code, 410)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(api + "/stream", headers=self.headers, subprotocols=protocols):
                self.fail("old ticket reopened the stream")

    def test_failed_browser_restore_is_not_reported_as_completed(self):
        manual = self.start_rfb()
        manual.close.side_effect = RuntimeError("browser failed")
        ident = self.create()
        api = f"/api/browser-handoff/{ident}"
        ticket = self.client.post(api + "/claim", headers=self.headers).json()["ticket"]
        with self.client.websocket_connect(api + "/stream", headers=self.headers,
                                           subprotocols=["binary", f"hobcrew.{ticket}"]) as socket:
            socket.receive_bytes()
            response = self.client.post(api + "/complete",
                                        headers={**self.headers, "X-Hobcrew-Handoff": ticket})
            self.assertEqual(response.status_code, 409)
        self.assertEqual(state.lookup(ident)["status"], "cancelled")
        self.assertFalse(lease.human_holds(str(self.home)))

    def test_expiry_closes_the_live_viewer(self):
        self.start_rfb()
        ident = self.create()
        api = f"/api/browser-handoff/{ident}"
        ticket = self.client.post(api + "/claim", headers=self.headers).json()["ticket"]
        with self.client.websocket_connect(api + "/stream", headers=self.headers,
                                           subprotocols=["binary", f"hobcrew.{ticket}"]) as socket:
            socket.receive_bytes()
            with patch.object(state.time, "time", return_value=time.time() + state.LINK_TTL + 1):
                self.assertEqual(socket.receive()["type"], "websocket.close")
        self.assertFalse(lease.human_holds(str(self.home)))
        self.assertEqual(state.lookup(ident)["status"], "cancelled")

    def test_disconnection_cancels_instead_of_reporting_success(self):
        self.start_rfb()
        ident = self.create()
        api = f"/api/browser-handoff/{ident}"
        ticket = self.client.post(api + "/claim", headers=self.headers).json()["ticket"]
        with self.client.websocket_connect(api + "/stream", headers=self.headers,
                                           subprotocols=["binary", f"hobcrew.{ticket}"]) as socket:
            socket.receive_bytes()
        for _ in range(50):
            if state.lookup(ident)["status"] == "cancelled":
                break
            time.sleep(.01)
        self.assertEqual(state.lookup(ident)["status"], "cancelled")
        self.assertFalse(lease.human_holds(str(self.home)))


if __name__ == "__main__":
    unittest.main()
