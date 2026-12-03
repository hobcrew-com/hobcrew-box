"""Private, account-scoped marks for persisted Hermes transcript messages."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix="/api/hobs/important-messages")
NO_CACHE = {"Cache-Control": "no-store"}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    row_id: int = Field(gt=0, le=2**63 - 1)
    marked: bool
    expected_version: int = Field(ge=0, le=2**63 - 1)


def principal(request, *, write=False):
    from hermes_cli.dashboard_auth.request_utils import cookie_origin_is_allowed
    from hermes_cli.web_server_surface import surface

    if not getattr(request.app.state, "auth_required", False) or surface(request.app.state) != "webapp":
        raise HTTPException(404)
    session = getattr(request.state, "session", None)
    if session is None or session.provider == "session-token" or not session.user_id:
        raise HTTPException(401)
    if write and not cookie_origin_is_allowed(request):
        raise HTTPException(403)
    identity = [session.provider, session.issuer, session.org_id, session.user_id]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def database_path():
    from hermes_cli.config import get_hermes_home

    folder = Path(get_hermes_home()) / ".hobcrew"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / "important-messages.sqlite3"


@contextmanager
def database():
    with closing(sqlite3.connect(database_path(), timeout=5)) as db:
        with db:
            db.row_factory = sqlite3.Row
            db.execute("""
                CREATE TABLE IF NOT EXISTS important_messages (
                    account TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    chat TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    row_id INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    marked INTEGER NOT NULL,
                    role TEXT,
                    preview TEXT,
                    time INTEGER,
                    PRIMARY KEY (account, profile, chat, identity)
                )
            """)
            yield db


def with_chat(profile, session_id, action):
    from hermes_cli.web_routers.sessions import _serving_profile, _timeline_session_id, _with_db

    owner = _serving_profile(profile)

    def visit(store):
        tip = _timeline_session_id(store, session_id, owner)
        lineage = store.lineage.resume_lineage_ids(tip)
        return action(store, owner, lineage[0], tip, lineage)

    return _with_db(profile, visit, read_only=True)


def message(store, row_id, lineage):
    state = store.messages.message_storage_state(row_id)
    if state is None or state.session_id not in lineage or state.visibility.name == "REWOUND":
        return None
    around = store.messages.read_around(state.session_id, row_id, window=0)
    return next(
        (row for row in around.window
         if row.id == row_id and row.role in ("user", "assistant")
         and not row.compressed_summary and row.display_kind != "hidden"),
        None,
    )


def as_entry(store, tip, lineage, row):
    row_id = row["row_id"]
    target_id = store.messages.resolve_active_row_id(tip, row_id)
    if target_id is None:
        state = store.messages.message_storage_state(row_id)
        if state is not None and state.session_id in lineage and state.visibility.name != "REWOUND":
            target_id = row_id
    return {
        "row_id": row_id,
        "message_uid": row["identity"][4:] if row["identity"].startswith("uid:") else None,
        "target_id": target_id,
        "version": row["version"],
        "marked": bool(row["marked"]),
        "role": row["role"],
        "preview": row["preview"],
        "time": row["time"],
    }


def snapshot(store, tip, lineage, db, scope):
    rows = db.execute(
        "SELECT * FROM important_messages WHERE account=? AND profile=? AND chat=? ORDER BY row_id DESC",
        scope,
    )
    return [as_entry(store, tip, lineage, row) for row in rows]


@router.get("")
def list_marks(request: Request, response: Response, profile: str, session_id: str):
    account = principal(request)
    response.headers.update(NO_CACHE)

    def read(store, owner, chat, tip, lineage):
        with database() as db:
            return {"entries": snapshot(store, tip, lineage, db, (account, owner, chat))}

    return with_chat(profile, session_id, read)


@router.post("")
def change_mark(request: Request, response: Response, profile: str, session_id: str, change: Change):
    account = principal(request, write=True)
    response.headers.update(NO_CACHE)

    def write(store, owner, chat, tip, lineage):
        scope = (account, owner, chat)
        original = message(store, change.row_id, lineage)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM important_messages WHERE account=? AND profile=? AND chat=? AND row_id=?",
                (*scope, change.row_id),
            ).fetchone()
            if original is not None:
                identity = f"uid:{original.message_uid}" if original.message_uid else f"row:{change.row_id}"
                if row is None:
                    row = db.execute(
                        "SELECT * FROM important_messages WHERE account=? AND profile=? AND chat=? AND identity=?",
                        (*scope, identity),
                    ).fetchone()
            if original is None and (row is None or change.marked):
                raise HTTPException(404, "Message not found")

            current = bool(row["marked"]) if row else False
            version = row["version"] if row else 0
            accepted = current == change.marked or version == change.expected_version
            if accepted and current != change.marked:
                if row is not None:
                    db.execute("""
                        UPDATE important_messages SET version=?, marked=?, preview=?
                        WHERE account=? AND profile=? AND chat=? AND identity=?
                    """, (version + 1, change.marked, preview(original) if change.marked else None,
                          *scope, row["identity"]))
                else:
                    db.execute("""
                        INSERT INTO important_messages
                        (account, profile, chat, identity, row_id, version, marked, role, preview, time)
                        VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?, ?)
                    """, (*scope, identity, change.row_id, original.role,
                          preview(original), int(original.timestamp * 1000)))
            return {"accepted": accepted, "entries": snapshot(store, tip, lineage, db, scope)}

    return with_chat(profile, session_id, write)


def preview(row):
    from tui_gateway.session_history import _coerce_message_text

    text = _coerce_message_text(row.content, image_urls=False)
    compact = " ".join(text.split())
    return compact[:160] + ("…" if len(compact) > 160 else "")
