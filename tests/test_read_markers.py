import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from hobcrew_browser_handoff import read_markers, routes


class ReadTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        origin = "https://crew.example.test"
        self.enterContext(patch.dict(os.environ, {"HOBCREW_HANDOFF_HOME": home,
                                                  "HOBCREW_HANDOFF_ORIGIN": origin}))
        self.app = app = FastAPI()
        app.state.auth_required = True
        app.state.ui_surface = "webapp"

        @app.middleware("http")
        async def authenticate(request: Request, call_next):
            request.state.session = SimpleNamespace(provider="basic", issuer="", org_id="",
                                                    user_id=request.headers.get("x-test-user"))
            return await call_next(request)

        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app, base_url=origin))
        self.headers = {"origin": origin, "x-test-user": "alice"}
        self.key = "a" * 64

    def send(self, markers, **headers):
        return self.client.post("/api/hobcrew/read-markers", json={"markers": markers},
                                headers={**self.headers, **headers})

    def test_merge_is_monotonic(self):
        self.assertEqual(read_markers.exchange("user", {self.key: 12}), {self.key: 12})
        self.assertEqual(read_markers.exchange("user", {self.key: 9}), {self.key: 12})

    def test_clients_and_accounts(self):
        self.assertEqual(self.send({self.key: 7}).status_code, 200)
        self.assertEqual(self.send({}).json()["markers"], {self.key: 7})
        self.assertEqual(self.send({}, **{"x-test-user": "bob"}).json()["markers"], {})
        self.assertEqual(self.send({}, **{"x-test-user": ""}).status_code, 401)
        self.assertEqual(self.send({}, origin="https://other.example").status_code, 403)
        self.app.state.auth_required = False
        self.assertEqual(self.send({}).status_code, 404)

    def test_reject_invalid_updates(self):
        for batch in ({"raw": 9}, {self.key: -1}, {self.key: True}, {self.key: 2**60},
                      {f"{i:064x}": i + 1 for i in range(513)}):
            self.assertEqual(self.send(batch).status_code, 422)
        self.assertEqual(self.send({}).json()["markers"], {})
