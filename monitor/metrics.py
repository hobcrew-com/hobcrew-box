"""Send a host measurement when the operator has configured a collector."""

import argparse
import datetime
import json
import os
from pathlib import Path
import random
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG = Path("/etc/hobcrew/metrics.json")
STATE = Path("/var/lib/hobcrew-metrics/cpu.json")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def credentials(url, key):
    if not url or not key or any(character.isspace() for character in url + key):
        raise ValueError("SETUP_METRICS_URL and SETUP_METRICS_KEY must both be set")
    try:
        address = urllib.parse.urlsplit(url)
        port = address.port
    except ValueError:
        raise ValueError("The metrics collector requires a valid HTTPS address") from None
    if (address.scheme != "https" or not address.hostname or address.username is not None
            or address.password is not None or address.fragment or port == 0):
        raise ValueError("The metrics collector requires a valid HTTPS address")
    if len(key) > 1024 or any(not 33 <= ord(character) <= 126 for character in key):
        raise ValueError("The metrics credential must be a printable bearer key")
    return url, key


def write_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            json.dump(data, file)
            file.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def configure(path=CONFIG):
    url, key = credentials(os.environ.get("SETUP_METRICS_URL", ""), os.environ.get("SETUP_METRICS_KEY", ""))
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    write_json(path, {"url": url, "token": key})


def disk(path):
    filesystem = os.statvfs(path)
    return {
        "totalBytes": filesystem.f_blocks * filesystem.f_frsize,
        "availableBytes": max(0, filesystem.f_bavail) * filesystem.f_frsize,
    }


def resources(data_dir):
    memory = {}
    with open("/proc/meminfo", encoding="ascii") as stream:
        for line in stream:
            name, value = line.split(":", 1)
            if name in ("MemTotal", "MemAvailable"):
                memory[name] = int(value.split()[0]) * 1024
    root = Path("/")
    data = Path(data_dir)
    separate = data.is_dir() and data.stat().st_dev != root.stat().st_dev
    return {
        "ram": {"totalBytes": memory["MemTotal"], "availableBytes": memory["MemAvailable"]},
        "systemDisk": disk(root),
        "dataDisk": disk(data) if separate else None,
    }


def cpu_percent(previous, current):
    if (not previous or previous["boot"] != current["boot"]
            or not 240 <= current["at"] - previous["at"] <= 360):
        return None
    total = current["total"] - previous["total"]
    idle = current["idle"] - previous["idle"]
    return round(100 * (total - idle) / total, 1) if total > 0 and 0 <= idle <= total else None


def cpu_sample():
    with open("/proc/stat", encoding="ascii") as stream:
        values = [int(value) for value in stream.readline().split()[1:9]]
    current = {
        "total": sum(values),
        "idle": values[3] + values[4],
        "at": time.monotonic(),
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }
    try:
        previous = json.loads(STATE.read_text())
    except (OSError, ValueError):
        previous = None
    write_json(STATE, current)
    return cpu_percent(previous, current)


def payload(measurement, config):
    result = {"measurement": measurement}
    # Keep sending to the same receiver if this host used the pilot installer.
    if "crewId" in config and "serverId" in config:
        result.update(crewId=config["crewId"], serverId=config["serverId"])
    return result


def send(url, key, report):
    url, key = credentials(url, key)
    opener = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(url, data=json.dumps(report).encode(), headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    })
    for attempt in range(3):
        try:
            with opener.open(request, timeout=8) as response:
                return 200 <= response.status < 300
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                return False
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        if attempt < 2:
            time.sleep(random.uniform(2, 6) * (attempt + 1))
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    parser.add_argument("--data-dir", default="/home/hermes")
    args = parser.parse_args()
    if args.configure:
        try:
            configure()
        except ValueError as error:
            raise SystemExit(str(error)) from None
        return
    config = json.loads(CONFIG.read_text())
    measurement = resources(args.data_dir)
    measurement["cpuPercent"] = cpu_sample()
    measurement["measuredAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if not send(config.get("url", ""), config.get("token", ""), payload(measurement, config)):
        raise SystemExit("HobCrew metrics delivery failed")


if __name__ == "__main__":
    main()
