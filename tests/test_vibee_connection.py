import asyncio
import json
from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from hobcrew_browser_handoff import vibee

ORIGIN = "https://crew.example.test"
PROFILE = "ai-weekly-research"
TABLE = "ai_weeknotes_podklady"
AUTH_URL = vibee.AUTHORITY + "?state=test-state&code_challenge=example"


class VibeeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name).resolve() / "profiles" / PROFILE
        home.mkdir(parents=True)
        (home / "config.yaml").write_text("{}\n")
        env = patch.dict(os.environ, {
            "HOBCREW_HANDOFF_HOME": directory.name,
            "HOBCREW_HANDOFF_ORIGIN": ORIGIN,
            "HOBCREW_VIBEE_PROFILE": PROFILE,
            "HOBCREW_VIBEE_TABLE": TABLE,
        })
        env.start()
        self.addCleanup(env.stop)
        self.pending = patch.object(vibee, "_pending", {})
        self.pending.start()
        self.addCleanup(self.pending.stop)
        self.config_check = vibee._check_config
        self.config = patch.object(vibee, "_check_config", return_value=False).start()
        self.actual_verify = vibee._verify_archive
        self.verify = patch.object(vibee, "_verify_archive", new_callable=AsyncMock).start()
        self.addCleanup(patch.stopall)
        app = FastAPI()
        app.state.auth_required = True
        app.state.ui_surface = "webapp"

        @app.middleware("http")
        async def test_session(request: Request, call_next):
            if user := request.headers.get("x-test-user"):
                request.state.session = SimpleNamespace(provider="basic", issuer="", org_id="", user_id=user)
            return await call_next(request)

        @app.get("/api/profiles")
        async def list_profiles():
            return {"profiles": []}

        @app.post("/api/auth/ws-ticket")
        async def socket_ticket():
            return {"ticket": "test"}

        app.middleware("http")(vibee.advertise)
        app.include_router(vibee.router)
        self.client = TestClient(app, base_url=ORIGIN)
        self.headers = {"origin": ORIGIN, "x-test-user": "alice"}
        self.params = {"profile": PROFILE}

    def start_oauth(self):
        def worker(flow, config):
            self.assertEqual(config["oauth"]["redirect_uri"], ORIGIN + vibee.CALLBACK)
            self.assertEqual(config["oauth"]["client_name"], "HobCrew")
            asyncio.run(flow.publish_authorization_url(AUTH_URL))

        with patch.object(vibee, "_run_flow", side_effect=worker):
            response = self.client.post(vibee.API, headers=self.headers, params=self.params)
        self.assertEqual(response.json(), {"status": "pending", "authorization_url": AUTH_URL})
        return vibee._pending[PROFILE].flow

    def test_advertisement_uses_the_authenticated_chat_handshake(self):
        for method, path in (("GET", "/api/profiles"), ("POST", "/api/auth/ws-ticket")):
            anonymous = self.client.request(method, path)
            self.assertNotIn("x-hobcrew-vibee-profile", anonymous.headers)
            signed_in = self.client.request(method, path, headers=self.headers)
            self.assertEqual(signed_in.headers["x-hobcrew-vibee-profile"], PROFILE)

    def test_existing_registration_can_keep_its_grant_until_reauthorization(self):
        check_config = self.config_check
        expected = vibee._oauth_config()
        legacy = {**expected, "oauth": {"redirect_uri": expected["oauth"]["redirect_uri"]}}
        with patch("hermes_cli.web_server_profiles._config_profile_scope", return_value=nullcontext()), \
                patch("hermes_cli.mcp_config._get_mcp_servers"), \
                patch("tui_gateway.mcp_rpc_helpers.server_configs_with_sources") as configs:
            for current in (legacy, expected):
                configs.return_value = ({"vibee": current}, {})
                self.assertTrue(check_config(PROFILE))
            configs.return_value = ({"vibee": {**legacy, "url": "https://other.example/mcp"}}, {})
            with self.assertRaises(HTTPException) as error:
                check_config(PROFILE)
            self.assertEqual(error.exception.status_code, 409)

    def test_sdk_generates_the_hobcrew_registration_name(self):
        from tools.mcp_oauth import _build_client_metadata

        oauth = {**vibee._oauth_config()["oauth"], "_resolved_port": 0}
        metadata = _build_client_metadata(oauth)
        self.assertEqual(metadata.client_name, "HobCrew")

    def test_profile_and_session_are_required(self):
        self.assertEqual(self.client.get(vibee.API, params=self.params).status_code, 401)
        self.assertEqual(self.client.get(vibee.API, headers=self.headers,
                                         params={"profile": "other"}).status_code, 404)
        self.assertEqual(self.client.post(vibee.API, headers={**self.headers, "origin": "https://other.example"},
                                          params=self.params).status_code, 403)

    def test_connect_callback_and_verify_profile_archive(self):
        self.assertEqual(self.client.get(vibee.API, headers=self.headers, params=self.params).json(),
                         {"status": "connect"})
        flow = self.start_oauth()
        parameters = {"code": "private-code", "state": "test-state", "iss": vibee.ISSUER}
        for change in ({"state": "wrong"}, {"iss": "https://wrong.example"}):
            result = self.client.get(vibee.CALLBACK, params={**parameters, **change})
            self.assertEqual(result.status_code, 400)
        result = self.client.get(vibee.CALLBACK, params=parameters, follow_redirects=False)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.headers["location"], vibee.RETURN)
        self.assertEqual(result.headers["referrer-policy"], "no-referrer")
        self.assertEqual(self.client.get(vibee.CALLBACK, params=parameters).status_code, 400)
        self.assertEqual(self.client.get(vibee.API, headers=self.headers, params=self.params).json(),
                         {"status": "verifying"})
        self.assertEqual(self.client.delete(vibee.API, headers=self.headers, params=self.params).json(),
                         {"status": "verifying"})
        landing = self.client.get(vibee.RETURN)
        self.assertIn("hobcrew://mcp/complete", landing.text)
        self.assertNotIn("private-code", landing.text)
        flow.mark_approved()
        flow.mark_worker_done()
        self.config.return_value = True
        self.verify.side_effect = ["access_required", "connected"]
        for status in ("access_required", "connected"):
            self.assertEqual(self.client.get(vibee.API, headers=self.headers, params=self.params).json(),
                             {"status": status})
        self.assertEqual(self.verify.await_args.args[0].name, PROFILE)
        self.assertEqual(self.verify.await_args.args[1], TABLE)

    def test_pending_connection_cannot_be_taken_over_and_can_retry(self):
        flow = self.start_oauth()
        other = {**self.headers, "x-test-user": "bob"}
        self.assertEqual(self.client.post(vibee.API, headers=other, params=self.params).json(),
                         {"status": "busy"})
        self.client.delete(vibee.API, headers=other, params=self.params)
        self.assertEqual(flow.snapshot()["status"], "authorization_required")
        self.client.delete(vibee.API, headers=self.headers, params=self.params)
        flow.mark_worker_done()
        self.assertEqual(self.client.get(vibee.API, headers=self.headers, params=self.params).json(),
                         {"status": "retry"})
        self.assertIsNot(self.start_oauth(), flow)

    def test_public_callback_does_not_change_profile_authentication(self):
        public_origin = "https://customer.example.test"
        with patch.dict(os.environ, {"HOBCREW_HANDOFF_PUBLIC_ORIGIN": public_origin}):
            def worker(flow, config):
                self.assertEqual(config["oauth"]["redirect_uri"], public_origin + vibee.CALLBACK)
                self.assertEqual(flow.redirect_uri, public_origin + vibee.CALLBACK)
                asyncio.run(flow.publish_authorization_url(AUTH_URL))

            with patch.object(vibee, "_run_flow", side_effect=worker):
                result = self.client.post(vibee.API, headers={**self.headers, "origin": public_origin},
                                          params=self.params)
            self.assertEqual(result.json()["authorization_url"], AUTH_URL)

    def test_link_from_chat_can_start_oauth_in_the_browser(self):
        self.assertEqual(self.client.get(vibee.PAGE).status_code, 401)
        cs = {**self.headers, "accept-language": "cs"}
        page = self.client.get(vibee.PAGE, headers=cs)
        self.assertIn('action="/browser-handoff/vibee-connect"', page.text)
        self.assertIn("Připojte Vibee k Hobs", page.text)
        self.assertNotIn(PROFILE, vibee._pending)
        self.assertEqual(self.client.post(vibee.PAGE, headers={**cs, "origin": "https://other.example"},
                                          follow_redirects=False).status_code, 403)

        def worker(flow, _config):
            asyncio.run(flow.publish_authorization_url(AUTH_URL))

        with patch.object(vibee, "_run_flow", side_effect=worker):
            started = self.client.post(vibee.PAGE, headers=cs, follow_redirects=False)
        self.assertEqual(started.status_code, 303)
        self.assertEqual(started.headers["location"], AUTH_URL)
        self.assertIn(vibee.PAGE, self.client.get(vibee.RETURN, headers=cs).text)

    def test_browser_sign_in_keeps_the_vibee_return_path(self):
        providers = {"providers": [{"name": "basic", "supports_password": True}]}
        with patch("hermes_cli.dashboard_auth.routes.api_auth_providers", new_callable=AsyncMock) as discovery:
            discovery.return_value = providers
            result = self.client.get(vibee.SIGN_IN, headers={"accept-language": "cs"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertIn("Přihlaste se do Hobs", result.text)
        self.assertIn(f'name="next" value="{vibee.PAGE}"', result.text)
        self.assertIn('action="/auth/password-login"', result.text)
        self.assertIn(vibee.ASSETS + "/sign-in.js", result.text)
        self.assertIn("script-src 'self'", result.headers["content-security-policy"])

    def test_style_assets_and_return_page_are_public_and_scoped(self):
        result = self.client.get(vibee.RETURN, headers={"accept-language": "cs"})
        self.assertIn("Ověřujeme připojení", result.text)
        self.assertIn(vibee.ASSETS + "/connect.css", result.text)
        self.assertIn(vibee.ASSETS + "/check-connection.js", result.text)
        self.assertIn(vibee.RETURN_STATUS, result.text)
        self.assertIn("style-src 'self'", result.headers["content-security-policy"])
        self.assertIn("script-src 'self'; connect-src 'self'", result.headers["content-security-policy"])
        for asset, kind in vibee.ASSET_FILES.items():
            response = self.client.get(f"{vibee.ASSETS}/{asset}")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["content-type"].startswith(kind))
        self.assertEqual(self.client.get(vibee.ASSETS + "/other.js").status_code, 404)

    def test_return_status_requires_session_and_reads_after_callback_finishes(self):
        flow = self.start_oauth()
        denied = self.client.get(vibee.RETURN_STATUS)
        self.assertEqual(denied.status_code, 401)
        self.verify.assert_not_awaited()

        callback = {"code": "code", "state": "test-state", "iss": vibee.ISSUER}
        self.client.get(vibee.CALLBACK, params=callback, follow_redirects=False)
        status = self.client.get(vibee.RETURN_STATUS, headers=self.headers)
        self.assertEqual(status.json(), {"status": "verifying"})
        self.verify.assert_not_awaited()

        flow.mark_approved()
        flow.mark_worker_done()
        self.config.return_value = True
        self.verify.return_value = "connected"
        status = self.client.get(vibee.RETURN_STATUS, headers=self.headers)
        self.assertEqual(status.json(), {"status": "connected"})
        self.assertEqual(status.headers["cache-control"], "no-store")
        self.verify.assert_awaited_once()

    def test_expired_callback(self):
        flow = self.start_oauth()
        vibee._pending[PROFILE].started -= vibee.MAX_AGE
        parameters = {"code": "code", "state": "test-state", "iss": vibee.ISSUER}
        self.assertEqual(self.client.get(vibee.CALLBACK, params=parameters).status_code, 410)
        self.assertEqual(flow.snapshot()["status"], "error")

    def test_archive_check_uses_the_installed_mcp_transport_and_result(self):
        from tools.mcp_oauth import HermesTokenStorage
        from tools.mcp_tool import sdk_httpx

        # Run the real SDK's transport and ClientSession against a read-only MCP fixture.
        httpx = sdk_httpx()
        calls = []

        async def respond(request):
            message = json.loads(await request.aread())
            method = message["method"]
            calls.append(method)
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "initialize":
                result = {"protocolVersion": message["params"]["protocolVersion"],
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "fixture", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": "query", "inputSchema": {"type": "object"}}]}
            else:
                self.assertEqual(method, "tools/call")
                self.assertEqual(message["params"]["name"], "query")
                self.assertEqual(message["params"]["arguments"]["table"], TABLE)
                result = {"content": [], "structuredContent": {"rows": []}, "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

        def client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

        sdk = SimpleNamespace(AsyncClient=client)
        manager = SimpleNamespace(get_or_build_provider=lambda *_: httpx.Auth())
        home = Path(os.environ["HOBCREW_HANDOFF_HOME"]) / "profiles" / PROFILE
        with patch.object(HermesTokenStorage, "get_tokens", new_callable=AsyncMock) as get_tokens, \
                patch("tools.mcp_oauth_manager.get_manager", return_value=manager), \
                patch("tools.mcp_tool.sdk_httpx", return_value=sdk):
            get_tokens.return_value = object()
            self.assertEqual(asyncio.run(self.actual_verify(home, TABLE)), "connected")
        self.assertEqual(calls[:2], ["initialize", "notifications/initialized"])
        self.assertEqual(calls.count("tools/call"), 1)

    def test_read_requires_a_successful_query_result(self):
        for text, error, expected in (("[]", False, True), ('{"error":"forbidden"}', False, False),
                                       ("[]", True, False), ("Permission denied", False, False)):
            result = SimpleNamespace(isError=error, structuredContent=None,
                                     content=[SimpleNamespace(type="text", text=text)])
            self.assertEqual(vibee._read_succeeded(result), expected)
