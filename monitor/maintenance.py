"""Disk housekeeping for the dedicated Box host."""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STATE = Path("/var/lib/hobcrew-maintenance/last.json")
UPDATE = Path("/run/hobcrew-box-update.lock")
BACKUP = Path("/run/hobcrew-maintenance.lock")
ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3
BOX_SOURCE = "org.opencontainers.image.source=https://github.com/hobcrew-com/hobcrew-box"


def usage(path):
    fs = os.statvfs(path)
    used = fs.f_blocks - fs.f_bfree
    total = used + fs.f_bavail  # like df, exclude blocks reserved for root
    if total <= 0:
        raise OSError("cannot determine filesystem size")
    return (used * 100 + total - 1) // total, fs.f_bavail * fs.f_frsize


def measure(data, store):
    # Count each filesystem once, even if the data and Docker share /.
    paths = ["/", "/var/lib/docker", data, store]
    if Path("/var/lib/containerd").is_dir():
        paths.append("/var/lib/containerd")
    return {os.stat(path).st_dev: usage(path) for path in paths}


def commands(percent):
    if percent >= 80:
        return [["docker", "builder", "prune", "-af"], ["apt-get", "clean"]]
    if percent >= 70:
        return [["docker", "builder", "prune", "-af", "--filter", "until=48h"]]
    return []


def docker_lines(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=30).splitlines()


def installed_image(root=ROOT):
    """The published image this installation runs, or None when it is built from git."""
    for path in (root / "instance/.env", root / "release.env"):
        if path.is_file():
            values = [line.partition("=")[2].strip() for line in path.read_text().splitlines()
                      if line.startswith("HOBCREW_BOX_IMAGE=")]
            if values and values[-1]:
                return values[-1]
    return None


def container_images():
    # A short-lived `docker run --rm` can disappear between the two calls,
    # which makes inspect fail. List the containers again then.
    for attempts_left in (2, 1, 0):
        containers = docker_lines("container", "ls", "--all", "--quiet")
        if not containers:
            return set()
        try:
            return set(docker_lines("container", "inspect", "--format", "{{.Image}}", *containers))
        except subprocess.CalledProcessError:
            if not attempts_left:
                raise


def image_store():
    # A containerd directory can exist even when Docker uses classic storage.
    status, root = docker_lines("info", "--format", "{{json .DriverStatus}}\n{{.DockerRootDir}}")
    if ["driver-type", "io.containerd.snapshotter.v1"] in (json.loads(status) or []):
        # Read the effective root, including any override in config.toml.
        config = subprocess.check_output(["containerd", "config", "dump"], text=True, timeout=10)
        for line in config.splitlines():
            if line.startswith("["):
                break
            match = re.fullmatch(r"""root\s*=\s*['"](/[^'"]+)['"]""", line.strip())
            if match:
                return match[1]
        raise ValueError("Cannot determine containerd image storage")
    if not os.path.isabs(root):
        raise ValueError("Cannot determine Docker image storage")
    return root


def release(ref):
    repo, _, tag = ref.rpartition(":")
    if repo and "@" not in repo and re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag):
        return repo, tuple(map(int, tag.split(".")))
    return None


def clean_box_images(keep):
    # update.sh passes the installed reference first, then the cached target.
    installed = release(keep[0])
    if not installed:
        return
    images = docker_lines("image", "ls", "--no-trunc", "--filter", "label=" + BOX_SOURCE,
                          "--format", "{{.ID}} {{.Repository}}:{{.Tag}}")
    by_ref = {ref: image_id for image_id, ref in (line.split(" ", 1) for line in images)}
    protected = container_images()
    protected.update(by_ref[ref] for ref in keep if ref in by_ref)
    candidates = []
    for ref, image_id in by_ref.items():
        version = release(ref)
        if (image_id not in protected and version and version[0] == installed[0]
                and version[1] < installed[1]):
            candidates.append(ref)
    if not candidates:
        return
    # A local build may inherit the source label or reuse a release tag.
    # Require a registry digest for this repository and the release workflow's
    # version label on the same image ID. Never contact the registry.
    rows = docker_lines("image", "inspect", "--format",
                        '{{.Id}} {{json .RepoDigests}} {{json (index .Config "Labels")}}', *candidates)
    versions = {}
    for row in rows:
        image_id, digests, labels = row.split(" ", 2)
        if any(d.startswith(installed[0] + "@sha256:") for d in json.loads(digests) or []):
            versions[image_id] = (json.loads(labels) or {}).get("org.opencontainers.image.version")
    old = sorted(ref for ref in candidates if versions.get(by_ref[ref]) == ref.rpartition(":")[2])
    if old:
        subprocess.run(["docker", "image", "rm", *old], check=True, timeout=180, stdout=subprocess.DEVNULL)


def save(report):
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as tmp:
        json.dump(report, tmp)
    os.replace(tmp.name, STATE)


def run(data, phase, keep=()):
    failed = False
    store = "/var/lib/docker"
    if keep:
        try:
            store = image_store()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(error, file=sys.stderr)
            failed = True
            keep = ()
    before = measure(data, store)
    pressure = max(p for p, _ in before.values())
    reserve = 9 if phase == "pull" else 3
    low_space = phase != "scheduled" and (
        usage(store)[1] < reserve * GIB or min(f for _, f in before.values()) < 3 * GIB)
    # A newly downloaded image or the backup can push an otherwise healthy
    # host over the limit. Try cleaning before giving up, without restarting.
    if low_space:
        pressure = max(pressure, 80)
    clean = phase != "verify" or pressure >= 85 or low_space
    if clean:
        for command in commands(pressure):
            try:
                subprocess.run(command, check=True, timeout=180, stdout=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError) as error:
                print(error, file=sys.stderr)
                failed = True
    after = measure(data, store)
    if keep and any(p >= 85 or free < reserve * GIB for p, free in after.values()):
        try:
            # A full data or backup disk cannot be helped by deleting images
            # from a different filesystem. Recheck after the cache cleanup.
            used, free = usage(store)
            if used >= 85 or free < reserve * GIB:
                clean = True
                clean_box_images(keep)
                after = measure(data, store)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(error, file=sys.stderr)
            failed = True
    percent = max(p for p, _ in after.values())
    if clean:
        freed = sum(after[dev][1] - free for dev, (_, free) in before.items())
        if phase != "scheduled" and freed > 0:
            print(f"Disk cleanup freed {freed / GIB:.1f} GiB", file=sys.stderr)
        save(dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  freed=max(0, freed), percent=percent, failed=failed))
    if percent >= 85:
        print(f"Disk {percent}% full", file=sys.stderr)
        return 1
    if phase != "scheduled":
        # Leave room for extraction and for the backup script's 3 GiB floor.
        if usage(store)[1] < reserve * GIB or min(f for _, f in after.values()) < 3 * GIB:
            print("Insufficient free space for the update", file=sys.stderr)
            return 1
    return int(failed and phase == "scheduled")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data")
    parser.add_argument("phase", choices=["scheduled", "pull", "cached", "verify"])
    parser.add_argument("--keep", action="append", default=[])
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
        keep = args.keep
        if args.phase == "scheduled" and not keep:
            # Updates leave the previous release behind. Without a published
            # image there is nothing to clean: deploy/hermes-deploy.sh looks
            # after local builds and needs its :rollback image.
            installed = installed_image()
            keep = [installed] if installed else []
        return run(args.data, args.phase, keep)


if __name__ == "__main__":
    sys.exit(main())
