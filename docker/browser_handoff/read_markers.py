"""Per-account HobCrew read cursors. No message content or raw chat IDs."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Key = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Cursor = Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]


class ReadMarkers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    markers: dict[Key, Cursor] = Field(max_length=512)


def exchange(principal: str, updates: dict[str, int]) -> dict[str, int]:
    root = Path(os.environ.get("HOBCREW_HANDOFF_HOME", "/opt/data"))
    directory = root / ".hobcrew"
    directory.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(directory / "reads.sqlite3", timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reads (
            principal TEXT NOT NULL, chat TEXT NOT NULL, cursor INTEGER NOT NULL,
            updated INTEGER NOT NULL, PRIMARY KEY (principal, chat))""")
        if updates:
            db.executemany("""INSERT INTO reads VALUES (?, ?, ?, unixepoch())
                ON CONFLICT(principal, chat) DO UPDATE SET
                    cursor = excluded.cursor, updated = excluded.updated
                WHERE excluded.cursor > reads.cursor""",
                ((principal, key, value) for key, value in updates.items()))
            db.execute("""DELETE FROM reads WHERE rowid IN (
                SELECT rowid FROM reads WHERE principal = ?
                ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET 4096)""", (principal,))
        return dict(db.execute("SELECT chat, cursor FROM reads WHERE principal = ?", (principal,)))
