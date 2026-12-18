"""Real Chrome localhost login bridge smoke test. No external account/service."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import urllib.request
from urllib.error import URLError
import sys

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from edgebot.browser.chrome_cdp import ChromeCdpConfig
from edgebot.auth_remote import RemoteAuthBridge, _private_peer
from edgebot.chrome_session import ChromeSessionManager, find_chrome_executable
from edgebot.human_tasks import HumanTaskStore
from edgebot.job_discovery import DiscoveredJobStore


class LoginHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_GET(self):
        body = (b"<html><head><style>body{margin:0;font:20px sans-serif}input:first-child{position:fixed;left:20px;top:20px;width:260px;height:42px}input:nth-child(2){position:fixed;left:20px;top:80px;width:260px;height:42px}button{position:fixed;left:20px;top:140px;height:45px}</style></head><body><form method='post' action='/login'>"
                b"<input name='user' placeholder='User'>"
                b"<input name='password' type='password' placeholder='Password'>"
                b"<button>Sign in</button></form></body></html>" if self.path == "/login" else
                b"<html><body><h1>Account home</h1><p>Signed in</p><a href='/logout'>Sign out</a></body></html>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8", "replace")
        if "password=fixture-pass" in data:
            self.send_response(303)
            self.send_header("Location", "/home")
            self.end_headers()
        else:
            self.send_response(401)
            self.end_headers()


def main() -> int:
    assert _private_peer("100.64.10.10"), "Tailscale IPv4 must be accepted as private CGNAT space"
    chrome = find_chrome_executable()
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), LoginHandler)
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    root_url = f"http://127.0.0.1:{fixture.server_port}"
    with tempfile.TemporaryDirectory(prefix="edgebot-auth-remote-") as folder:
        root = Path(folder)
        catalog = root / "edgebot-jobs.sqlite3"
        manager = ChromeSessionManager(root / "profile", chrome_executable=chrome,
            cdp_config_factory=lambda port: ChromeCdpConfig(port, timeout_seconds=3,
                allow_auth_routes=True, allow_existing_origin_tabs=True, allow_session_headers=True))
        try:
            manager.open()
            adapter = manager.adapter
            tab = adapter.open_tab(root_url + "/login")
            with HumanTaskStore(catalog) as tasks:
                operation = tasks.start_operation("job_discovery", message="Search paused for login",
                    checkpoint={"resume_action": "repeat-public-discovery", "config": {
                        "role": "", "keywords": [], "sources": ["remotive"], "location": "",
                        "work_modes": ["remote"], "minimum_score": 0, "ashby_board": ""}},
                    execution_id="fixture-auth-resume", source="remotive")
                operation = tasks.transition(operation["task_id"], "WAITING_FOR_HUMAN",
                    expected_revision=operation["revision"], message="Waiting for browser login")
                task = tasks.create("login", message="Local fixture login", checkpoint={
                    "resume_action": "remote-auth", "resume_task_id": operation["task_id"]})
            with DiscoveredJobStore(catalog) as jobs:
                jobs.record_run("remotive", operation["created_at"], "completed", found_count=1)
            bridge = RemoteAuthBridge(adapter, catalog, task["task_id"], root_url + "/login", "127.0.0.1", ttl_seconds=60)
            page = urllib.request.urlopen(bridge.url, timeout=3).read().decode()
            assert "EdgeBot · acesso temporário" in page
            png = urllib.request.urlopen(bridge.url.rstrip("/") + "/screen", timeout=3).read()
            assert png.startswith(b"\x89PNG\r\n\x1a\n")
            width, height = adapter.visual_viewport()
            bridge._perform({"kind": "tap", "x": 100 / width, "y": 40 / height})
            bridge._perform({"kind": "type", "text": "fixture-user"})
            bridge._perform({"kind": "key", "keys": ["TAB"]})
            bridge._perform({"kind": "type", "text": "fixture-pass"})
            from edgebot.browser.chrome_cdp import _remote_value
            input_check = _remote_value(adapter._page.command("Runtime.evaluate", {
                "expression": "({user:document.querySelector('[name=user]').value==='fixture-user',password:document.querySelector('[name=password]').value==='fixture-pass',focus:document.activeElement.name==='password'})",
                "returnByValue": True}, 3, threading.Event()))
            assert input_check == {"user": True, "password": True, "focus": True}, "remote keyboard events did not reach the intended inputs"
            rect = _remote_value(adapter._page.command("Runtime.evaluate", {"expression":"(()=>{const r=document.querySelector('button').getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2}})()","returnByValue":True}, 3, threading.Event()))
            bridge._perform({"kind": "tap", "x": rect["x"] / width, "y": rect["y"] / height})
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                with HumanTaskStore(catalog) as tasks:
                    current = tasks.get(task["task_id"])
                if current["state"] == "COMPLETED":
                    break
                time.sleep(.1)
            assert adapter.inspect_page().url.endswith("/home"), "bridge did not authenticate the same Chrome tab"
            assert current["state"] == "COMPLETED" and current["result"]["resumed"] is True
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with HumanTaskStore(catalog) as tasks:
                    resumed_operation = tasks.get(operation["task_id"])
                if resumed_operation["state"] == "COMPLETED":
                    break
                time.sleep(.1)
            assert resumed_operation["state"] == "COMPLETED"
            assert resumed_operation["result"]["recovered_existing_run"] is True
            assert bridge.closed
            try:
                urllib.request.urlopen(bridge.url, timeout=1)
                raise AssertionError("remote listener remained reachable after authentication")
            except (URLError, OSError):
                pass

            adapter.navigate(root_url + "/login")
            with HumanTaskStore(catalog) as tasks:
                cancelled = tasks.create("login", message="Cancel fixture", checkpoint={"resume_action": "remote-auth"})
            cancel_bridge = RemoteAuthBridge(adapter, catalog, cancelled["task_id"], root_url + "/login", "127.0.0.1", ttl_seconds=60)
            cancel_bridge.cancel("Acesso encerrado pelo proprietário.")
            with HumanTaskStore(catalog) as tasks:
                assert tasks.get(cancelled["task_id"])["state"] == "CANCELLED"

            adapter.navigate(root_url + "/login")
            with HumanTaskStore(catalog) as tasks:
                expired = tasks.create("login", message="Expire fixture", checkpoint={"resume_action": "remote-auth"})
            expiry_bridge = RemoteAuthBridge(adapter, catalog, expired["task_id"], root_url + "/login", "127.0.0.1", ttl_seconds=30)
            expiry_bridge.expires = expiry_bridge.clock() - 1
            expiry_bridge._watch()
            with HumanTaskStore(catalog) as tasks:
                assert tasks.get(expired["task_id"])["state"] == "EXPIRED"
            assert expiry_bridge.closed
            print("AUTH-REMOTE localhost integration PASS: same Chrome tab, screenshot, click, keyboard, auth detection, task resume, cancel, expiry, listener cleanup.")
        finally:
            manager.close()
            fixture.shutdown()
            fixture.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
