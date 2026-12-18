"""Synthetic loopback CDP protocol tests; no Chrome or external service is used."""

from __future__ import annotations

import json
import socket
import threading
import time
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from websockets.http11 import Response
from websockets.datastructures import Headers
from websockets.sync.server import Server, ServerConnection, serve

from edgebot.browser.chrome_cdp import (
    CdpCancelledError,
    CdpConfigurationError,
    CdpDisconnectedError,
    CdpElementError,
    CdpEvidence,
    CdpProtocolError,
    CdpState,
    CdpTimeoutError,
    ChromeCdpAdapter,
    ChromeCdpConfig,
)
from edgebot.browser.chrome_factory import attach_local_chrome
from edgebot.application_flow import MatchPolicy
from edgebot.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline, LinkedInJobProvider


class CdpProtocolSimulator:
    """Small, deterministic CDP endpoint bound to IPv4 loopback only."""

    def __init__(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.port = sock.getsockname()[1]
        self._lock = threading.Lock()
        self._targets = {
            "page-1": "http://127.0.0.1:8000/start",
            "external-tab": "https://www.linkedin.com/jobs/view/777",
        }
        self._connections: list[ServerConnection] = []
        self._page_commands: list[tuple[str, dict]] = []
        self._fetch_acks: list[tuple[str, dict]] = []
        self._server: Server = serve(self._handler, sock=sock, process_request=self._http)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _http(self, connection, request):
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None
        if request.path == "/json/version":
            payload = {"Browser": "Chrome/0.0 synthetic", "webSocketDebuggerUrl": self._ws("browser", "browser-1")}
        elif request.path == "/json/list":
            with self._lock:
                targets = list(self._targets.items())
            payload = [{
                "id": target_id, "type": "page", "title": "Synthetic local page",
                "url": url, "webSocketDebuggerUrl": self._ws("page", target_id),
            } for target_id, url in targets]
        else:
            return Response(404, "Not Found", Headers([("Content-Length", "0")]), b"")
        body = json.dumps(payload).encode()
        return Response(200, "OK", Headers([("Content-Type", "application/json"),
                                             ("Content-Length", str(len(body)))]), body)

    def _ws(self, kind: str, target: str) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/{kind}/{target}"

    def _handler(self, connection: ServerConnection) -> None:
        path = connection.request.path
        with self._lock:
            self._connections.append(connection)
        while True:
            try:
                message = json.loads(connection.recv())
            except Exception:
                return
            method = message.get("method")
            params = message.get("params", {})
            command_id = message.get("id")
            if path.startswith("/devtools/page/"):
                with self._lock:
                    self._page_commands.append((method, params))
            if method == "Target.createTarget":
                target_id = "page-created"
                with self._lock:
                    self._targets[target_id] = params.get("url", "about:blank")
                result = {"targetId": target_id}
            elif method == "Target.closeTarget":
                with self._lock:
                    closed = self._targets.pop(params.get("targetId"), None) is not None
                result = {"success": closed}
            elif method == "Browser.getWindowForTarget":
                result = {"windowId": 1}
            elif method == "Page.getLayoutMetrics":
                result = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}}
            elif method == "Page.captureScreenshot":
                result = {"data": "iVBORw0KGgo="}
            elif method == "Input.dispatchMouseEvent" or method == "Input.dispatchKeyEvent" or method == "Input.insertText":
                result = {}
            elif method == "Page.navigate":
                with self._lock:
                    self._targets[path.rsplit("/", 1)[-1]] = params["url"]
                if params["url"].startswith("https://www.linkedin.com/"):
                    for request_id, request_url, ack_method in (
                        ("request-allow", "https://www.linkedin.com/jobs/view/123", "Fetch.continueRequest"),
                        ("request-block", "https://offsite.invalid/redirect", "Fetch.failRequest"),
                        ("request-cookie", "https://www.linkedin.com/jobs/view/124", "Fetch.failRequest"),
                    ):
                        connection.send(json.dumps({"method": "Fetch.requestPaused", "params": {
                            "requestId": request_id, "request": {
                                "url": request_url,
                                "headers": {"Cookie": "synthetic-cookie"} if request_id == "request-cookie" else {},
                            },
                        }}))
                        ack = json.loads(connection.recv())
                        with self._lock:
                            self._fetch_acks.append((ack.get("method"), ack.get("params", {})))
                        connection.send(json.dumps({"id": ack["id"], "result": {}}))
                connection.send(json.dumps({"method": "Page.loadEventFired", "params": {"timestamp": 1.0}}))
                result = {"frameId": "frame-1", "loaderId": "loader-1"}
            elif method == "Runtime.evaluate":
                expression = params.get("expression", "")
                result = None
                if "document.hasFocus()" in expression:
                    result = {"result": {"type": "boolean", "value": True}}
                elif "activeElement" in expression or "verify you are human" in expression or "elementFromPoint" in expression:
                    result = {"result": {"type": "boolean", "value": False}}
                elif "BAD_SELECTOR_MARKER" in expression:
                    result = {"result": {"type": "undefined"}, "exceptionDetails": {"text": "synthetic selector error"}}
                elif "input[type=password]" in expression:
                    value = {"ok": False, "reason": "unsafe_element"}
                    result = {"result": {"type": "object", "value": value}}
                elif "const cards =" in expression:
                    value = [{"stable_id": "123", "href": "https://www.linkedin.com/jobs/view/123?trackingId=fixture",
                              "fields": [["title", "Python Software Engineer"], ["company", "Synthetic Co"],
                                         ["location", "São Paulo, Brazil"], ["work_mode", "Remote"],
                                         ["description", "Python and SQL engineering role"],
                                         ["published_at", "2026-11-10T09:00:00Z"]]}]
                elif "document.querySelectorAll" in expression:
                    with self._lock:
                        current_url = self._targets.get(path.rsplit("/", 1)[-1], "http://127.0.0.1:8000/start")
                    value = {"title": "Synthetic local page", "href": current_url,
                             "elements": [{"tag": "input", "id": "query", "name": "q", "type": "text",
                                           "role": "", "label": "Synthetic search", "disabled": False},
                                          {"tag": "button", "id": "safe", "name": "", "type": "button",
                                           "role": "", "label": "Expand details", "disabled": False}]}
                elif "data-edgebot-safe-action" in expression:
                    value = {"ok": True}
                elif "document.querySelector" in expression:
                    value = {"ok": True}
                else:
                    value = None
                if result is None:
                    result = {"result": {"type": "object" if isinstance(value, dict) else "undefined", "value": value}}
            else:
                result = {}
            if command_id is not None:
                connection.send(json.dumps({"id": command_id, "result": result}))

    def drop_page(self) -> None:
        with self._lock:
            targets = tuple(self._connections)
        for connection in targets:
            if connection.request.path.startswith("/devtools/page/"):
                try:
                    connection.close(1011, "synthetic disconnect")
                except Exception:
                    pass
                return

    def emit_page_event(self, method: str, params: dict | None = None) -> None:
        with self._lock:
            connection = next((item for item in self._connections
                               if item.request.path.startswith("/devtools/page/")), None)
        if connection is None:
            raise RuntimeError("simulator has no connected page")
        connection.send(json.dumps({"method": method, "params": params or {}}))

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=2)


class ChromeCdpProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.simulator = CdpProtocolSimulator()
        self.adapter = ChromeCdpAdapter(ChromeCdpConfig(self.simulator.port, timeout_seconds=0.5))

    def tearDown(self) -> None:
        self.adapter.close()
        self.simulator.close()

    def test_connect_list_tabs_navigate_events_and_inspect(self) -> None:
        tabs = self.adapter.initialize()
        self.assertEqual(self.adapter.state, CdpState.CONNECTED)
        self.assertEqual([tab.target_id for tab in tabs], ["page-1"])
        self.adapter.select_tab("page-1")
        self.assertEqual(self.adapter.state, CdpState.TAB_SELECTED)
        self.adapter.navigate("http://127.0.0.1:8000/jobs")
        self.simulator.emit_page_event("Page.domContentEventFired", {"timestamp": 2.0})
        event = self.adapter.wait_for_event("Page.domContentEventFired", timeout_seconds=0.2)
        self.assertEqual(event["timestamp"], 2.0)
        state = self.adapter.inspect_page()
        self.assertEqual(state.title, "Synthetic local page")
        self.assertEqual(state.elements[0].name, "q")

    def test_visual_adapter_captures_active_tab_and_dispatches_bounded_input(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        target = self.adapter.visual_target()
        self.assertEqual(target["target_id"], "page-1")
        self.assertEqual(target["window_id"], 1)
        self.assertTrue(target["focused"])
        self.assertEqual(self.adapter.visual_viewport(), (800, 600))
        self.assertTrue(self.adapter.visual_capture().startswith(b"\x89PNG\r\n\x1a\n"))
        self.adapter.visual_move(10, 20)
        self.adapter.visual_click(10, 20, click_count=2)
        self.adapter.visual_type_text("fixture text")
        self.adapter.visual_press_keys(("CTRL", "A"))
        self.adapter.visual_scroll(10, 20, 0, 100)
        self.assertTrue(any(method == "Input.insertText" for method, _ in self.simulator._page_commands))
        self.assertFalse(self.adapter.visual_security_challenge())
        with self.assertRaises(CdpConfigurationError):
            self.adapter.visual_click(801, 20)

    def test_tab_create_close_and_select(self) -> None:
        self.adapter.initialize()
        tab = self.adapter.open_tab("http://127.0.0.1:8000/new")
        self.assertEqual(tab.target_id, "page-created")
        self.assertTrue(self.adapter.close_tab(tab.target_id))
        with self.assertRaises(CdpConfigurationError):
            self.adapter.close_tab("external-tab")

    def test_rejects_external_or_malformed_navigation_and_websocket_origins(self) -> None:
        with self.assertRaises(CdpConfigurationError):
            self.adapter.navigate("https://example.invalid/")
        with self.assertRaises(CdpConfigurationError):
            self.adapter._validate_websocket_url("ws://192.0.2.1:9222/devtools/page/x", kind="page")
        with self.assertRaises(CdpConfigurationError):
            self.adapter._validate_websocket_url("ws://user@127.0.0.1:1/devtools/page/x", kind="page")

    def test_exact_https_allowlist_and_redirect_interception(self) -> None:
        with self.assertRaises(CdpConfigurationError):
            self.adapter._validate_navigation_url("https://www.linkedin.com/jobs/view/123")
        adapter = ChromeCdpAdapter(ChromeCdpConfig(
            self.simulator.port, timeout_seconds=0.5, allowed_origins=("https://www.linkedin.com",),
        ))
        try:
            self.assertEqual([tab.target_id for tab in adapter.initialize()], ["page-1"])
            tab = adapter.open_tab("https://www.linkedin.com/jobs/view/123")
            self.assertEqual(tab.target_id, "page-created")
            self.assertEqual(adapter.blocked_external_request_count, 2)
            self.assertIn(("Fetch.continueRequest", {"requestId": "request-allow"}), self.simulator._fetch_acks)
            self.assertIn(("Fetch.failRequest", {"requestId": "request-block", "errorReason": "BlockedByClient"}), self.simulator._fetch_acks)
            self.assertIn(("Fetch.failRequest", {"requestId": "request-cookie", "errorReason": "BlockedByClient"}), self.simulator._fetch_acks)
            with tempfile.TemporaryDirectory(prefix="edgebot-job-catalog-") as directory:
                catalog_path = Path(directory) / "edgebot-jobs.sqlite3"
                with DiscoveredJobStore(catalog_path) as store:
                    pipeline = JobDiscoveryPipeline(LinkedInJobProvider(), store)
                    result = pipeline.run_profile(
                        adapter, SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7}),
                        MatchPolicy(frozenset({"python", "sql"}), 50,
                                    frozenset({"fixture:location:sp"}), frozenset({"remote"})),
                        location_refs={"são paulo, brazil": "fixture:location:sp"},
                    )
                    self.assertEqual(len(result.discovered), 1)
                    self.assertEqual(result.discovered[0].stable_key, "linkedin:123")
                    self.assertEqual(result.matches[0].score, 100)
                    self.assertTrue(result.matches[0].eligible)
                    self.assertEqual(result.inserted, 1)
                    repeated = pipeline.run_profile(
                        adapter, SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7}),
                        MatchPolicy(frozenset({"python", "sql"}), 50,
                                    frozenset({"fixture:location:sp"}), frozenset({"remote"})),
                        location_refs={"são paulo, brazil": "fixture:location:sp"},
                    )
                    self.assertEqual(repeated.inserted, 0)
                    self.assertEqual(len(store.list_jobs()), 1)
                with DiscoveredJobStore(catalog_path) as reopened:
                    restored = reopened.get("linkedin:123")
                    self.assertIsNotNone(restored)
                    self.assertEqual(restored[0].title, "Python Software Engineer")
                    self.assertEqual(restored[1].score, 100)
            with self.assertRaises(CdpConfigurationError):
                adapter.navigate("https://offsite.invalid/jobs")
        finally:
            adapter.close()

    def test_text_fill_and_safe_action_do_not_expose_values(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        marker = "SYNTHETIC_VALUE_NEVER_LOGGED"
        self.adapter.fill_text("#query", marker)
        self.adapter.click("#safe")
        self.assertNotIn(marker, repr(self.adapter.capture_evidence()))
        with self.assertRaises(CdpElementError):
            self.adapter.fill_text("input[type=password]", "synthetic")
        with self.assertRaises(CdpProtocolError):
            self.adapter.fill_text("BAD_SELECTOR_MARKER", "synthetic")

    def test_metadata_evidence_contains_no_page_text_or_path(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        evidence = self.adapter.capture_evidence()
        self.assertIsInstance(evidence, CdpEvidence)
        self.assertEqual(evidence.origin, "http://127.0.0.1:8000")
        self.assertFalse(hasattr(evidence, "path"))
        self.assertFalse(hasattr(evidence, "title"))

    def test_event_timeout_cancellation_disconnect_and_reconnect(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        with self.assertRaises(CdpTimeoutError):
            self.adapter.wait_for_event("Page.domContentEventFired", timeout_seconds=0.05)
        outcome: list[type[BaseException]] = []

        def wait() -> None:
            try:
                self.adapter.wait_for_event("Page.domContentEventFired", timeout_seconds=2)
            except BaseException as exc:
                outcome.append(type(exc))

        worker = threading.Thread(target=wait)
        worker.start()
        time.sleep(0.03)
        self.adapter.cancel()
        self.assertEqual(self.adapter.state, CdpState.CANCELLED)
        worker.join(timeout=1)
        self.assertEqual(outcome, [CdpCancelledError])

    def test_explicit_reconnect_preserves_target_without_replaying_navigation(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        self.adapter.navigate("http://127.0.0.1:8000/once")
        self.adapter.reconnect()
        self.assertEqual(self.adapter.inspect_page().title, "Synthetic local page")
        navigations = [params["url"] for method, params in self.simulator._page_commands if method == "Page.navigate"]
        self.assertEqual(navigations, ["http://127.0.0.1:8000/once"])

    def test_page_disconnect_is_reported_and_not_retried(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        self.simulator.drop_page()
        time.sleep(0.03)
        with self.assertRaises(CdpDisconnectedError):
            self.adapter.navigate("http://127.0.0.1:8000/after-drop")

    def test_close_is_idempotent_and_cancels_future_operations(self) -> None:
        self.adapter.initialize()
        self.adapter.select_tab("page-1")
        self.adapter.close()
        self.adapter.close()
        self.assertEqual(self.adapter.state, CdpState.CLOSED)
        with self.assertRaises(CdpDisconnectedError):
            self.adapter.list_tabs()

    def test_explicit_factory_does_not_change_synthetic_factory_or_launch_chrome(self) -> None:
        adapter = attach_local_chrome(ChromeCdpConfig(self.simulator.port))
        self.assertIsInstance(adapter, ChromeCdpAdapter)
        self.assertIsNone(adapter._browser)
        adapter.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
