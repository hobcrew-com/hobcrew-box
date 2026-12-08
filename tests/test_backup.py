from contextlib import closing
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


BOX = Path(__file__).resolve().parents[1]
if not (BOX / "backup/sqlite-copies.py").is_file():
    BOX = Path("/opt/hobcrew-box")


def create_database(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE state (value TEXT)")
        db.execute("INSERT INTO state VALUES (?)", (value,))
        db.commit()


def read_database(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT value FROM state").fetchone()[0]


class SqliteCopiesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.dump = self.root / "dump"
        self.excludes = self.root / "excludes"

    def copy(self, *includes):
        return subprocess.run(
            [sys.executable, BOX / "backup/sqlite-copies.py", self.root, self.dump, self.excludes,
             "--include", *includes, "--skip", ".hermes/cache", "--timeout", "0.5"],
            capture_output=True, text=True, timeout=5,
        )

    def test_readonly_copy_retries_then_saves_a_valid_copy(self):
        helper = runpy.run_path(str(BOX / "backup/sqlite-copies.py"))
        source = self.root / "state.db"
        target = self.dump / "state.db"
        create_database(source, "saved")
        connect = sqlite3.connect
        error = sqlite3.OperationalError("attempt to write a readonly database")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY_ROLLBACK
        error.sqlite_errorname = "SQLITE_READONLY_ROLLBACK"
        attempts = 0

        def connect_after_recovery(path, *args, **kwargs):
            nonlocal attempts
            if path == source.as_uri() + "?mode=ro":
                attempts += 1
                if attempts == 1:
                    target.touch()
                    target.with_name("state.db-journal").touch()
                    raise error
                self.assertFalse(target.exists())
                self.assertFalse(target.with_name("state.db-journal").exists())
            return connect(path, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=connect_after_recovery), \
                patch.object(helper["time"], "sleep") as sleep, patch("sys.stderr") as stderr:
            helper["copy_database"](source, target, 60)

        sleep.assert_called_once_with(2)
        self.assertIn("SQLITE_READONLY_ROLLBACK (776)", stderr.write.call_args_list[0].args[0])
        self.assertEqual(read_database(target), "saved")

    def test_persistent_readonly_copy_fails_after_two_retries(self):
        helper = runpy.run_path(str(BOX / "backup/sqlite-copies.py"))
        error = sqlite3.OperationalError("attempt to write a readonly database")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY
        error.sqlite_errorname = "SQLITE_READONLY"
        target = self.dump / "state.db"

        with patch.object(sqlite3, "connect", side_effect=error) as connect, \
                patch.object(helper["time"], "sleep") as sleep, patch("sys.stderr"), \
                self.assertRaises(sqlite3.OperationalError):
            helper["copy_database"](self.root / "state.db", target, 60)

        self.assertEqual(connect.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 5])
        self.assertFalse(target.exists())

    def test_locked_required_database_has_a_bounded_failure_with_its_path(self):
        path = self.root / ".hermes/state.db"
        create_database(path, "saved")
        with closing(sqlite3.connect(path)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            result = self.copy(".hermes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".hermes/state.db", result.stderr)
        self.assertIn("SQLite copy exceeded 0.5s", result.stderr)
        self.assertFalse(self.excludes.exists())

    def test_copies_live_wal_database_and_excludes_all_live_database_files(self):
        path = self.root / ".hermes/state?#.db"
        create_database(path, "initial")
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE state SET value = 'in WAL'")
            db.commit()
            result = self.copy(".hermes")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_database(self.dump / ".hermes/state?#.db"), "in WAL")
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertIn(str(path).replace("?", r"\?") + suffix, self.excludes.read_text().splitlines())

    def test_only_chromium_segmentation_metrics_are_excluded(self):
        profile = self.root / ".hermes/profile"
        ukm = profile / "segmentation_platform/ukm_db"
        create_database(ukm, "chromium metrics")
        (profile / "Local State").write_text("{}")
        create_database(profile / "Default/Network/Cookies", "session")
        create_database(self.root / "projects/segmentation_platform/ukm_db", "required")
        with closing(sqlite3.connect(ukm)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            result = self.copy(".hermes", "projects")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_database(self.dump / ".hermes/profile/Default/Network/Cookies"), "session")
        self.assertEqual(read_database(self.dump / "projects/segmentation_platform/ukm_db"), "required")
        self.assertFalse((self.dump / ukm.relative_to(self.root)).exists())
        self.assertIn(str(ukm) + "-journal", self.excludes.read_text().splitlines())


@unittest.skipUnless(os.environ.get("HOBCREW_TEST_RESTIC") == "1", "requires Docker and shared bind mounts")
class ResticBackupTest(unittest.TestCase):
    def test_failed_run_keeps_last_success_then_verified_snapshot_restores_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            box, source = root / "box", root / "data"
            shutil.copytree(BOX / "backup", box / "backup", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(BOX / "check.sh", box / "check.sh")
            (box / ".env").write_text(f"HERMES_DATA_DIR={source}\n")
            state = source / ".hermes/state.db"
            create_database(state, "crew state")
            (source / ".hermes/config.yaml").write_text("model: test\n")
            profile = source / ".hermes/profile"
            ukm = profile / "segmentation_platform/ukm_db"
            create_database(ukm, "chromium metrics")
            (profile / "Local State").write_text("{}")
            create_database(profile / "Default/Network/Cookies", "session")

            markers = {
                "SingletonLock": "previous-host-4321",
                "SingletonSocket": "/tmp/previous-chromium/SingletonSocket",
                "SingletonCookie": "12345",
            }
            for name, target in markers.items():
                (profile / name).symlink_to(target)
            unrelated = source / "projects/SingletonLock"
            unrelated.parent.mkdir()
            unrelated.symlink_to("keep-this-link")

            backup = source / "backups"
            backup.mkdir()
            password = backup / "restic-password"
            password.write_text("test repository password\n")
            stamp = backup / "last-success"
            stamp.touch()
            os.utime(stamp, (1, 1))
            script = box / "backup/hermes-backup.sh"
            invalid_db = source / ".hermes/invalid.db"
            invalid_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
            result = subprocess.run([script], capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
            self.assertIn("invalid.db", result.stderr)
            self.assertEqual(stamp.stat().st_mtime, 1)
            self.assertFalse((backup / "sqlite-dump").exists())
            invalid_db.unlink()

            failure = backup / "last-failure"
            subprocess.run([script, "--record-systemd-result"], check=True,
                           env={**os.environ, "SERVICE_RESULT": "exit-code", "EXIT_STATUS": "42"}, timeout=5)
            self.assertEqual(failure.read_text().strip(), "sqlite-copy")
            # Simulate systemd reporting success while a retry is in progress.
            check_bin = root / "check-bin"
            check_bin.mkdir()
            for name, body in {
                "systemctl": 'if [ "$1" = show ]; then echo success; fi',
                "curl": "printf 200",
                "docker": "exit 1",
            }.items():
                stub = check_bin / name
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            check = [box / "check.sh", "--quiet"]
            check_env = {**os.environ, "PATH": f"{check_bin}:{os.environ['PATH']}"}
            result = subprocess.run(check, env=check_env, capture_output=True, text=True, timeout=5)
            self.assertIn("FAIL  last backup run: database copy failed", result.stdout)
            subprocess.run([script, "--record-systemd-result"], check=True,
                           env={**os.environ, "SERVICE_RESULT": "timeout"}, timeout=5)
            result = subprocess.run(check, env=check_env, capture_output=True, text=True, timeout=5)
            self.assertIn("FAIL  last backup run: time limit exceeded", result.stdout)
            with closing(sqlite3.connect(ukm)) as lock:
                lock.execute("BEGIN EXCLUSIVE")
                result = subprocess.run([script], capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertGreater(stamp.stat().st_mtime, 1)
            self.assertFalse(failure.exists())
            result = subprocess.run(check, env=check_env, capture_output=True, text=True, timeout=5)
            self.assertNotIn("FAIL  last backup run", result.stdout)
            self.assertNotIn("FAIL  last successful backup", result.stdout)

            restore = root / "restore"
            restore.mkdir()
            image = os.environ.get("RESTIC_IMAGE", "restic/restic:0.18.1")
            subprocess.run(["docker", "run", "--rm", "-v", f"{backup / 'restic-repo'}:/repo",
                            "-v", f"{password}:/password:ro", "-v", f"{restore}:/restore",
                            "-e", "RESTIC_PASSWORD_FILE=/password", image,
                            "-r", "/repo", "restore", "latest", "--target", "/restore"],
                           check=True, timeout=120)
            restored_source = restore / source.relative_to("/")
            saved_databases = restored_source / "backups/sqlite-dump"
            self.assertEqual(read_database(saved_databases / ".hermes/state.db"), "crew state")
            self.assertEqual(read_database(saved_databases / ".hermes/profile/Default/Network/Cookies"), "session")
            self.assertTrue((restored_source / ".hermes/profile/Local State").is_file())
            for name, target in markers.items():
                self.assertEqual(os.readlink(profile / name), target)
                self.assertFalse(os.path.lexists(restored_source / profile.relative_to(source) / name))
            self.assertEqual(os.readlink(restored_source / unrelated.relative_to(source)), "keep-this-link")
            self.assertFalse((restored_source / ukm.relative_to(source)).exists())
            self.assertFalse((saved_databases / ukm.relative_to(source)).exists())


if __name__ == "__main__":
    unittest.main()
