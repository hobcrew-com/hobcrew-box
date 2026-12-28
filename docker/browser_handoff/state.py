"""One request per profile. SQLite coordinates the agent and Webapp processes."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

LINK_TTL = 600
CONNECT_TTL = 30
ACTIVE_STATES = ("pending", "claimed", "live", "finishing")
ID_PATTERN = re.compile(r"[a-f0-9]{32}")
TICKET_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def origin():
    return _https_origin(os.getenv("HOBCREW_HANDOFF_ORIGIN", ""))


def proxy_origin():
    return _https_origin(os.getenv("HOBCREW_HANDOFF_PUBLIC_ORIGIN", ""))


def public_origin():
    # Behind a reverse proxy, the URL sent to the user can differ from
    # the origin the Webapp checks on incoming requests.
    return proxy_origin() or origin()


def _https_origin(value):
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and not url.username and not url.password
                and not url.query and not url.fragment and url.path in ("", "/")):
            port = url.port
            return f"https://{url.hostname}" + (f":{port}" if port not in (None, 443) else "")
    except ValueError:
        pass
    return None


def profile_home(path):
    root = Path(os.environ.get("HOBCREW_HANDOFF_HOME", "/opt/data")).resolve()
    home = Path(path).resolve()
    if home != root and home.parent != root / "profiles":
        return None
    return home if home.is_dir() else None


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@contextmanager
def transaction():
    root = Path(os.environ.get("HOBCREW_HANDOFF_HOME", "/opt/data")).resolve()
    directory = root / ".browser-handoff"
    directory.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(directory / "requests.sqlite3", timeout=3, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, home TEXT NOT NULL, conversation TEXT NOT NULL,
            reason TEXT NOT NULL, expires REAL NOT NULL,
            status TEXT NOT NULL, principal TEXT, secret_hash TEXT, connect_by REAL
        )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_profile ON requests(home)
            WHERE status IN ('pending', 'claimed', 'live', 'finishing')""")
        db.execute("""CREATE TABLE IF NOT EXISTS request_turns (
            home TEXT NOT NULL, conversation TEXT NOT NULL, turn_id TEXT NOT NULL,
            request_id TEXT NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
            PRIMARY KEY (home, conversation, turn_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS mcp_links (
            id TEXT PRIMARY KEY, home TEXT NOT NULL, server TEXT NOT NULL,
            host TEXT NOT NULL, expires REAL NOT NULL
        )""")
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def create(home, conversation, reason, *, turn_id=None):
    now = time.time()
    home = str(home)
    with transaction() as db:
        db.execute("DELETE FROM requests WHERE expires < ?", (now - LINK_TTL,))
        # The streaming handler releases its lease on expiration. A previous gateway
        # crash can leave a stale lease, which the tool recovers before it creates a request.
        db.execute("""UPDATE requests SET status = 'expired' WHERE expires <= ?
            AND status IN ('pending', 'claimed', 'live', 'finishing')""", (now,))
        db.execute("""UPDATE requests SET status = 'expired', secret_hash = NULL
            WHERE status = 'claimed' AND connect_by <= ?""", (now,))
        if turn_id:
            prior = db.execute("""SELECT requests.* FROM request_turns
                JOIN requests ON requests.id = request_turns.request_id
                WHERE request_turns.home = ? AND request_turns.conversation = ? AND request_turns.turn_id = ?""",
                               (home, conversation, turn_id)).fetchone()
            if prior:
                return dict(prior)
        request = db.execute("""SELECT * FROM requests WHERE home = ?
            AND status IN ('pending', 'claimed', 'live', 'finishing')""", (home,)).fetchone()
        if request:
            if request["conversation"] != conversation:
                return None
            entry = dict(request)
        else:
            ident = secrets.token_hex(16)
            db.execute("INSERT INTO requests VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL)",
                       (ident, home, conversation, reason, now + LINK_TTL))
            entry = {"id": ident, "status": "pending", "expires": now + LINK_TTL, "notify": True}
        if turn_id:
            db.execute("INSERT INTO request_turns VALUES (?, ?, ?, ?)", (home, conversation, turn_id, entry["id"]))
            # A new user turn can see an outstanding link again. Repeated tool
            # calls within either turn get the existing row without a notification.
            if entry["status"] == "pending":
                entry["notify"] = True
        return entry


def lookup(ident):
    if not ID_PATTERN.fullmatch(ident):
        return None
    with transaction() as db:
        row = db.execute("SELECT * FROM requests WHERE id = ?", (ident,)).fetchone()
        return dict(row) if row else None


def claim(ident, principal):
    if not ID_PATTERN.fullmatch(ident):
        return None
    secret = secrets.token_urlsafe(32)
    now = time.time()
    with transaction() as db:
        changed = db.execute("""UPDATE requests SET status = 'claimed', principal = ?,
            secret_hash = ?, connect_by = ? WHERE id = ? AND status = 'pending' AND expires > ?""",
            (principal, digest(secret), now + CONNECT_TTL, ident, now))
        return secret if changed.rowcount else None


def connect(ident, principal, secret):
    if not ID_PATTERN.fullmatch(ident) or not TICKET_PATTERN.fullmatch(secret):
        return None
    now = time.time()
    with transaction() as db:
        row = db.execute("""UPDATE requests SET status = 'live'
            WHERE id = ? AND status = 'claimed' AND principal = ? AND secret_hash = ?
              AND expires > ? AND connect_by > ? RETURNING *""",
            (ident, principal, digest(secret), now, now)).fetchone()
        return dict(row) if row else None


def hand_back(ident, principal, secret):
    if not ID_PATTERN.fullmatch(ident) or not TICKET_PATTERN.fullmatch(secret):
        return False
    with transaction() as db:
        return bool(db.execute("""UPDATE requests SET status = 'finishing', secret_hash = NULL
            WHERE id = ? AND status = 'live' AND principal = ? AND secret_hash = ? AND expires > ?""",
            (ident, principal, digest(secret), time.time())).rowcount)


def finish(ident, *, success=True):
    with transaction() as db:
        db.execute("""UPDATE requests SET status = CASE status
                WHEN 'finishing' THEN ? ELSE 'cancelled' END, secret_hash = NULL
            WHERE id = ? AND status IN ('live', 'finishing')""",
                   ("completed" if success else "cancelled", ident))


def cancel(ident, conversation):
    with transaction() as db:
        db.execute("""UPDATE requests SET status = 'cancelled', secret_hash = NULL
            WHERE id = ? AND conversation = ? AND status IN ('pending', 'claimed', 'live')""",
            (ident, conversation))


def connection_allowed(request):
    return bool(request and request["status"] == "live" and request["expires"] > time.time())

def open_for_profile(home):
    if not origin():
        return False
    root = Path(os.environ.get("HOBCREW_HANDOFF_HOME", "/opt/data")).resolve()
    if not (root / ".browser-handoff" / "requests.sqlite3").is_file():
        return False
    now = time.time()
    with transaction() as db:
        return db.execute("""SELECT 1 FROM requests WHERE home = ? AND expires > ?
            AND (status IN ('pending', 'live', 'finishing') OR (status = 'claimed' AND connect_by > ?))""",
            (str(Path(home).resolve()), now, now)).fetchone() is not None
