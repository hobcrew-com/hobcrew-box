import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


SEED = Path("/opt/hobcrew-box/lib/seed-first-bot.py")
if not SEED.is_file():
    SEED = Path(__file__).resolve().parents[1] / "lib" / "seed-first-bot.py"

DOMAIN = "crew.example.test"


class FirstBotTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_seed_is_repeatable_and_keeps_customizations(self):
        script = runpy.run_path(str(SEED))
        seed = script["seed_first_bot"]
        soul = self.home / "SOUL.md"
        profile = self.home / "profile.yaml"
        soul.write_text(script["SOUL"], encoding="utf-8")
        seed(self.home, DOMAIN)
        self.assertIn("title: Kapitán", profile.read_text(encoding="utf-8"))
        soul.write_text("Custom bot\n", encoding="utf-8")
        seed(self.home, DOMAIN)
        self.assertEqual(soul.read_text(encoding="utf-8"), "Custom bot\n")

    def test_restore_with_existing_config_does_not_get_a_new_bot(self):
        (self.home / "config.yaml").touch()
        runpy.run_path(str(SEED))["seed_first_bot"](self.home, DOMAIN)
        self.assertFalse((self.home / "SOUL.md").exists())
        self.assertFalse((self.home / "profile.yaml").exists())
        self.assertFalse((self.home / "state.db").exists())

    def test_welcome_is_the_first_visible_message_and_installs_only_once(self):
        from persistence.conversation.messages import ConversationRequest, TranscriptView
        from persistence_assembly import open_persistence, profile_scope

        for _ in range(2):
            subprocess.run([sys.executable, str(SEED), str(self.home), DOMAIN], check=True)
        with open_persistence(profile_scope(home=self.home)) as store:
            chat = store.sessions.get_by_title("Bot Chat")
            self.assertIsNotNone(chat)
            self.assertEqual(chat.message_count, 1)
            rows = store.messages.read_conversation(
                chat.session_id, ConversationRequest(view=TranscriptView.DISPLAY),
            )
            messages = [row.as_openai_message() for row in rows]
            self.assertEqual([message["role"] for message in messages], ["assistant"])
            self.assertIn("Ahoj, jsem Kapitán", messages[0]["content"])
            self.assertIn("rozdělit práci, pohlídat průběh a shrnout výsledky", messages[0]["content"])

    def test_hermes_enables_messaging_and_discovers_local_bots(self):
        from hermes_cli.profiles import read_profile_meta
        from bots.roster_probe import get_bot_mode_protocol_section, local_alias_map
        from tools.message_agent_tool import ensure_message_agent_tool, message_agent_authorized

        subprocess.run([sys.executable, str(SEED), str(self.home), DOMAIN], check=True)
        meta = read_profile_meta(self.home)
        self.assertEqual(meta["bot_title"], "Kapitán")
        self.assertEqual(meta["description"], "Rozdělí práci mezi boty a pohlídá, jak pokračuje.")
        self.assertEqual(local_alias_map(self.home)["kapitan"], {"default"})
        persistence = SimpleNamespace(scope=SimpleNamespace(profile_dir=self.home))
        agent = SimpleNamespace(persistence=persistence, _session_title_hint="Bot Chat", tools=[])
        self.assertTrue(ensure_message_agent_tool(agent))
        self.assertEqual(agent.tools[0]["function"]["name"], "message_agent")

        # A newly installed bot is discovered even without its own Bot Mode metadata.
        teammate = self.home / "profiles" / "researcher"
        teammate.mkdir(parents=True)
        (teammate / "SOUL.md").touch()
        section = get_bot_mode_protocol_section(self.home, force_refresh=True)
        self.assertIn("@researcher", section)
        agent._session_title_hint = "Personal notes"
        self.assertFalse(message_agent_authorized(agent))
