import hashlib
import unittest
from unittest.mock import patch

from plugins import hobcrew_push


class ApprovalPushTest(unittest.TestCase):
    def setUp(self):
        self.crew = "87654321-4321-4321-8321-000000000001"
        self.key = "x" * 43
        self.url = "https://hobcrew.test/push/v1/approval"

    def test_only_approval_in_bot_chat_is_forwarded_without_prompt_content(self):
        calls = {}

        class Context:
            def register_hook(self, name, callback):
                calls[name] = callback

        with (
            patch.object(hobcrew_push, "_config", return_value=(self.url, self.crew, self.key)),
            patch.object(hobcrew_push, "_bot_profile", side_effect=[None, "researcher"]) as profile,
            patch.object(hobcrew_push, "_enqueue") as enqueue,
        ):
            hobcrew_push.register(Context())
            hook = calls["on_session_prompt"]
            hook(kind="clarify", session_id="a", prompt_id="b")
            hook(kind="approval", session_id="side-chat", prompt_id="b")
            hook(kind="approval", session_id="a", prompt_id="b", params={"command": "private"})
            self.assertEqual(profile.call_count, 2)
            enqueue.assert_called_once_with(self.url, self.key, {
                "crewId": self.crew,
                "profile": "researcher",
                "eventId": hashlib.sha256(b"a\0b").hexdigest(),
            })

    def test_configuration_rejects_non_https_and_wrong_route(self):
        with patch.dict("os.environ", {
            "HOBCREW_PUSH_URL": self.url, "HOBCREW_PUSH_CREW_ID": self.crew,
            "HOBCREW_PUSH_BOX_KEY": self.key,
        }, clear=True):
            self.assertEqual(hobcrew_push._config(), (self.url, self.crew, self.key))
            with patch.dict("os.environ", {"HOBCREW_PUSH_URL": self.url.replace("https:", "http:")}):
                self.assertIsNone(hobcrew_push._config())
            with patch.dict("os.environ", {"HOBCREW_PUSH_URL": self.url + "?other=1"}):
                self.assertIsNone(hobcrew_push._config())


if __name__ == "__main__":
    unittest.main()
