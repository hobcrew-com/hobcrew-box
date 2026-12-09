"""Forward approval metadata from the owning Hermes profile to the HobCrew relay."""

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
    logger.warning("Could not deliver the HobCrew approval notification.")


def _drain():
    while True:
        job = _queue.get()
        try:
            _deliver(*job)
        except Exception:
            logger.warning("Could not deliver the HobCrew approval notification.")
        finally:
            _queue.task_done()


def _enqueue(url, key, payload):
    global _worker
    with _lock:
        try:
            _queue.put_nowait((url, key, payload))
        except Full:
            logger.warning("HobCrew approval notification queue is full.")
            return
        if _worker is None or not _worker.is_alive():
            _worker = Thread(target=_drain, daemon=True, name="hobcrew-approval-push")
            _worker.start()


def register(ctx):
    config = _config()
    if not config:
        return
    url, crew_id, key = config

    def on_prompt(*, kind, session_id, prompt_id, **_):
        if kind != "approval" or not session_id or not prompt_id:
            return
        profile = _bot_profile(session_id)
        if profile:
            event_id = hashlib.sha256(f"{session_id}\0{prompt_id}".encode()).hexdigest()
            _enqueue(url, key, {"crewId": crew_id, "profile": profile, "eventId": event_id})

    ctx.register_hook("on_session_prompt", on_prompt)
