"""Switch a bot's Chromium profile between automation and human-only input."""

import signal
import subprocess
from threading import Thread
import time

try:
    import browser.launcher as browser_launcher
except ModuleNotFoundError as exc:
    if exc.name not in {"browser", "browser.launcher"}:
        raise
    import tools.browser_launcher as browser_launcher


START_TIMEOUT = 8
CLOSE_TIMEOUT = 4


class ManualBrowser:
    def __init__(self, home):
        self.home = home
        self.manual = None
        self.restore = False

    def start(self):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from bots.desktop import runtime
        from browser import desktop_profile as browser
        from browser.session import build_browser_env
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import connect

        token = set_hermes_home_override(self.home)
        try:
            profile = browser.profile_dir().resolve()
            if not profile.is_relative_to(self.home):
                raise RuntimeError("Browser profile is outside the bot's home")
            executable = browser.executable()
            if not executable or not runtime.host_published_env().get("DISPLAY"):
                raise RuntimeError("The bot's local browser desktop is unavailable")
            self.profile = str(profile)
            self.env = build_browser_env()
            automated = browser_launcher.build_chromium_argv(
                executable, self.profile, packaged=False, headed=True, sandbox_bypass=True,
                extra_args=browser.SHARED_PROFILE_ARGS,
            )
            self.automation_argv = [*automated[:-1], "--restore-last-session"]
            manual_argv = [arg for arg in browser.dock_argv(executable, self.profile)
                           if not arg.startswith("--remote-debugging-") and arg != "--test-type"]
        finally:
            reset_hermes_home_override(token)

        instance = browser_launcher.running_instance(self.profile)
        if not instance:
            raise RuntimeError("The bot's browser is no longer running")
        port, path, _ = instance
        if not path.startswith("/devtools/browser/"):
            raise RuntimeError("Unexpected browser debugging endpoint")
        try:
            with connect(f"ws://127.0.0.1:{port}{path}", proxy=None,
                         open_timeout=2, close_timeout=1) as socket:
                socket.send('{"id":1,"method":"Browser.close"}')
                self.restore = True
        except WebSocketException as exc:
            raise RuntimeError("Could not close the bot's browser") from exc
        if not self._wait_until(lambda: not browser_launcher._live_local_holder(self.profile), CLOSE_TIMEOUT):
            raise RuntimeError("The bot's browser did not shut down")

        self.manual = self._spawn([*manual_argv, "--restore-last-session"])
        if not self._wait_until(lambda: (
            browser_launcher._singleton_pid(self.profile) == self.manual.pid
            and browser_launcher._cmdline_names_dir(self.manual.pid, self.profile)
        ), START_TIMEOUT, process=self.manual):
            raise RuntimeError("The manual browser did not start")
        if browser_launcher.running_instance(self.profile):
            raise RuntimeError("The manual browser exposed an automation endpoint")

    def close(self):
        if self.manual is not None and self.manual.poll() is None:
            # Chromium treats SIGINT as a normal quit, flushing cookies and saving tabs.
            self.manual.send_signal(signal.SIGINT)
            self.manual.wait(timeout=CLOSE_TIMEOUT)
        if not self.restore or browser_launcher.running_instance(self.profile):
            return
        if browser_launcher._live_local_holder(self.profile):
            raise RuntimeError("Another browser still holds the profile")
        automated = self._spawn(self.automation_argv)
        Thread(target=automated.wait, name="hobcrew-browser-reaper", daemon=True).start()
        if not self._wait_until(lambda: browser_launcher.running_instance(self.profile),
                                START_TIMEOUT, process=automated):
            raise RuntimeError("The bot's browser did not restart")

    def _spawn(self, argv):
        return subprocess.Popen(argv, env=self.env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def _wait_until(check, timeout, *, process=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                return False
            if check():
                return True
            time.sleep(0.1)
        return False
