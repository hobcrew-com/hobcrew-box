import hashlib
import unittest
from unittest.mock import patch

from plugins import hobcrew_push


class ActivityPushTest(unittest.TestCase):
    def setUp(self):
        self.crew = "87654321-4321-4321-8321-000000000001"
        self.key = "x" * 43
        self.url = "https://hobcrew.test/push/v1/approval"

    def test_prompts_are_forwarded_only_in_bot_chat_without_content(self):
        calls = {}

        class Context:
            def register_hook(self, name, callback):
                calls[name] = callback

        with (
            patch.object(hobcrew_push, "_config", return_value=(self.url, self.crew, self.key)),
            patch.object(hobcrew_push, "_bot_profile", side_effect=[None, "researcher", "researcher"]) as profile,
            patch.object(hobcrew_push, "_enqueue") as enqueue,
        ):
            hobcrew_push.register(Context())
            hook = calls["on_session_prompt"]
            hook(kind="secret", session_id="a", prompt_id="b")
            hook(kind="approval", session_id="side-chat", prompt_id="b")
            hook(kind="approval", session_id="a", prompt_id="b", params={"command": "private"})
            hook(kind="clarify", session_id="a", prompt_id="c", params={"question": "private"})
            self.assertEqual(profile.call_count, 3)
            self.assertEqual(enqueue.call_count, 2)
            self.assertEqual(enqueue.call_args_list[0].args, (self.url, self.key, {
                "crewId": self.crew,
                "profile": "researcher",
                "eventId": hashlib.sha256(b"a\0b").hexdigest(),
            }, ""))
            self.assertEqual(enqueue.call_args_list[1].args, (self.url, self.key, {
                "crewId": self.crew,
                "profile": "researcher",
                "eventId": hashlib.sha256(b"clarify\0a\0c").hexdigest(),
                "kind": "clarify",
            }, "private"))

    def test_only_successful_hobcrew_replies_produce_generic_alerts(self):
        hooks = {}

        class Context:
            def register_hook(self, name, callback):
                hooks[name] = callback

        with (
            patch.object(hobcrew_push, "_config", return_value=(self.url, self.crew, self.key)),
            patch.object(hobcrew_push, "_bot_profile", return_value="researcher"),
            patch.object(hobcrew_push, "_turn_client", return_value={"name": "hobcrew"}) as client,
            patch.object(hobcrew_push, "_enqueue") as enqueue,
        ):
            hobcrew_push.register(Context())
            reply = hooks["post_llm_call"]
            ended = hooks["on_session_end"]
            reply(session_id="a", turn_id="silent", assistant_response="[SILENT]")
            ended(session_id="a", turn_id="silent", completed=True)
            reply(session_id="a", turn_id="failed", assistant_response="partial")
            ended(session_id="a", turn_id="failed", completed=True, interrupted=True)
            client.return_value = None
            reply(session_id="a", turn_id="automation", assistant_response="private")
            ended(session_id="a", turn_id="automation", completed=True)
            client.return_value = {"name": "hobcrew"}
            reply(session_id="a", turn_id="ok", assistant_response="private reply")
            ended(session_id="a", turn_id="ok", completed=True)
            ended(session_id="a", turn_id="ok", completed=True)
            enqueue.assert_called_once_with(self.url, self.key, {
                "crewId": self.crew,
                "profile": "researcher",
                "eventId": hashlib.sha256(b"reply\0a\0ok").hexdigest(),
                "kind": "reply",
            }, "private reply")

    def test_relay_must_opt_in_before_preview_leaves_device(self):
        import json
        import sys
        from unittest.mock import MagicMock
        transport = MagicMock()
        with patch.dict(sys.modules, {"hermes_cli.urllib_security": transport}):
            for result in (b'{}', b'{"preview":false}', b'{"preview":true}'):
                send = transport.open_credentialed_url
                send.reset_mock()
                send.return_value.__enter__.return_value.read.return_value = result
                hobcrew_push._deliver(self.url, self.key, {"profile": "cto"}, "private")
                probe, delivery = [json.loads(c.args[0].data) for c in send.call_args_list]
                self.assertEqual(probe, {"profile": "cto", "checkPreview": True})
                self.assertEqual("preview" in delivery, result == b'{"preview":true}')
        self.assertEqual(hobcrew_push._preview('[Cronjob "x" output]'), "")
        self.assertEqual(len(hobcrew_push._preview("x" * 150)), 140)

    def test_unconfigured_box_registers_no_hooks(self):
        from unittest.mock import Mock
        ctx = Mock()
        with patch.dict("os.environ", {}, clear=True):
            hobcrew_push.register(ctx)
        ctx.register_hook.assert_not_called()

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
