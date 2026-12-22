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
        keep = ("box:1.0.0", "box:1.0.1")
        with patch.object(m, "image_store", return_value="/images"), patch.object(m, "measure", side_effect=samples), \
                patch.object(m, "usage", side_effect=[(84, 7 * m.GIB), (83, 8 * m.GIB), (67, 13 * m.GIB)]), \
                patch.object(subprocess, "run"), patch.object(m, "clean_box_images") as clean, patch.object(m, "save") as save:
            self.assertEqual(m.run("/data", "pull", keep), 0)
            clean.assert_called_once_with(keep)
            self.assertEqual(save.call_args.args[0]["freed"], 6 * m.GIB)

    def test_image_cleanup_protects_active_stopped_and_cached_target_images(self):
        images = ["sha256:a box:1.10.0", "sha256:a box:1.1.0", "sha256:b box:2.0.0",
                  "sha256:b box:1.2.0", "sha256:c box:1.3.0", "sha256:d box:1.9.0"]
        rows = [images, ["running", "stopped"], ["sha256:a", "sha256:c"],
                ['sha256:d ["box@sha256:abc"] {"org.opencontainers.image.version":"1.9.0"}']]
        with patch.object(m, "docker_lines", side_effect=rows) as docker, patch.object(subprocess, "run") as call:
            m.clean_box_images(("box:1.10.0", "box:2.0.0"))
            self.assertIn("label=" + m.BOX_SOURCE, docker.call_args_list[0].args)
            self.assertIn("--all", docker.call_args_list[1].args)
            self.assertEqual(docker.call_args_list[-1].args[4:], ("box:1.9.0",))
            self.assertEqual(call.call_args.args[0], ["docker", "image", "rm", "box:1.9.0"])

    def test_timer_removes_old_releases_before_reporting_a_full_disk(self):
        full, freed = (88, 4 * m.GIB), (75, 9 * m.GIB)
        with patch.object(m, "image_store", return_value="/images"), \
                patch.object(m, "measure", side_effect=[{1: full}, {1: full}, {1: freed}]), \
                patch.object(m, "usage", return_value=full), patch.object(subprocess, "run"), \
                patch.object(m, "save") as save, patch.object(m, "clean_box_images") as clean:
            self.assertEqual(m.run("/data", "scheduled", ["box:1.0.0"]), 0)
            clean.assert_called_once_with(["box:1.0.0"])
            self.assertEqual(save.call_args.args[0]["freed"], 5 * m.GIB)

    def test_timer_keeps_old_releases_while_there_is_room(self):
        with patch.object(m, "image_store", return_value="/images"), \
                patch.object(m, "measure", return_value={1: (84, 6 * m.GIB)}), \
                patch.object(m, "usage", return_value=(84, 6 * m.GIB)), patch.object(subprocess, "run"), \
                patch.object(m, "save"), patch.object(m, "clean_box_images") as clean:
            self.assertEqual(m.run("/data", "scheduled", ["box:1.0.0"]), 0)
            clean.assert_not_called()

    def test_timer_finds_the_installed_image_and_skips_local_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "instance").mkdir()
            env, release = root / "instance/.env", root / "release.env"
            env.write_text("HERMES_DOMAIN=box.example.test\n")
            self.assertIsNone(m.installed_image(root))
            release.write_text("HOBCREW_BOX_IMAGE=box:1.0.0\nHERMES_VERSION=v1\n")
            self.assertEqual(m.installed_image(root), "box:1.0.0")
            env.write_text("HOBCREW_BOX_IMAGE=mirror/box:1.0.1\n")
            self.assertEqual(m.installed_image(root), "mirror/box:1.0.1")
        for image, keep in ((None, []), ("box:1.0.0", ["box:1.0.0"])):
            with tempfile.TemporaryDirectory() as tmp, patch.object(m, "UPDATE", Path(tmp) / "u"), \
                    patch.object(m, "BACKUP", Path(tmp) / "b"), patch.object(sys, "argv", ["task", "/", "scheduled"]), \
                    patch.object(m, "installed_image", return_value=image), patch.object(m, "run", return_value=0) as run:
                self.assertEqual(m.main(), 0)
                run.assert_called_once_with("/", "scheduled", keep)

    def test_only_older_matching_releases_on_the_image_disk_are_removed(self):
        repo = "registry:5000/team/box"
        tags = ["1.10.0", "2.0.0", "local", "latest", "1", "1.2", "1.0.0-rc.1", "01.0.0",
                "1.9.0", "1.8.0", "1.7.0", "1.6.0", "1.5.0", "<none>"]
        images = [f"sha256:{i} {repo}:{tag}" for i, tag in enumerate(tags)] + ["sha256:x custom/box:1.0.0"]
        rows = [["[]", "/images"], images, [],
                ['sha256:8 ["registry:5000/team/box@sha256:abc"] {"org.opencontainers.image.version":"1.9.0"}',
                 'sha256:9 ["registry:5000/team/box@sha256:def"] null',
                 'sha256:10 ["registry:5000/team/box@sha256:aaa"] {"org.opencontainers.image.version":"1.0.0"}',
                 'sha256:11 [] {"org.opencontainers.image.version":"1.6.0"}',
                 'sha256:12 ["custom/box@sha256:bbb"] {"org.opencontainers.image.version":"1.5.0"}']]
        low = (64, 2 * m.GIB)
        with patch.object(m, "measure", side_effect=[{1: low}, {1: low}, {1: (44, 5 * m.GIB)}]), \
                patch.object(m, "usage", return_value=low) as usage, patch.object(m, "save"), \
                patch.object(m, "docker_lines", side_effect=rows) as docker, patch.object(subprocess, "run") as call:
            self.assertEqual(m.run("/data", "scheduled", [repo + ":1.10.0"]), 0)
            usage.assert_called_once_with("/images")
            self.assertEqual(docker.call_args_list[-1].args[4:], tuple(repo + ":" + t for t in tags[8:13]))
            self.assertEqual(call.call_args.args[0], ["docker", "image", "rm", repo + ":1.9.0"])

    def test_ambiguous_installed_version_disables_removal(self):
        with patch.object(m, "docker_lines") as docker:
            for ref in ("box:latest", "box:1", "box:1.0.0-rc.1", "box@sha256:abc", "box", "box:1.0.0@sha256:abc"):
                m.clean_box_images([ref])
            docker.assert_not_called()

    def test_full_separate_disk_does_not_cost_a_rollback(self):
        healthy = (50, 20 * m.GIB)
        for phase in ("scheduled", "pull", "cached", "verify"):
            for other in ((85, 6 * m.GIB), (60, 2 * m.GIB)):
                with self.subTest(phase=phase, other=other), patch.object(m, "save"), \
                        patch.object(m, "measure", return_value={1: healthy, 2: other}), \
                        patch.object(m, "docker_lines", return_value=['[["driver-type","io.containerd.snapshotter.v1"]]', "/docker"]), \
                        patch.object(subprocess, "check_output", return_value="version = 3\nroot = '/images'\n[plugins]"), \
                        patch.object(m, "usage", return_value=healthy) as usage, patch.object(subprocess, "run"), \
                        patch.object(m, "clean_box_images") as clean:
                    result = m.run("/data", phase, ["box:1.0.0"])
                    self.assertEqual(result, int(phase != "scheduled" or other[0] >= 85))
                    self.assertEqual({c.args[0] for c in usage.call_args_list}, {"/images"})
                    clean.assert_not_called()

    def test_unknown_storage_does_not_trigger_image_removal(self):
        with patch.object(m, "docker_lines", side_effect=OSError("Docker unavailable")), \
                patch.object(m, "measure", return_value={1: (90, m.GIB)}), patch.object(m, "save"), \
                patch.object(subprocess, "run"), patch.object(m, "clean_box_images") as clean:
            self.assertEqual(m.run("/data", "scheduled", ["box:1.0.0"]), 1)
            clean.assert_not_called()

    def test_container_that_disappears_does_not_stop_image_cleanup(self):
        gone = subprocess.CalledProcessError(1, "docker")
        with patch.object(m, "docker_lines", side_effect=[["a", "gone"], gone, ["a"], ["sha256:a"]]):
            self.assertEqual(m.container_images(), {"sha256:a"})
        with patch.object(m, "docker_lines", side_effect=[["a"], gone] * 3), \
                self.assertRaises(subprocess.CalledProcessError):
            m.container_images()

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
