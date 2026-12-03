"""Exercise the Box routes against Hermes' real local conversation store."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from hobcrew_important_messages.routes import router

PATH = "/api/hobs/important-messages"
ORIGIN = "https://crew.example.test"


class ImportantMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from hermes_state import SessionDB

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        env = patch.dict(os.environ, {"HERMES_HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        database = home / "state.db"
        self.database = database
        with SessionDB(database) as db:
            db.create_session("chat", "web", profile_name="default")
            db.create_session("other", "web", profile_name="default")
            self.first = db.append_message(
                "chat", "assistant", "Vše vyřešeno", message_uid="message-1",
            )
            self.second = db.append_message(
                "chat", "assistant", "Vše vyřešeno", message_uid="message-2",
            )
            self.foreign = db.append_message("other", "assistant", "Jiný chat")

        app = FastAPI()
        app.state.auth_required = True
        app.state.ui_surface = "webapp"
        app.include_router(router)

        # The real Webapp sets this session in its auth middleware.
        @app.middleware("http")
        async def fixture_session(request: Request, call_next):
            user = request.headers.get("x-test-principal")
            if user:
                request.state.session = SimpleNamespace(
                    provider="basic", issuer="", org_id="", user_id=user,
                )
            return await call_next(request)

        self.mobile = self.client(app, "owner")
        self.mac = self.client(app, "owner")
        self.other = self.client(app, "different")
        self.anon = self.client(app, None)

    def client(self, app, principal):
        client = AsyncClient(
            transport=ASGITransport(app=app),
            base_url=ORIGIN,
            params={"profile": "default", "session_id": "chat"},
            headers={"x-test-principal": principal} if principal else {},
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def change(self, client, row, marked, version, **kwargs):
        return await client.post(PATH, json={
            "row_id": row, "marked": marked, "expected_version": version,
        }, **kwargs)

    async def test_mark_and_remove_are_shared_and_retries_are_safe(self):
        mobile = await self.change(self.mobile, self.first, True, 0)
        self.assertEqual(mobile.status_code, 200, mobile.text)
        self.assertEqual(mobile.headers["cache-control"], "no-store")
        self.assertTrue(mobile.json()["accepted"])
        mac = await self.mac.get(PATH)
        self.assertEqual(mac.json()["entries"], mobile.json()["entries"])
        entry = mac.json()["entries"][0]
        self.assertEqual((entry["row_id"], entry["message_uid"]), (self.first, "message-1"))

        # Independent devices can edit independent rows from the same start.
        self.assertTrue((await self.change(self.mac, self.second, True, 0)).json()["accepted"])
        removed = await self.change(self.mac, self.first, False, 1)
        self.assertTrue(removed.json()["accepted"])
        retry = await self.change(self.mac, self.first, False, 1)
        self.assertEqual(retry.json(), removed.json())
        stale = await self.change(self.mobile, self.first, True, 0)
        self.assertFalse(stale.json()["accepted"])
        observed = {row["row_id"]: row for row in stale.json()["entries"]}
        self.assertFalse(observed[self.first]["marked"])
        self.assertTrue(observed[self.second]["marked"])

    async def test_marks_are_private_and_reject_cross_chat_rows_and_origins(self):
        self.assertEqual((await self.anon.get(PATH)).status_code, 401)
        self.assertEqual((await self.change(self.mobile, self.foreign, True, 0)).status_code, 404)
        forged = await self.change(
            self.mobile, self.first, True, 0,
            headers={"origin": "https://other.example.test", "sec-fetch-site": "same-site"},
        )
        self.assertEqual(forged.status_code, 403, forged.text)
        self.assertEqual((await self.mobile.get(PATH)).json()["entries"], [])
        await self.change(self.mobile, self.first, True, 0)
        self.assertEqual((await self.other.get(PATH)).json()["entries"], [])

    async def test_compaction_keeps_one_mark_for_the_logical_message(self):
        from hermes_state import SessionDB

        self.assertTrue((await self.change(self.mobile, self.first, True, 0)).json()["accepted"])
        with SessionDB(self.database) as db:
            db.end_session("chat", "compression")
            db.create_session("tip", "web", profile_name="default", parent_session_id="chat")
            clone = db.append_message(
                "tip", "assistant", "Vše vyřešeno", message_uid="message-1",
            )
        entries = (await self.mac.get(
            PATH, params={"profile": "default", "session_id": "tip"},
        )).json()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["message_uid"], "message-1")
        removed = await self.change(
            self.mac, clone, False, 1, params={"profile": "default", "session_id": "tip"},
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertTrue(removed.json()["accepted"])
        self.assertEqual(len(removed.json()["entries"]), 1)
        self.assertFalse(removed.json()["entries"][0]["marked"])
