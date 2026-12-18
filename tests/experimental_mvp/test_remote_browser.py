"""Unit and web integration tests for interactive remote Chrome access."""

from __future__ import annotations

import base64
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest

from edgebot_web import ThreadingHTTPServer, make_handler
from experimental.mvp.human_tasks import HumanTaskStore
from experimental.mvp.remote_browser import (
    RemoteBrowserController,
    RemoteBrowserError,
    _safe_display_url,
    _validate_remote_url,
)


_FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16 + b"\xff\xd9"
_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self, _limit=None):
        return self._body


class _FakeHttpClient:
    def __init__(self, routes: dict[str, tuple[int, object]]):
        self._routes = routes

    def request(self, method, path, headers=None):
        self._path = path

    def getresponse(self):
        status, payload = self._routes[self._path]
        return _FakeHttpResponse(status, json.dumps(payload).encode())

    def close(self):
        return None


class _FakeWs:
    def __init__(self, responder):
        self._responder = responder
        self._queue: list[str] = []
        self.sent: list[dict] = []
        self.closed = False

    def send(self, raw: str):
        msg = json.loads(raw)
        self.sent.append(msg)
        result = self._responder(msg["method"], msg.get("params", {}))
        self._queue.append(json.dumps({"id": msg["id"], "result": result}))

    def recv(self, timeout=None):
        return self._queue.pop(0)

    def close(self):
        self.closed = True


