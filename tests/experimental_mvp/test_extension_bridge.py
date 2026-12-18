import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from experimental.mvp.extension_bridge import ExtensionBridgeError, ExtensionBridgeServer


def _post(url: str, body: dict, timeout: float = 30) -> tuple[int, object | None]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        return response.status, (json.loads(raw) if raw else None)


class TestExtensionBridgeServer(unittest.IsolatedAsyncioTestCase):
    async def test_poll_command_roundtrip(self) -> None:
        server = ExtensionBridgeServer(host="127.0.0.1", port=0, poll_timeout=5)
        await server.start()
        try:
            base = f"http://127.0.0.1:{server.port}"
            loop = asyncio.get_running_loop()

            def extension_poll() -> None:
                status, cmd = _post(base + "/poll", {"clientId": "ext-1"})
                assert status == 200 and cmd is not None
                assert cmd["action"] == "list_tabs"
                _post(base + "/response", {
                    "id": cmd["id"],
                    "ok": True,
                    "result": [{"id": 1, "url": "https://example.com"}],
                })

            worker = loop.run_in_executor(None, extension_poll)
            await asyncio.wait_for(server.wait_until_connected(timeout=5), timeout=5)
            tabs = await server.list_tabs()
            self.assertEqual(tabs, [{"id": 1, "url": "https://example.com"}])
            await worker
        finally:
            await server.stop()

    async def test_command_waits_for_on_demand_poll(self) -> None:
        server = ExtensionBridgeServer(host="127.0.0.1", port=0, poll_timeout=5)
        await server.start()
        try:
            base = f"http://127.0.0.1:{server.port}"
            loop = asyncio.get_running_loop()

            async def extension_polls_later() -> None:
                await asyncio.sleep(0.2)

                def poll() -> None:
                    _status, cmd = _post(base + "/poll", {"clientId": "ext-2"})
                    assert cmd is not None
                    _post(base + "/response", {
                        "id": cmd["id"],
                        "ok": True,
                        "result": {"found": True},
                    })

                await loop.run_in_executor(None, poll)

            task = asyncio.create_task(extension_polls_later())
            # No extension yet: the command waits for the next on-demand poll.
            info = await server.send_command("get_active_tab", wait_for_client=5)
            self.assertEqual(info, {"found": True})
            await task
        finally:
            await server.stop()

    async def test_rejects_invalid_token_when_configured(self) -> None:
        server = ExtensionBridgeServer(host="127.0.0.1", port=0, token="secret-123", poll_timeout=2)
        await server.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                _post(f"http://127.0.0.1:{server.port}/poll", {"clientId": "ext"})
            self.assertEqual(ctx.exception.code, 401)
            self.assertFalse(server.is_connected)
        finally:
            await server.stop()

    async def test_command_without_client_raises(self) -> None:
        server = ExtensionBridgeServer(host="127.0.0.1", port=0)
        await server.start()
        try:
            with self.assertRaises(ExtensionBridgeError):
                await server.get_active_tab()
        finally:
            await server.stop()


