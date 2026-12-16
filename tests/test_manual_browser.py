import http.server
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from hobcrew_browser_handoff.manual_browser import ManualBrowser, browser_launcher
from bots.desktop import runtime
from browser import desktop_profile as browser, session as browser_session


@unittest.skipUnless(os.environ.get("HOBCREW_TEST_BROWSER") == "1", "requires the browser Docker image")
class ManualBrowserIntegrationTest(unittest.TestCase):
    def test_manual_page_keeps_its_session_when_control_returns(self):
        events = queue.Queue()

        class Fixture(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == "/status":
                    events.put(url.query)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if url.path == "/":
                    self.wfile.write(b"""<script>
                      const signedIn = document.cookie.includes('fixture=signed-in');
                      if (navigator.webdriver === false)
                        document.cookie = 'fixture=signed-in; Path=/';
                      fetch('/status?' + navigator.webdriver + ',' + signedIn);
                    </script>""")

            def log_message(self, *_):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                self.check_switch(server.server_port, events)
            finally:
                server.shutdown()
                worker.join()

    def check_switch(self, port, events):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with subprocess.Popen(["Xvnc", ":97", "-rfbport", "-1", "-rfbunixpath", str(home / "rfb.sock"),
                                   "-SecurityTypes", "None", "-nolisten", "tcp", "-ac"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as display:
                try:
                    self.assertTrue(ManualBrowser._wait_until(
                        lambda: Path("/tmp/.X11-unix/X97").exists(), 5, process=display))
                    self.run_browser(home, port, events)
                finally:
                    display.terminate()

    def run_browser(self, home, port, events):
        profile = home / "browser"
        executable = shutil.which("chromium")
        self.assertIsNotNone(executable)
        display = {"DISPLAY": ":97"}
        handoff = ManualBrowser(home)
        children = []
        spawn_browser = handoff._spawn

        def watch_process(argv):
            process = spawn_browser(argv)
            children.append(process)
            return process

        with (patch.object(runtime, "host_published_env", return_value=display),
              patch.object(browser_session, "build_browser_env", return_value={**os.environ, **display}),
              patch.object(browser, "profile_dir", return_value=profile),
              patch.object(browser, "executable", return_value=executable),
              patch.object(handoff, "_spawn", side_effect=watch_process)):
            argv = browser.dock_argv(executable, str(profile))
            original = subprocess.Popen([*argv, f"http://127.0.0.1:{port}/"], env={**os.environ, **display},
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.assertEqual(events.get(timeout=10), "true,false")
                handoff.start()
                self.assertEqual(events.get(timeout=10), "false,false")
                self.assertIsNone(browser_launcher.running_instance(str(profile)))
                handoff.close()
                self.assertEqual(events.get(timeout=10), "true,true")
            finally:
                for process in [*reversed(children), original]:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=5)
