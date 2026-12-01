import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server import BadRequest, Installer


class MetricsAnswersTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.script = directory / "steps.sh"
        self.script.write_text('''
            case "$1" in
                inspect) exit 0 ;;
                setup)
                    test "$SETUP_METRICS_URL" = "https://monitor.example/report" &&
                    test "$SETUP_METRICS_KEY" = "example-test-key"
                    ;;
            esac
        ''')
        with patch("server.server_address", return_value=(None, False)):
            self.installer = Installer(self.script)

    def test_requires_an_https_address_and_key_together(self):
        for body in (
            {"metrics_url": "https://monitor.example/report"},
            {"metrics_key": "test-key"},
            {"metrics_url": "http://monitor.example/report", "metrics_key": "test-key"},
            {"metrics_url": "https://user:password@monitor.example/report", "metrics_key": "test-key"},
            {"metrics_url": "https://monitor.example/report", "metrics_key": "test\nkey"},
        ):
            with self.subTest(body=body), self.assertRaises(BadRequest):
                self.installer.answer(body)
        self.installer.answer({})
        self.assertEqual(self.installer.answers["metrics_key"], "")

    def test_provides_answers_privately_to_setup_and_forgets_the_key_afterwards(self):
        self.installer.answer({"metrics_url": "https://monitor.example/report", "metrics_key": "example-test-key"})
        self.assertNotIn("metrics_key", self.installer.state(0)["answers"])
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(self.installer._run_step(self.installer.steps[-1]))
        self.assertEqual(self.installer.answers["metrics_key"], "")
        self.assertNotIn("example-test-key", str(self.installer.state(0)))
