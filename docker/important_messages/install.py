"""Install message-mark routes and expose Hermes' durable display identity."""

from pathlib import Path


def insert_after(path: Path, anchor: str, addition: str) -> None:
    source = path.read_text()
    if source.count(anchor) != 1:
        raise RuntimeError(f"{path}: important messages integration point changed")
    path.write_text(source.replace(anchor, f"{anchor}\n{addition}", 1))


def install(root: Path) -> None:
    insert_after(
        root / "hermes_cli" / "web_server.py",
        "app.include_router(_display_routes.router)",
        "from hobcrew_important_messages.routes import router as _hobs_important_messages_router\n"
        "app.include_router(_hobs_important_messages_router)",
    )
    insert_after(
        root / "tui_gateway" / "session_history.py",
        '            msg["row_id"] = m["_row_id"]',
        '        if m.get("message_uid"):\n'
        '            msg["message_uid"] = m["message_uid"]',
    )


if __name__ == "__main__":
    install(Path("/opt/hermes"))
