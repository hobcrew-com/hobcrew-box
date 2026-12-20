import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from monitor import maintenance as m


class MaintenanceTest(unittest.TestCase):
    def test_thresholds(self):
        for percent in (0, 69):
            self.assertEqual(m.commands(percent), [])
        for percent in (70, 79):
            self.assertEqual(m.commands(percent), [["docker", "builder", "prune", "-af", "--filter", "until=48h"]])
        for percent in (80, 85, 90, 100):
            self.assertEqual(m.commands(percent), [["docker", "builder", "prune", "-af"], ["apt-get", "clean"]])

    def test_reports_net_space_and_never_touches_volumes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, "STATE", Path(tmp) / "last.json"), \
                patch.object(m, "measure", side_effect=[{1: (89, 42)}, {1: (77, 51)}]), \
                patch.object(subprocess, "run") as call:
            self.assertEqual(m.run(tmp, "scheduled"), 0)
            self.assertEqual([c.args[0] for c in call.call_args_list], m.commands(89))
            self.assertEqual(json.loads(m.STATE.read_text())["freed"], 9)
            self.assertEqual(m.STATE.stat().st_mode & 0o777, 0o600)

    def test_reserved_space_and_separate_data_disk(self):
        for phase, free, percent, result in [
            ("pull", 8, 60, 1), ("cached", 8, 60, 0), ("pull", 9, 60, 0),
            ("verify", 2, 60, 1), ("verify", 4, 84, 0), ("verify", 4, 85, 1),
        ]:
            with patch.object(subprocess, "run"), patch.object(m, "save"), patch.object(m, "usage", return_value=(60, free * m.GIB)), \
                    patch.object(m, "measure", return_value={1: (60, free * m.GIB), 2: (percent, 5 * m.GIB)}):
                self.assertEqual(m.run("/data", phase), result)

    def test_pressure_after_pull_retries_cleanup_before_refusing_update(self):
        with patch.object(m, "measure", side_effect=[{1: (89, 4 * m.GIB)}, {1: (77, 8 * m.GIB)}]), \
                patch.object(m, "usage", return_value=(77, 8 * m.GIB)), patch.object(m, "save") as save, \
                patch.object(subprocess, "run") as call:
            self.assertEqual(m.run("/data", "verify"), 0)
            self.assertEqual([c.args[0] for c in call.call_args_list], m.commands(89))
            self.assertEqual(save.call_args.args[0]["percent"], 77)

    def test_update_tries_images_only_if_cache_cleanup_does_not_make_enough_room(self):
        samples = [{1: (84, 7 * m.GIB)}, {1: (83, 8 * m.GIB)}, {1: (67, 13 * m.GIB)}]
        keep = ("box:current", "box:target")
        with patch.object(m, "measure", side_effect=samples), \
                patch.object(m, "usage", side_effect=[(84, 7 * m.GIB), (83, 8 * m.GIB), (67, 13 * m.GIB)]), \
                patch.object(subprocess, "run"), patch.object(m, "clean_box_images") as clean, patch.object(m, "save") as save:
            self.assertEqual(m.run("/data", "pull", keep), 0)
            clean.assert_called_once_with(keep)
            self.assertEqual(save.call_args.args[0]["freed"], 6 * m.GIB)

    def test_image_cleanup_protects_active_stopped_and_cached_target_images(self):
        images = ["sha256:a box:current", "sha256:a box:alias", "sha256:b box:target",
                  "sha256:b box:target-alias", "sha256:c box:stopped", "sha256:d box:unused"]
        with patch.object(m, "docker_lines", side_effect=[images, ["running", "stopped"], ["sha256:a", "sha256:c"]]) as docker, \
                patch.object(subprocess, "run") as call:
            m.clean_box_images(("box:current", "box:target"))
            self.assertIn("label=" + m.BOX_SOURCE, docker.call_args_list[0].args)
            self.assertIn("--all", docker.call_args_list[1].args)
            self.assertEqual(call.call_args.args[0], ["docker", "image", "rm", "box:unused"])

    def test_failed_cleanup_is_reported_even_when_space_is_sufficient(self):
        with patch.object(m, "measure", return_value={1: (72, 10 * m.GIB)}), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 180)), \
                patch.object(m, "save") as save:
            self.assertEqual(m.run("/data", "scheduled"), 1)
            self.assertTrue(save.call_args.args[0]["failed"])

    def test_timer_skips_during_backup_or_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, "UPDATE", Path(tmp) / "u"), \
                patch.object(m, "BACKUP", Path(tmp) / "b"), patch.object(sys, "argv", ["task", "/", "scheduled"]), \
                patch.object(m, "run") as run:
            for path in (m.UPDATE, m.BACKUP):
                with path.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertEqual(m.main(), 75)
            run.assert_not_called()

    def test_update_stops_before_backup_or_restart(self):
        # Exercise the actual shell orchestration with an isolated fake host.
        for fail_at in ("pull", "verify"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in ("lib", "monitor"):
                    shutil.copytree(name, root / name)
                (root / "update.sh").write_text(Path("update.sh").read_text().replace("/run/", tmp + "/"))
                (root / "release.env").write_text("HOBCREW_BOX_IMAGE=example/box:1.0.0\nHERMES_VERSION=v1\n")
                (root / "monitor/maintenance.py").write_text(
                    'import sys\nprint(sys.argv[2],file=open("steps","a"))\nsys.exit(sys.argv[2]==' + repr(fail_at) + ')')
                for name, body in {"docker": 'echo "docker $1" >>steps; [ "$1" != image ]',
                                   "systemctl": "echo systemctl >>steps; exit 1",
                                   "curl": "exit 1", "id": "echo 0"}.items():
                    tool = root / name
                    tool.write_text("#!/bin/sh\n" + body + "\n")
                    tool.chmod(0o755)
                result = subprocess.run(["bash", "update.sh", "--to", "1.0.1"], cwd=root,
                                        env={**os.environ, "PATH": tmp + ":" + os.environ["PATH"]},
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 1, result)
                steps = (root / "steps").read_text().splitlines()
                self.assertIn(fail_at, steps)
                self.assertEqual("docker pull" in steps, fail_at == "verify")
                self.assertNotIn("systemctl", steps)
