import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BOX = Path(__file__).resolve().parents[1]
if not (BOX / "lib/deploy.sh").is_file():
    BOX = Path("/opt/hobcrew-box")


class RestartTests(unittest.TestCase):
    def restart(self, ready_at, *, slow_probes=False, check_exit=0):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        check = root / "check.sh"
        check.write_text(f'#!/bin/sh\nprintf "check.sh %s\\n" "$*"\nexit {check_exit}\n')
        check.chmod(0o755)
        return subprocess.run(
            [
                "bash", "-u", "-c", """
source "$1"
REPO_DIR=$2
ready_at=$3
slow_probes=$4

# Unsetting SECONDS makes it an ordinary variable so the test controls time.
unset SECONDS
SECONDS=0
last_probe_limit=0
systemctl() { [ "$*" = 'restart hermes-docker.service' ]; }
sleep() { SECONDS=$((SECONDS + $1)); }
webapp_up() {
  last_probe_limit=$1
  if (( SECONDS >= ready_at )); then return 0; fi
  if (( slow_probes )); then SECONDS=$((SECONDS + $1)); fi
  return 1
}

restart_and_check
status=$?
printf 'elapsed=%s\nlast_probe_limit=%s\n' "$SECONDS" "$last_probe_limit"
exit "$status"
""",
                "test-restart", str(BOX / "lib/deploy.sh"), str(root),
                str(ready_at), str(int(slow_probes)),
            ],
            capture_output=True, text=True, timeout=5,
        )

    def test_runs_health_check_when_webapp_answers_after_five_minutes(self):
        result = self.restart(420)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check.sh --quiet\nelapsed=440\n", result.stdout)

    def test_unresponsive_webapp_includes_probe_time_in_ten_minute_limit(self):
        result = self.restart(601, slow_probes=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "elapsed=600\nlast_probe_limit=2\n")

    def test_propagates_failed_health_check(self):
        result = self.restart(0, check_exit=7)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("check.sh --quiet\n", result.stdout)


class GitDeployTests(unittest.TestCase):
    def deploy(self, changed):
        """Run the real deploy script for a commit that changes one file."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        origin, server, tools = root / "origin", root / "server", root / "bin"
        for name in ("deploy", "lib", "monitor"):
            shutil.copytree(BOX / name, origin / name, ignore=shutil.ignore_patterns("__pycache__"))
        script = origin / "deploy/hermes-deploy.sh"
        script.write_text(script.read_text().replace("/run/", f"{root}/").replace("/var/lib/", f"{root}/"))
        for name in ("install.sh", "check.sh"):
            (origin / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{root}/steps"\n')
            (origin / name).chmod(0o755)
        tools.mkdir()
        for name, body in {"docker": "exit 0", "flock": "exit 0", "sleep": "exit 0", "curl": "printf 200",
                           "systemctl": f'echo "systemctl $*" >> "{root}/steps"'}.items():
            (tools / name).write_text(f"#!/bin/sh\n{body}\n")
            (tools / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.test",
               "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.test"}

        def git(*args):
            subprocess.run(["git", *args], env=env, check=True, capture_output=True)

        git("init", "-q", "-b", "master", str(origin))
        git("-C", str(origin), "add", "-A")
        git("-C", str(origin), "commit", "-qm", "deployed")
        git("clone", "-q", str(origin), str(server))
        (origin / changed).parent.mkdir(parents=True, exist_ok=True)
        (origin / changed).write_text("changed\n")
        git("-C", str(origin), "add", "-A")
        git("-C", str(origin), "commit", "-qm", "change")
        result = subprocess.run(["bash", "deploy/hermes-deploy.sh"], cwd=server, env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((server / changed).read_text(), "changed\n")
        return (root / "steps").read_text().splitlines()

    def test_changes_copied_into_the_image_rebuild_and_restart(self):
        for changed in ("plugins/hobcrew_secrets/__init__.py", "docker/extract.sh"):
            with self.subTest(changed):
                self.assertEqual(self.deploy(changed), [
                    "install.sh ", "systemctl restart hermes-docker.service", "check.sh --quiet"])

    def test_documentation_neither_builds_nor_restarts(self):
        self.assertEqual(self.deploy("docs/server.md"), ["install.sh --no-build"])