class RemoteBrowserControllerTests(unittest.TestCase):
    def test_url_validation_and_sanitization(self):
        self.assertEqual(_validate_remote_url("https://www.linkedin.com/login"), "https://www.linkedin.com/login")
        self.assertEqual(_validate_remote_url("http://127.0.0.1:8080/oauth"), "http://127.0.0.1:8080/oauth")
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings",
                    "https://user:pass@example.com/login", "ftp://example.com", ""):
            with self.assertRaises(ValueError):
                _validate_remote_url(bad)
        self.assertEqual(
            _safe_display_url("https://accounts.google.com/o/oauth2/auth?code=secret123#frag"),
            "https://accounts.google.com/o/oauth2/auth",
        )
        self.assertEqual(
            _safe_display_url("https://user:secret@example.com/path?q=1"),
            "https://[redacted]@example.com/path",
        )

    def test_tabs_navigation_screenshot_and_actions(self):
        tabs_state = [
            {
                "id": "TAB_1",
                "type": "page",
                "title": "LinkedIn Login",
                "url": "https://www.linkedin.com/login?token=secret",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9229/devtools/page/TAB_1",
            },
            {
                "id": "DEVTOOLS",
                "type": "page",
                "title": "DevTools",
                "url": "devtools://devtools/bundled/inspector.html",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9229/devtools/page/DEVTOOLS",
            },
        ]
        commands: list[tuple[str, dict]] = []

        def ws_responder(method, params):
            commands.append((method, params))
            if method == "Target.createTarget":
                tabs_state.append({
                    "id": "TAB_2",
                    "type": "page",
                    "title": "Google",
                    "url": params["url"],
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9229/devtools/page/TAB_2",
                })
                return {"targetId": "TAB_2"}
            if method == "Target.closeTarget":
                tabs_state[:] = [t for t in tabs_state if t["id"] != params["targetId"]]
                return {"success": True}
            if method == "Page.captureScreenshot":
                raw = _FAKE_PNG if params.get("format") == "png" else _FAKE_JPEG
                return {"data": base64.b64encode(raw).decode()}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"clientWidth": 1000, "clientHeight": 800}}
            if method == "Page.getNavigationHistory":
                return {"currentIndex": 1, "entries": [{"id": 10}, {"id": 11}, {"id": 12}]}
            return {}

        def http_factory(host, port, _timeout):
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, 9229)
            return _FakeHttpClient({
                "/json/version": (200, {"webSocketDebuggerUrl": "ws://127.0.0.1:9229/devtools/browser/B1"}),
                "/json/list": (200, list(tabs_state)),
            })

        sockets: list[_FakeWs] = []

        def ws_connector(ws_url, **_kwargs):
            self.assertTrue(ws_url.startswith("ws://127.0.0.1:9229/devtools/"))
            ws = _FakeWs(ws_responder)
            sockets.append(ws)
            return ws

        ctrl = RemoteBrowserController(
            port_provider=lambda: 9229,
            http_client_factory=http_factory,
            ws_connector=ws_connector,
        )

        listed = ctrl.list_tabs()
        self.assertEqual(len(listed["tabs"]), 1)
        self.assertEqual(listed["tabs"][0]["url"], "https://www.linkedin.com/login")
        self.assertEqual(listed["selected_target_id"], "TAB_1")

        img, mime = ctrl.screenshot(fmt="jpeg")
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(img, _FAKE_JPEG)

        img_png, mime_png = ctrl.screenshot(fmt="png")
        self.assertEqual(mime_png, "image/png")
        self.assertEqual(img_png, _FAKE_PNG)

        ctrl.perform_action({"kind": "tap", "x": 0.5, "y": 0.25})
        ctrl.perform_action({"kind": "type", "text": "my-secret-password", "press_enter": True})
        ctrl.perform_action({"kind": "key", "keys": ["CTRL", "A"]})
        ctrl.perform_action({"kind": "scroll", "delta_y": 300})
        ctrl.go_back()
        ctrl.go_forward()

        self.assertIn(("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 500.0, "y": 200.0, "button": "left", "clickCount": 1}), commands)
        self.assertIn(("Input.insertText", {"text": "my-secret-password"}), commands)
        self.assertIn(("Page.navigateToHistoryEntry", {"entryId": 10}), commands)
        self.assertIn(("Page.navigateToHistoryEntry", {"entryId": 12}), commands)

        opened = ctrl.open_tab("https://accounts.google.com/signin")
        self.assertEqual(opened["selected_target_id"], "TAB_2")
        closed = ctrl.close_tab("TAB_2")
        self.assertEqual(closed["selected_target_id"], "TAB_1")

        ctrl.close()
        self.assertTrue(all(ws.closed for ws in sockets))

    def test_rejects_non_loopback_ws_url(self):
        ctrl = RemoteBrowserController(
            port_provider=lambda: 9229,
            http_client_factory=lambda *_a: _FakeHttpClient({
                "/json/list": (200, [{"id": "T1", "type": "page", "title": "x", "url": "https://example.com",
                                       "webSocketDebuggerUrl": "ws://192.168.1.5:9229/devtools/page/T1"}]),
            }),
        )
        with self.assertRaises(RemoteBrowserError):
            ctrl.list_tabs()


class _FakeChromeSession:
    def __init__(self):
        self.opened = False

    def status(self):
        return {"state": "running" if self.opened else "closed", "persistent_profile": True,
                "cdp_address": "127.0.0.1" if self.opened else None}

    def open(self):
        self.opened = True
        return self.status()

    def close(self):
        self.opened = False
        return self.status()


class _FakeRemoteBrowser:
    def __init__(self, session: _FakeChromeSession):
        self.session = session
        self.tabs = [{"target_id": "T1", "title": "Login", "url": "https://www.linkedin.com/login", "selected": True}]
        self.actions: list[dict] = []
        self.closed_called = False

    def _ensure(self):
        if not self.session.opened:
            raise RemoteBrowserError("The EdgeBot Chrome session is not running; open it first")

    def list_tabs(self, auto_select=True):
        self._ensure()
        return {"tabs": list(self.tabs), "selected_target_id": self.tabs[0]["target_id"] if self.tabs else None}

    def open_or_focus_url(self, url):
        self._ensure()
        self.tabs[0]["url"] = url
        return self.list_tabs()

    def select_tab(self, target_id):
        self._ensure()
        for t in self.tabs:
            t["selected"] = t["target_id"] == target_id
        return {"tabs": list(self.tabs), "selected_target_id": target_id}

    def open_tab(self, url="about:blank"):
        self._ensure()
        new_id = f"T{len(self.tabs) + 1}"
        for t in self.tabs:
            t["selected"] = False
        self.tabs.append({"target_id": new_id, "title": "New", "url": url, "selected": True})
        return {"tabs": list(self.tabs), "selected_target_id": new_id}

    def close_tab(self, target_id):
        self._ensure()
        self.tabs = [t for t in self.tabs if t["target_id"] != target_id]
        if self.tabs:
            self.tabs[0]["selected"] = True
        return {"tabs": list(self.tabs), "selected_target_id": self.tabs[0]["target_id"] if self.tabs else None}

    def navigate(self, url):
        self._ensure()
        self.tabs[0]["url"] = url
        return self.list_tabs()

    def screenshot(self, fmt="jpeg"):
        self._ensure()
        return (_FAKE_PNG, "image/png") if fmt == "png" else (_FAKE_JPEG, "image/jpeg")

    def perform_action(self, body):
        self._ensure()
        self.actions.append(body)
        return {"ok": True}

    def close(self):
        self.closed_called = True


class WebRemoteBrowserRoutesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="edgebot-rb-")
        self.catalog = Path(self.temp.name) / "edgebot-jobs.sqlite3"
        self.chrome_session = _FakeChromeSession()
        self.remote_browser = _FakeRemoteBrowser(self.chrome_session)
        handler = make_handler(
            self.catalog,
            pairing_code="test-pairing",
            chrome_session_factory=lambda: self.chrome_session,
            remote_browser_factory=lambda: self.remote_browser,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        self.cookie = None
        self.csrf = None

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def request(self, method, path, body=None, *, auth=True, csrf=True):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=2)
        encoded = json.dumps(body).encode() if body is not None else None
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        if encoded is not None:
            headers["Content-Type"] = "application/json"
        if auth and self.cookie:
            headers["Cookie"] = self.cookie
        if csrf and method in {"POST", "PUT"} and self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        conn.request(method, path, encoded, headers)
        resp = conn.getresponse()
        raw = resp.read()
        sc = resp.getheader("Set-Cookie")
        ct = resp.getheader("Content-Type", "")
        conn.close()
        if sc and "edgebot_session=" in sc:
            self.cookie = sc.split(";", 1)[0]
        parsed = json.loads(raw) if ct.startswith("application/json") else raw
        if isinstance(parsed, dict) and parsed.get("csrf"):
            self.csrf = parsed["csrf"]
        return resp.status, ct, parsed

    def authenticate(self):
        status, _, _ = self.request("POST", "/api/auth/setup",
                                    {"pairing_code": "test-pairing", "password": "synthetic-test-password"},
                                    auth=False, csrf=False)
        self.assertEqual(status, 200)

    def test_remote_browser_requires_auth_and_csrf(self):
        status, _, _ = self.request("GET", "/api/chrome/remote/tabs", auth=False)
        self.assertEqual(status, 401)
        self.authenticate()
        status, _, _ = self.request("POST", "/api/chrome/remote/open", {}, csrf=False)
        self.assertEqual(status, 403)

    def test_remote_browser_flow_and_html_controls(self):
        self.authenticate()
        status, ct, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ct)
        html_text = html.decode("utf-8")
        self.assertIn('id="chrome_remote_open"', html_text)
        self.assertIn('id="remote_browser_dialog"', html_text)
        self.assertIn("data-remote-login", html_text)

        status, _, tabs = self.request("GET", "/api/chrome/remote/tabs")
        self.assertEqual(status, 200)
        self.assertFalse(tabs["running"])

        status, _, opened = self.request("POST", "/api/chrome/remote/open",
                                         {"url": "https://www.linkedin.com/login", "open_chrome": True})
        self.assertEqual(status, 200)
        self.assertTrue(opened["running"])
        self.assertTrue(self.chrome_session.opened)

        status, ct, img = self.request("GET", "/api/chrome/remote/screen")
        self.assertEqual(status, 200)
        self.assertEqual(ct, "image/jpeg")
        self.assertEqual(img, _FAKE_JPEG)

        status, _, _ = self.request("POST", "/api/chrome/remote/tabs/open", {"url": "https://portal.gupy.io"})
        self.assertEqual(status, 200)
        status, _, _ = self.request("POST", "/api/chrome/remote/tabs/select", {"target_id": "T1"})
        self.assertEqual(status, 200)
        status, _, _ = self.request("POST", "/api/chrome/remote/navigate", {"url": "https://www.linkedin.com/feed"})
        self.assertEqual(status, 200)
        status, _, _ = self.request("POST", "/api/chrome/remote/action", {"kind": "tap", "x": 0.4, "y": 0.5})
        self.assertEqual(status, 200)
        self.assertEqual(self.remote_browser.actions[-1], {"kind": "tap", "x": 0.4, "y": 0.5})
        status, _, _ = self.request("POST", "/api/chrome/remote/tabs/close", {"target_id": "T2"})
        self.assertEqual(status, 200)

    def test_remote_login_complete_resumes_waiting_login_task(self):
        self.authenticate()
        with HumanTaskStore(self.catalog) as tasks:
            app_op = tasks.start_operation("application_preparation",
                message="Aguardando login.", checkpoint={"run_id": "run-123"},
                execution_id="exec-123", source="linkedin")
            tasks.transition(app_op["task_id"], "WAITING_FOR_HUMAN",
                expected_revision=app_op["revision"], message="Login necessário.")
            login_task = tasks.create("login", message="Faça login",
                checkpoint={"resume_action": "remote-auth", "resume_task_id": app_op["task_id"],
                            "login_url": "https://www.linkedin.com/login"},
                source="chrome-session")
            approval_task = tasks.create("operation_approval", message="Aprovação",
                checkpoint={"resume_action": "human-approved"}, source="edgebot")

        status, _, _ = self.request("POST", f"/api/human/tasks/{approval_task['task_id']}/remote-login-complete", {})
        self.assertEqual(status, 400)

        status, _, payload = self.request("POST", f"/api/human/tasks/{login_task['task_id']}/remote-login-complete", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task"]["state"], "COMPLETED")
        self.assertEqual(payload["task"]["result"]["issuer"], "remote-web-panel")

        with HumanTaskStore(self.catalog) as tasks:
            resumed = tasks.get(app_op["task_id"])
            self.assertEqual(resumed["state"], "COMPLETED")
            self.assertTrue(resumed["result"]["resumed"])


if __name__ == "__main__":
    unittest.main()
