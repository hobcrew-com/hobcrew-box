"""Disk housekeeping for the dedicated Box host. Never prune images or volumes."""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STATE = Path("/var/lib/hobcrew-maintenance/last.json")
UPDATE = Path("/run/hobcrew-box-update.lock")
BACKUP = Path("/run/hobcrew-maintenance.lock")
GIB = 1024 ** 3


def usage(path):
    fs = os.statvfs(path)
    used = fs.f_blocks - fs.f_bfree
    total = used + fs.f_bavail  # like df, exclude blocks reserved for root
    if total <= 0:
        raise OSError("cannot determine filesystem size")
    return (used * 100 + total - 1) // total, fs.f_bavail * fs.f_frsize


def measure(data):
    # Count each filesystem once, even if the data and Docker share /.
    paths = ["/", "/var/lib/docker", data]
    if Path("/var/lib/containerd").is_dir():
        paths.append("/var/lib/containerd")
    return {os.stat(path).st_dev: usage(path) for path in paths}


def commands(percent):
    if percent >= 80:
        return [["docker", "builder", "prune", "-af"], ["apt-get", "clean"]]
    if percent >= 70:
        return [["docker", "builder", "prune", "-af", "--filter", "until=48h"]]
    return []


def save(report):
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as tmp:
        json.dump(report, tmp)
    os.replace(tmp.name, STATE)


def run(data, phase):
    before = measure(data)
    failed = False
    pressure = max(p for p, _ in before.values())
    # A newly downloaded image or the backup can push an otherwise healthy
    # host over the limit. Try cleaning before giving up, without restarting.
    if phase == "pull" and usage("/var/lib/docker")[1] < 9 * GIB:
        pressure = max(pressure, 80)
    clean = phase != "verify" or pressure >= 85
    if clean:
        for command in commands(pressure):
            try:
                subprocess.run(command, check=True, timeout=180, stdout=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError) as error:
                print(error, file=sys.stderr)
                failed = True
    after = measure(data)
    percent = max(p for p, _ in after.values())
    if clean:
        freed = sum(after[dev][1] - free for dev, (_, free) in before.items())
        save(dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  freed=max(0, freed), percent=percent, failed=failed))
    if percent >= 85:
        print(f"Disk {percent}% full", file=sys.stderr)
        return 1
    if phase != "scheduled":
        # Leave room for extraction and for the backup script's 3 GiB floor.
        reserve = 9 if phase == "pull" else 3
        if usage("/var/lib/docker")[1] < reserve * GIB or min(f for _, f in after.values()) < 3 * GIB:
            print("Insufficient free space for the update", file=sys.stderr)
            return 1
    return int(failed and phase == "scheduled")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data")
    parser.add_argument("phase", choices=["scheduled", "pull", "cached", "verify"])
    args = parser.parse_args()
    # update.sh already owns UPDATE, including while it invokes the backup.
    with UPDATE.open("a") as update, BACKUP.open("a") as backup:
        try:
            if args.phase == "scheduled":
                fcntl.flock(update, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(backup, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another operation is in progress", file=sys.stderr)
            return 75
        return run(args.data, args.phase)


if __name__ == "__main__":
    sys.exit(main())
