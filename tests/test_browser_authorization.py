"""Integration tests with an installed app and a simulated provider."""
from concurrent.futures import ThreadPoolExecutor
from html import unescape
import json
import os
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request, HTTPException
from fastapi.testclient import TestClient
import httpx

from hobcrew_browser_handoff import authorization as auth, routes, state

ORIGIN = "https://crew.example.test"
SPEC = {"label": "Example", "authorize": "https://example.test/authorize",
        "token": "https://example.test/token", "redirect": "http://localhost:1"}
FOLDER = "shared/planner/calendar-auth"


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOBCREW_HANDOFF_HOME=str(self.home),
                                     HOBCREW_HANDOFF_ORIGIN=ORIGIN, HOBCREW_HANDOFF_PUBLIC_ORIGIN=""))
        directory = self.home / FOLDER
        directory.mkdir(parents=True)
        providers = self.home / "providers.json"
        providers.write_text(json.dumps({"example": SPEC, "bad": {**SPEC, "token": "http://evil.test"}}))
        self.enterContext(patch.dict(auth.PROVIDERS, auth._providers(providers)))
        self.client_file = directory / "example_client_secret.json"
        self.client_file.write_text(json.dumps({"installed": {"client_id": "id", "client_secret": "private",
                                                              "token_uri": SPEC["token"]}}))
        self.token = directory / "example_token.json"
        self.token.write_text(json.dumps({"client_id": "id", "scopes": ["read", "write"]}))
        self.url = auth.issue(self.home, "example", FOLDER)
        self.ident = self.url.split("/")[-1]
        self.path = f"/api/browser-handoff/{self.ident}/authorize"
        self.headers = {"origin": ORIGIN, "x-test-user": "alice", "content-type": "text/plain"}
        app = self.app = FastAPI()
        app.state.auth_required = True
        app.state.ui_surface = "webapp"

        @app.middleware("http")
        async def authenticate(request: Request, call_next):
            request.state.session = SimpleNamespace(provider="basic", issuer="", org_id="",
                                                    user_id=request.headers.get("x-test-user"))
            return await call_next(request)

        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN))

    def open(self):
        page = self.client.get(self.url, headers=self.headers)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertNotIn("private", page.text)
        url = unescape(re.search('href="(https://example.test/authorize[^"]+)"', page.text)[1])
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["scope"], ["read write"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        return SPEC["redirect"] + "/?code=secret-code&state=" + query["state"][0]

    def post(self, value, **headers):
        return self.client.post(self.path, headers={**self.headers, **headers}, content=value)

    def test_scoped_one_time_exchange(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertEqual(auth.issue(self.home, "example", FOLDER), self.url)
        value = self.open()
        self.assertEqual(self.post(value, origin="https://other.test").status_code, 403)
        self.assertEqual(self.post(value, **{"x-test-user": "other"}).status_code, 403)
        self.assertEqual(self.post("a" * 17000).status_code, 413)
        for invalid in [value + "x", value.replace("localhost", "attacker"), value + "&code=x",
                        value.replace(":1/", ":2/"), value.replace("/?", "/other?"), "code"]:
            self.assertEqual(self.post(invalid).status_code, 400)
        result = {"access_token": "access", "refresh_token": "refresh", "expires_in": 3600, "scope": "read"}
        with patch.object(httpx.Client, "post", autospec=True) as send:
            # Patch only the exchange, preserving TestClient's own POST.
            send.return_value = httpx.Response(200, json=result, request=httpx.Request("POST", SPEC["token"]))
            response = self.client.request("POST", self.path, headers=self.headers, content=value)
            self.assertEqual(send.call_args.args[1], SPEC["token"])
            self.assertEqual(send.call_args.kwargs["data"]["code"], "secret-code")
        self.assertEqual(response.json(), {"status": "completed"})
        self.assertEqual(json.loads(self.token.read_text())["scopes"], ["read"])
        self.assertEqual(self.token.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.post(value).status_code, 410)
        self.assertNotIn(b"secret-code", (self.home / ".browser-handoff/requests.sqlite3").read_bytes())

    def test_concurrent_submission_and_rejection(self):
        value = self.open().encode()
        owner = auth._flows[self.ident][1]
        original = self.token.read_bytes()

        def submit(_):
            try:
                auth.finish(self.ident, owner, value)
            except HTTPException as error:
                return error.status_code

        with patch.object(auth, "_exchange", side_effect=ValueError("secret-code")) as exchange:
            with ThreadPoolExecutor(4) as pool:
                self.assertEqual(sorted(pool.map(submit, range(4))), [410, 410, 410, 502])
            exchange.assert_called_once()
        self.assertEqual(self.token.read_bytes(), original)
        self.assertNotEqual(auth.issue(self.home, "example", FOLDER), self.url)

    def test_reject_changed_config_expiry_and_unsafe_paths(self):
        self.assertNotIn("bad", auth.PROVIDERS)
        for folder in ("/tmp", "../profiles/x", "shared/../x", "profiles/bob", FOLDER + "/"):
            self.assertIsNone(auth.issue(self.home, "example", folder))
        with patch.dict(os.environ, HOBCREW_HANDOFF_ORIGIN=""):
            self.assertIsNone(auth.issue(self.home, "example", FOLDER))
        value = self.open()
        self.client_file.write_text(self.client_file.read_text().replace("example.test", "attacker.test"))
        self.assertEqual(self.post(value).status_code, 410)
        self.assertIsNone(auth.issue(self.home, "example", FOLDER))
        with patch.object(time, "time", return_value=time.time() + state.LINK_TTL + 1):
            self.assertIsNone(auth.lookup(self.ident))

    def test_tool_announces_only_a_locator_and_observes_completion(self):
        from hobcrew_browser_handoff import tool

        def approve(ids, link):
            self.assertEqual(link, self.url)
            self.assertEqual(ids, ("conversation", "session"))
            with patch.object(auth, "_exchange", return_value={"token": "private-token"}):
                self.assertEqual(self.post(self.open()).status_code, 200)
            return True

        with (patch("hermes_constants.get_hermes_home", return_value=self.home),
              patch.object(tool, "_announce", side_effect=approve)):
            result = tool.handle({"reason": "Renew", "renew_app": "example", "auth_folder": FOLDER},
                                 conversation_id="conversation", session_id="session")
        self.assertEqual(json.loads(result)["status"], "completed")
        for value in ("private-token", "secret-code", "private", self.url):
            self.assertNotIn(value, result)

    def test_google_workspace_existing_grant(self):
        directory = self.token.parent
        self.client_file.rename(directory / "google_client_secret.json")
        client = directory / "google_client_secret.json"
        client.write_text(client.read_text().replace(SPEC["token"], auth.PROVIDERS["google"]["token"]))
        self.token.rename(directory / "google_token.json")
        link = auth.issue(self.home, "google", FOLDER)
        page = self.client.get(link, headers=self.headers)
        self.assertIn("https://accounts.google.com/o/oauth2/v2/auth?", page.text)
        self.assertIn("access_type=offline", page.text)
        self.assertNotIn("private", page.text)
        auth.cancel(link.split("/")[-1])
        self.assertEqual(self.client.get(link, headers=self.headers).status_code, 410)

    def test_denial_never_exchanges_a_code(self):
        value = self.open()
        original = self.token.read_bytes()
        with patch.object(auth, "_exchange") as exchange:
            self.assertEqual(self.post(value.replace("code=secret-code", "error=access_denied")).status_code, 409)
            self.assertEqual(self.post(value).status_code, 410)
            exchange.assert_not_called()
        self.assertEqual(self.token.read_bytes(), original)
        self.assertEqual(auth.lookup(self.ident)["status"], "cancelled")

    def test_assets_and_localization_require_sign_in(self):
        for name in ("authorization.js", "authorization.css"):
            path = "/browser-handoff/assets/" + name
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, headers=self.headers).status_code, 200)
        page = self.client.get(self.url, headers={**self.headers, "accept-language": "cs-CZ"})
        self.assertIn('lang="cs"', page.text)
        self.assertIn("Obnovit připojení", page.text)
        self.assertIn('type="password"', page.text)
        self.assertNotIn("style=", page.text)
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])

    def test_token_change_during_exchange_does_not_overwrite_new_credentials(self):
        value = self.open()

        def renew(*args):
            payload = json.loads(self.token.read_bytes())
            self.token.write_text(json.dumps({**payload, "token": "concurrent-refresh"}))
            return {"token": "obsolete"}

        with patch.object(auth, "_exchange", side_effect=renew):
            self.assertEqual(self.post(value).status_code, 410)
        self.assertEqual(json.loads(self.token.read_bytes())["token"], "concurrent-refresh")

    def test_token_endpoint_failure_and_missing_refresh_preserve_original(self):
        original = self.token.read_bytes()
        for status, payload in [(302, {}), (400, {"error": "invalid_grant"}),
                                (200, {"access_token": "access", "expires_in": 60})]:
            with self.subTest(status=status):
                value = self.open()
                with patch.object(httpx.Client, "post", autospec=True) as send:
                    send.return_value = httpx.Response(status, json=payload, request=httpx.Request("POST", SPEC["token"]))
                    response = self.client.request("POST", self.path, headers=self.headers, content=value)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(self.token.read_bytes(), original)
                self.assertNotIn("secret-code", response.text)
                self.url = auth.issue(self.home, "example", FOLDER)
                self.ident = self.url.split("/")[-1]
                self.path = f"/api/browser-handoff/{self.ident}/authorize"

    @unittest.skipUnless(os.getenv("HOBCREW_TEST_AUTH_UI"), "optional Playwright browser checks")
    def test_mobile_and_desktop(self):
        from playwright.sync_api import sync_playwright

        def handle(route):
            request = route.request
            if not request.url.startswith(ORIGIN + "/"):
                route.abort()
                return
            response = self.client.request(request.method, request.url,
                                           headers={**request.headers, "x-test-user": "alice",
                                                    "accept-language": "cs"},
                                           content=request.post_data_buffer)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
            for width in (360, 1366):
                page = browser.new_page(viewport={"width": width, "height": 780})
                page.route("**/*", handle)
                page.goto(self.url)
                self.assertTrue(page.locator("button").is_disabled())
                page.locator("input").fill("invalid")
                page.locator("button").click()
                page.get_by_text("Vložte celou adresu", exact=False).wait_for(timeout=3000)
                self.assertEqual(page.locator("input").input_value(), "")
                page.locator("input").fill(self.open())
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                with patch.object(auth, "_exchange", return_value=json.loads(self.token.read_bytes())):
                    page.locator("button").click()
                    page.get_by_text("Připojení obnoveno").wait_for(timeout=3000)
                self.assertEqual(page.locator("input").count(), 0)
                page.close()
                self.url = auth.issue(self.home, "example", FOLDER)
            browser.close()
