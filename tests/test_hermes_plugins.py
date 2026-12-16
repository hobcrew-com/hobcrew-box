"""Check the plugins installed in the Box image with Hermes' own helpers."""

import unittest
from unittest.mock import patch

import httpx

from plugins.hobcrew.secrets import blocked_names
from plugins.web.hobcrew_box.provider import HobCrewBoxWebProvider


class HermesPluginTests(unittest.TestCase):
    def test_reserved_names_are_filtered_without_blocking_app_variables(self):
        names = {"OPENAI_API_KEY", "GITHUB_TOKEN", "MY_APP_SETTING"}
        self.assertEqual(blocked_names(names), {"OPENAI_API_KEY", "GITHUB_TOKEN"})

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