class TestExtensionBridgeMCPTools(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_stdio_exposes_and_executes_extension_bridge_tools(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        python = Path(os.environ.get("EDGEBOT_TEST_PYTHON", sys.executable))
        with tempfile.TemporaryDirectory(prefix="edgebot-ext-mcp-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            env = {
                **os.environ,
                "EDGEBOT_EXTENSION_HOST": "127.0.0.1",
                "EDGEBOT_EXTENSION_PORT": "0",
                "EDGEBOT_EXTENSION_POLL_TIMEOUT": "1",
                "EDGEBOT_EXTENSION_WAIT_SECONDS": "0.5",
            }
            params = StdioServerParameters(
                command=str(python),
                args=["-m", "experimental.mvp.mcp_server", "--catalog", str(catalog)],
                cwd=str(Path.cwd()),
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools_resp = await session.list_tools()
                    names = {tool.name for tool in tools_resp.tools}
                    expected_tools = {
                        "edgebot_ext_status",
                        "edgebot_ext_stop",
                        "edgebot_ext_list_tabs",
                        "edgebot_ext_get_active_tab",
                        "edgebot_ext_open_tab",
                        "edgebot_ext_close_tab",
                        "edgebot_ext_activate_tab",
                        "edgebot_ext_navigate",
                        "edgebot_ext_reload_tab",
                        "edgebot_ext_go_back",
                        "edgebot_ext_go_forward",
                        "edgebot_ext_capture_screenshot",
                        "edgebot_ext_get_page_info",
                        "edgebot_ext_get_dom",
                        "edgebot_ext_click",
                        "edgebot_ext_fill",
                        "edgebot_ext_select_option",
                        "edgebot_ext_scroll",
                        "edgebot_ext_wait_for_selector",
                        "edgebot_ext_evaluate",
                    }
                    self.assertTrue(expected_tools.issubset(names), f"Missing: {expected_tools - names}")

                    # Without a polling extension, commands return a structured error.
                    err_resp = await session.call_tool("edgebot_ext_list_tabs", {})
                    err_payload = json.loads(err_resp.content[0].text)
                    self.assertFalse(err_payload["ok"])
                    self.assertEqual(err_payload["error"]["code"], "extension_bridge_error")

                    # The status call exposes the ephemeral bound port.
                    status_resp = await session.call_tool("edgebot_ext_status", {})
                    status_payload = json.loads(status_resp.content[0].text)
                    self.assertTrue(status_payload["ok"])
                    self.assertTrue(status_payload["running"])
                    self.assertFalse(status_payload["is_connected"])
                    port = status_payload["port"]
                    self.assertGreater(port, 0)

                    base = f"http://127.0.0.1:{port}"
                    stop_event = threading.Event()

                    def extension_loop() -> None:
                        while not stop_event.is_set():
                            try:
                                status, cmd = _post(base + "/poll", {"clientId": "chrome-ext-1"}, timeout=5)
                            except Exception:
                                time.sleep(0.1)
                                continue
                            if status == 204 or not cmd:
                                continue
                            if cmd["action"] == "list_tabs":
                                result = [{"id": 42, "url": "https://example.org", "active": True}]
                            elif cmd["action"] == "click":
                                result = {"clicked": cmd["params"]["selector"]}
                            else:
                                result = {"echo": cmd["action"]}
                            try:
                                _post(base + "/response", {
                                    "id": cmd["id"],
                                    "ok": True,
                                    "result": result,
                                }, timeout=5)
                            except Exception:
                                pass

                    extension_thread = threading.Thread(target=extension_loop, daemon=True)
                    extension_thread.start()
                    try:
                        connected_resp = await session.call_tool("edgebot_ext_status", {"wait_seconds": 5.0})
                        connected_payload = json.loads(connected_resp.content[0].text)
                        self.assertTrue(connected_payload["is_connected"])
                        self.assertIn("chrome-ext-1", connected_payload["connected_clients"])

                        tabs_resp = await session.call_tool("edgebot_ext_list_tabs", {})
                        tabs_payload = json.loads(tabs_resp.content[0].text)
                        self.assertTrue(tabs_payload["ok"])
                        self.assertEqual(tabs_payload["result"][0]["id"], 42)

                        click_resp = await session.call_tool("edgebot_ext_click", {"selector": "#apply-btn"})
                        click_payload = json.loads(click_resp.content[0].text)
                        self.assertTrue(click_payload["ok"])
                        self.assertEqual(click_payload["result"], {"clicked": "#apply-btn"})
                    finally:
                        stop_event.set()
                        extension_thread.join(timeout=5)

                    stop_resp = await session.call_tool("edgebot_ext_stop", {})
                    stop_payload = json.loads(stop_resp.content[0].text)
                    self.assertTrue(stop_payload["ok"])
                    self.assertTrue(stop_payload["stopped"])


if __name__ == "__main__":
    unittest.main()
