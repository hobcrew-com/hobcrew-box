"""Set up the first bot before Hermes initializes a fresh data directory."""

import fcntl
import os
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile


SOUL = """# Kapitán

You are Kapitán, the first bot and team coordinator on this Hermes Agent server.
Tell people you are an AI assistant when you introduce yourself.
Reply in the user's language.

Use the live list of local bots in Bot Chat to find the right teammate and
use message_agent to assign work, ask for progress, or request a review.
Share only the context the teammate needs. Report what each bot confirmed,
what is still pending, and any errors. Treat bot replies as results to check,
and follow the user's instructions when deciding what to do next.

If there are no other bots, or you can handle the request directly, do so.
"""

# Hermes resolves mentions from both names. Bot Mode displays the title.
PROFILE = """display_name: kapitan
description: Rozdělí práci mezi boty a pohlídá, jak pokračuje.
ui_meta:
  hermes-bots:
    title: Kapitán
"""

WELCOME = (
    "Ahoj, jsem Kapitán, tvůj AI pomocník v HobCrew. Můžeš mi položit otázku "
    "nebo rovnou zadat úkol. Když přidáš další boty, pomůžu ti mezi ně rozdělit "
    "práci, pohlídat průběh a shrnout výsledky. Co spolu zkusíme jako první?"
)


def install_new_file(path, contents):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as temp:
        temp.write(contents)
        temp.flush()
        try:
            os.link(temp.name, path)
        except FileExistsError:
            pass


def seed_welcome(home, domain):
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    # The same installation retry finds the row even if it stopped before naming it.
    digest = sha256(f"hobcrew-kapitan-welcome:{domain}".encode()).hexdigest()
    session_id = f"local-{digest}"
    with open_persistence(profile_scope(home=home)) as store:
        chat = store.sessions.get_by_title("Bot Chat")
        if chat is not None and chat.session_id != session_id:
            return
        if store.sessions.get(session_id) is None:
            store.sessions.create(NewSession(
                session_id=session_id, source="gui", model_config={"follow_profile_config": True},
            ))
        store.sessions.set_title(session_id, "Bot Chat")
        store.sessions.set_hidden(session_id, True)
        if store.sessions.get(session_id).message_count == 0:
            store.messages.append(session_id, NewMessage(role="assistant", content=WELCOME))


def seed_first_bot(home, domain):
    # A previous installation or a restored data directory has its own bot.
    for name in ("config.yaml", ".env", "profiles"):
        path = home / name
        if path.exists() or path.is_symlink():
            return

    # Leave existing identities alone and allow a partially written seed to resume.
    soul, profile, database = (home / name for name in ("SOUL.md", "profile.yaml", "state.db"))
    if database.is_symlink() or (database.exists() and not (soul.is_file() and profile.is_file())):
        return
    for path, contents in ((soul, SOUL), (profile, PROFILE)):
        if path.is_symlink() or (path.exists() and path.read_bytes() != contents.encode("utf-8")):
            return

    install_new_file(soul, SOUL)
    install_new_file(profile, PROFILE)
    with profile.open("rb") as installed_profile:
        fcntl.flock(installed_profile, fcntl.LOCK_EX)
        seed_welcome(home, domain)


if __name__ == "__main__":
    seed_first_bot(Path(sys.argv[1]), sys.argv[2])
