"""Check the plugins installed in the Box image with Hermes' own helpers."""

import json
import os
import unittest
from unittest.mock import patch

import httpx

from plugins.hobcrew.secrets import _tool, blocked_names
from plugins.web.hobcrew_box.provider import HobCrewBoxWebProvider


class HermesPluginTests(unittest.TestCase):
    def test_reserved_names_are_filtered_without_blocking_app_variables(self):
        names = {"OPENAI_API_KEY", "GITHUB_TOKEN", "MY_APP_SETTING"}
        self.assertEqual(blocked_names(names), {"OPENAI_API_KEY", "GITHUB_TOKEN"})

    def test_reserved_name_cannot_be_requested(self):
        with patch.dict(os.environ, {"HOBCREW_SECRETS_URL": "https://owner.example.test/secrets"}):
            refused = json.loads(_tool({"action": "request", "kind": "env", "name": "GITHUB_TOKEN"}))
            allowed = json.loads(_tool({"action": "request", "kind": "env", "name": "ACME_GITHUB_TOKEN"}))
        self.assertNotIn("link", refused)
        self.assertIn("ACME_GITHUB_TOKEN", refused["error"])
        self.assertEqual(allowed["link"], "https://owner.example.test/secrets?name=ACME_GITHUB_TOKEN&kind=env")

    def test_extract_uses_the_guarded_client_for_redirects(self):
        url = "https://example.test/start"

        def respond(request):
            if request.url.path == "/start":
                return httpx.Response(302, headers={"Location": "/page"})
            return httpx.Response(200, text="Example page")

        def client(**kwargs):
            return httpx.Client(transport=httpx.MockTransport(respond), **kwargs)

        with patch("utils.url_safety.create_ssrf_safe_client", side_effect=client) as factory:
            page, = HobCrewBoxWebProvider().extract([url])
        factory.assert_called_once()
        self.assertEqual(page["url"], "https://example.test/page")
        self.assertEqual(page["content"], "Example page")
        self.assertEqual(page["metadata"]["sourceURL"], url)
