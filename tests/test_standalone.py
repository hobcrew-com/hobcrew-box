"""The self-hosted path must work without the managed release service."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from plugins import hobcrew_push, hobcrew_secrets

ROOT = Path(__file__).resolve().parents[1]


class StandaloneTest(unittest.TestCase):
    def test_push_is_opt_in(self):
        for config in ({}, {"HOBCREW_PUSH_URL": "https://relay.example.org/push/v1/approval"}):
            context = Mock()
            with patch.dict(os.environ, config, clear=True), patch.object(hobcrew_push, "_enqueue") as enqueue:
                hobcrew_push.register(context)
                context.register_hook.assert_not_called()
                enqueue.assert_not_called()

    def test_secret_requests_use_local_instructions_unless_a_link_is_configured(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch.object(
            hobcrew_secrets, "store", hobcrew_secrets.Store(tmp + "/absent")
        ):
            request = {"action": "request", "name": "APP_TOKEN"}
            local = json.loads(hobcrew_secrets._tool(request))
            self.assertNotIn("link", local)
            self.assertIn("instance/secrets/apps/apps.enc.yaml", local["message"])
            self.assertNotIn("hobcrew.com", hobcrew_secrets.SCHEMA["description"] + local["message"])
            os.environ["HOBCREW_SECRETS_URL"] = "https://owner.example.test/secrets"
            managed = json.loads(hobcrew_secrets._tool(request))
            self.assertEqual(managed["link"], "https://owner.example.test/secrets?name=APP_TOKEN")

    def test_reserved_names_are_refused_before_the_owner_enters_a_value(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch.object(
            hobcrew_secrets, "store", hobcrew_secrets.Store(tmp + "/absent")
        ), patch.object(hobcrew_secrets, "blocked_names", side_effect=lambda names: set(names) & {"GITHUB_TOKEN"}):
            for url in (None, "https://owner.example.test/secrets"):
                if url:
                    os.environ["HOBCREW_SECRETS_URL"] = url
                refused = json.loads(hobcrew_secrets._tool({"action": "request", "name": "GITHUB_TOKEN"}))
                self.assertEqual(list(refused), ["error"])
                login = json.loads(hobcrew_secrets._tool(
                    {"action": "request", "kind": "login", "name": "GITHUB_TOKEN"}))
                self.assertNotIn("error", login)

    def test_local_compose_defaults(self):
        raw = subprocess.check_output(
            ["docker", "compose", "--env-file", "/dev/null", "-f", str(ROOT / "compose.yaml"),
             "config", "--format", "json"],
            env={"PATH": os.environ["PATH"], "HERMES_DOMAIN": "box.example.test"},
        )
        gateway = json.loads(raw)["services"]["gateway"]
        self.assertEqual(gateway["image"], "hermes-agent-local")
        self.assertIn("build", gateway)
        self.assertFalse(any(key.startswith(("HOBCREW_PUSH_", "SETUP_METRICS_", "RELEASE_"))
                             for key, value in gateway["environment"].items() if value))
        self.assertNotIn("hobcrew.com", raw.decode().lower())

    @unittest.skipUnless(os.geteuid() == 0, "update.sh requires root on Linux")
    def test_update_check_needs_only_public_registry(self):
        # A synthetic registry makes this repeatable even for a fork, offline.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in ["update.sh", "monitor/notify.sh", "lib/deploy.sh"]:
                (root / path).parent.mkdir(exist_ok=True)
                shutil.copy(ROOT / path, root / path)
            release = "HOBCREW_BOX_IMAGE=ghcr.io/example/self-host:1.2.3\nHERMES_VERSION=v1.0.3\n"
            (root / "release.env").write_text(release)
            (root / "curl").write_text("""#!/bin/bash
echo "${!#}" >> requests
case "${!#}" in
  'https://ghcr.io/token?scope=repository:example/self-host:pull') echo '{"token":"fixture"}' ;;
  'https://ghcr.io/v2/example/self-host/tags/list?n=10000')
    echo '{"tags":["1","1.2.3","1.2.4","1.3.0-rc.1","2.0.0"]}' ;;
  *) exit 1 ;;
esac
""")
            (root / "curl").chmod(0o755)
            (root / "docker").write_text("#!/bin/sh\nexit 1\n")
            (root / "docker").chmod(0o755)
            result = subprocess.run(
                ["bash", "update.sh", "--check", "--json"], cwd=root,
                env={"PATH": f"{root}:/usr/bin:/bin:/usr/local/bin"}, timeout=15, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 10, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["to"], "1.2.4")
            self.assertEqual(len((root / "requests").read_text().splitlines()), 2)
            self.assertEqual((root / "release.env").read_text(), release)
