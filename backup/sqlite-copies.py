import argparse
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import sys
import time


SQLITE_HEADER = b"SQLite format 3\x00"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
CHROMIUM_SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")
READONLY_RETRY_DELAYS = (2, 5)


def sqlite_files(path):
    return {path, *(path.with_name(path.name + suffix) for suffix in SQLITE_SIDECARS)}


def copy_database(path, target, timeout):
    deadline = time.monotonic() + timeout

    def check_deadline(status, _remaining, _total):
        if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
            raise TimeoutError(f"SQLite copy exceeded {timeout:g}s")

    target.parent.mkdir(parents=True, exist_ok=True)
    for delay in (*READONLY_RETRY_DELAYS, None):
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as source:
                with closing(sqlite3.connect(target)) as destination:
                    source.backup(destination, pages=128, progress=check_deadline, sleep=0.1)
            return
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0)
            # Extended result codes keep the primary result in the low byte.
            if code & 0xFF != sqlite3.SQLITE_READONLY:
                raise
            # Start with fresh connections and a clean destination on every attempt.
            for file in sqlite_files(target):
                file.unlink(missing_ok=True)
            if delay is None or time.monotonic() + delay >= deadline:
                raise
            print(
                f"backup: {str(path)!r}: {sqlite_error_detail(error)}; retrying in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)


def sqlite_error_detail(error):
    name = getattr(error, "sqlite_errorname", None)
    return f"{name} ({error.sqlite_errorcode}): {error}" if name else str(error)


def has_sqlite_header(path):
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as file:
            return file.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except FileNotFoundError:
        # A temporary file can disappear between the directory scan and open.
        return False


def prepare_copies(source, dump, includes, skip, timeout):
    excludes = set(skip)
    count = 0
    for top in includes:
        if any(parent in skip for parent in (top, *top.parents)):
            continue
        if top.is_symlink():
            continue
        entries = [(top.parent, [], [top.name])] if top.is_file() else os.walk(top)
        for directory, dirs, names in entries:
            root = Path(directory)
            dirs[:] = [name for name in dirs if root / name not in skip]
            # Chromium can recreate its segmentation metrics. Keep profile
            # settings, cookies and other databases in the backup.
            if "Local State" in names and (root / "Local State").is_file():
                excludes.update(sqlite_files(root / "segmentation_platform/ukm_db"))
                # These symlinks refer to a specific running browser and host.
                excludes.update(root / name for name in CHROMIUM_SINGLETON_FILES)
            if root.name == "segmentation_platform" and (root.parent / "Local State").is_file():
                excludes.update(sqlite_files(root / "ukm_db"))
            for name in names:
                path = root / name
                if path in excludes:
                    continue
                try:
                    if not has_sqlite_header(path):
                        continue
                    copy_database(path, dump / path.relative_to(source), timeout)
                except (OSError, sqlite3.Error) as error:
                    raise RuntimeError(
                        f"{str(path.relative_to(source))!r}: {sqlite_error_detail(error)}"
                    ) from error
                excludes.update(sqlite_files(path))
                count += 1
    return excludes, count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("dump", type=Path)
    parser.add_argument("excludes", type=Path)
    parser.add_argument("--include", type=Path, nargs="+", required=True)
    parser.add_argument("--skip", type=Path, nargs="+", required=True)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    source = args.source.absolute()
    try:
        excludes, count = prepare_copies(
            source, args.dump, [source / path for path in args.include],
            {source / path for path in args.skip}, args.timeout,
        )
        # Restic reads these as glob patterns, one per line.
        escape = str.maketrans({char: "\\" + char for char in "\\[]*?"})
        args.excludes.write_text("".join(str(path).translate(escape) + "\n" for path in sorted(excludes)))
    except (OSError, RuntimeError) as error:
        sys.exit(f"backup: {error}")
    print(f"backup: copied {count} SQLite databases")


if __name__ == "__main__":
    main()
