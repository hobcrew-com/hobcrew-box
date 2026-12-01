import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from monitor import metrics


class MetricsTest(unittest.TestCase):
    def test_requires_both_settings_and_writes_private_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hobcrew" / "metrics.json"
            for settings in ({}, {"SETUP_METRICS_KEY": "key"}, {"SETUP_METRICS_URL": "https://collector.example"}):
                with patch.dict(os.environ, settings, clear=True), self.assertRaises(ValueError):
                    metrics.configure(path)
                self.assertFalse(path.exists())
            with patch.dict(os.environ, {
                "SETUP_METRICS_URL": "https://collector.example/v1/metrics",
                "SETUP_METRICS_KEY": "crew.key",
            }, clear=True):
                metrics.configure(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), {
                "url": "https://collector.example/v1/metrics", "token": "crew.key",
            })

    def test_rejects_plaintext_and_urls_with_credentials(self):
        for url in ("http://collector.example", "https://user@collector.example", "https://", "https://collector.example:99x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                metrics.credentials(url, "key")
        with self.assertRaises(ValueError):
            metrics.credentials("https://collector.example", "key\r\nheader")

    def test_sends_measurement_and_keeps_pilot_payload_compatible(self):
        sample = {"cpuPercent": 12}
        self.assertEqual(metrics.payload(sample, {"crewId": "crew", "serverId": 10}),
                         {"measurement": sample, "crewId": "crew", "serverId": 10})
        with patch.object(metrics.urllib.request, "build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.status = 204
            self.assertTrue(metrics.send("https://collector.example/metrics", "key", metrics.payload(sample, {})))
            request = build.return_value.open.call_args.args[0]
            self.assertIsInstance(build.call_args.args[0], metrics.NoRedirect)
            self.assertEqual(request.get_header("Authorization"), "Bearer key")
            self.assertEqual(json.loads(request.data), {"measurement": sample})
            self.assertIsNone(metrics.NoRedirect().redirect_request())

    def test_retries_temporary_failure_and_never_follows_a_redirect(self):
        with patch.object(metrics.urllib.request, "build_opener") as build, patch.object(metrics.time, "sleep"):
            opener = build.return_value
            opener.open.side_effect = urllib.error.HTTPError("", 503, "", {}, None)
            self.assertFalse(metrics.send("https://collector.example/metrics", "key", {}))
            self.assertEqual(opener.open.call_count, 3)
            opener.open.reset_mock()
            opener.open.side_effect = urllib.error.HTTPError("", 307, "", {}, None)
            self.assertFalse(metrics.send("https://collector.example/metrics", "key", {}))
            self.assertEqual(opener.open.call_count, 1)

    def test_cpu_uses_same_boot_and_current_interval(self):
        before = {"boot": "a", "at": 300, "idle": 100, "total": 200}
        after = {"boot": "a", "at": 600, "idle": 180, "total": 300}
        self.assertEqual(metrics.cpu_percent(before, after), 20)
        self.assertIsNone(metrics.cpu_percent(None, after))
        self.assertIsNone(metrics.cpu_percent(before, dict(after, boot="b")))
        self.assertIsNone(metrics.cpu_percent(before, dict(after, at=900)))
