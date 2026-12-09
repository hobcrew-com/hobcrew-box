from pathlib import Path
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
