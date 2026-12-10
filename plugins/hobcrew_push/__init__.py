"""Forward generic chat activity from the owning Hermes profile to the HobCrew relay."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from queue import Full, Queue
from threading import Lock, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

logger = logging.getLogger(__name__)
_queue = Queue(maxsize=32)
_lock = Lock()
_worker = None


def _config():
    url = os.environ.get("HOBCREW_PUSH_URL", "")
    crew_id = os.environ.get("HOBCREW_PUSH_CREW_ID", "")
    key = os.environ.get("HOBCREW_PUSH_BOX_KEY", "")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or parsed.path != "/push/v1/approval"
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", crew_id)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", key)):
        return None
    return url, crew_id, key


def _bot_profile(session_id):
    from hermes_constants import get_hermes_home, profile_name_for_home
    from persistence_assembly import open_persistence_reader

    home = get_hermes_home()
    profile = profile_name_for_home(home)
    if not profile:
        return None
    with open_persistence_reader(home, patience_s=0.3) as reader:
        session = reader.sessions.get(session_id)
        return profile if session and session.title == "Bot Chat" else None


def _turn_client():
    from hermes_cli.plugin_session import turn_client

    return turn_client()


def _deliver(url, key, payload):
    from hermes_cli.urllib_security import open_credentialed_url

    request = Request(url, data=json.dumps(payload).encode(), headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }, method="POST")
    for attempt in range(2):
        try:
            with open_credentialed_url(request, timeout=7):
                return
        except HTTPError as error:
            error.close()
            if error.code not in (429, 500, 502, 503, 504):
                break
        except (URLError, TimeoutError):
            pass
        if attempt == 0:
            time.sleep(1)
    logger.warning("Could not deliver the HobCrew activity notification.")


def _drain():
    while True:
        job = _queue.get()
        try:
            _deliver(*job)
        except Exception:
            logger.warning("Could not deliver the HobCrew activity notification.")
        finally:
            _queue.task_done()


def _enqueue(url, key, payload):
    global _worker
    with _lock:
        try:
            _queue.put_nowait((url, key, payload))
        except Full:
            logger.warning("HobCrew activity notification queue is full.")
            return
        if _worker is None or not _worker.is_alive():
            _worker = Thread(target=_drain, daemon=True, name="hobcrew-activity-push")
            _worker.start()


def register(ctx):
    config = _config()
    if not config:
        return
    url, crew_id, key = config

    # Only track that the turn produced a reply. Never retain the reply text.
    replies = {}
    replies_lock = Lock()

    def queue_activity(kind, session_id, source_id):
        profile = _bot_profile(session_id)
        if profile:
            event_key = (f"{session_id}\0{source_id}" if kind == "approval"
                         else f"{kind}\0{session_id}\0{source_id}")
            payload = {
                "crewId": crew_id,
                "profile": profile,
                "eventId": hashlib.sha256(event_key.encode()).hexdigest(),
            }
            if kind != "approval":
                payload["kind"] = kind
            _enqueue(url, key, payload)

    def on_prompt(*, kind, session_id, prompt_id, **_):
        if kind in ("approval", "clarify") and session_id and prompt_id:
            queue_activity(kind, session_id, prompt_id)

    def on_reply(*, session_id="", turn_id=None, assistant_response="", **_):
        if (not session_id or not turn_id or not isinstance(assistant_response, str)
                or assistant_response.strip() in ("", "[SILENT]", "NO_REPLY")):
            return
        client = _turn_client()
        if not client or client.get("name") != "hobcrew":
            return
        with replies_lock:
            replies[(session_id, turn_id)] = True
            if len(replies) > 128:
                replies.pop(next(iter(replies)))

    def on_turn_end(*, session_id="", turn_id=None, completed=False,
                    failed=False, interrupted=False, **_):
        with replies_lock:
            has_reply = replies.pop((session_id, turn_id), False)
        if has_reply and completed and not (failed or interrupted):
            queue_activity("reply", session_id, turn_id)

    ctx.register_hook("on_session_prompt", on_prompt)
    ctx.register_hook("post_llm_call", on_reply)
    ctx.register_hook("on_session_end", on_turn_end)
