"""Local HTTP long-poll bridge for controlling Chrome via the EdgeBot extension.

The extension is the initiator: its service worker polls this bridge for pending
commands (long poll) and posts the results back. The bridge never requires the
extension to be "pre-connected"; a command waits in the queue until the next
poll, which happens as soon as the extension's alarm wakes it.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
import uuid
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


class ExtensionBridgeError(RuntimeError):
    """Raised when an extension bridge operation fails."""


class ExtensionBridgeServer:
    """Loopback HTTP bridge that the EdgeBot Chrome extension polls on demand."""

    CLIENT_TTL_SECONDS = 60.0

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8766,
        token: str | None = None,
        poll_timeout: float = 20.0,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.poll_timeout = float(poll_timeout)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._commands: queue.Queue[dict[str, Any]] = queue.Queue()
        self._pending: dict[str, Future[Any]] = {}
        self._lock = threading.Lock()
        self._clients: dict[str, float] = {}
        self._connected_event = threading.Event()

    @property
    def is_connected(self) -> bool:
        return bool(self.connected_clients)

    @property
    def connected_clients(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            for client_id, seen in list(self._clients.items()):
                if now - seen > self.CLIENT_TTL_SECONDS:
                    self._clients.pop(client_id, None)
            return list(self._clients)

    async def start(self) -> None:
        """Start the HTTP bridge server."""
        if self._server is not None:
            return
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "EdgeBotExtensionBridge/1"

            def do_GET(self) -> None:  # noqa: N802 (http.server API)
                if urlsplit(self.path).path == "/health":
                    self._json(200, {
                        "connected": bridge.is_connected,
                        "clients": bridge.connected_clients,
                        "pending": bridge._commands.qsize(),
                    })
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                route = urlsplit(self.path).path
                if route == "/poll":
                    bridge._handle_poll(self)
                elif route == "/response":
                    bridge._handle_response(self)
                else:
                    self._json(404, {"error": "not found"})

            def _json(self, status: int, value: object | None) -> None:
                payload = b"" if value is None else json.dumps(value, ensure_ascii=False).encode()
                self.send_response(status)
                if value is not None:
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        server = ThreadingHTTPServer((self.host, self.port), Handler)
        server.daemon_threads = True
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever,
            name="edgebot-extension-bridge",
            daemon=True,
        )
        self._thread.start()

    async def stop(self) -> None:
        """Stop the bridge server and fail any pending commands."""
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(ExtensionBridgeError("Bridge server stopped."))
        while True:
            try:
                self._commands.get_nowait()
            except queue.Empty:
                break
        server, self._server = self._server, None
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 2.0)
            self._thread = None
        with self._lock:
            self._clients.clear()
        self._connected_event.clear()

    async def wait_until_connected(self, timeout: float = 30.0) -> None:
        """Wait until the extension polls the bridge at least once."""
        deadline = time.monotonic() + timeout
        while not self.is_connected:
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError()
            await asyncio.sleep(0.05)

    def _read_body(self, handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        try:
            length = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0:
            return {}
        raw = handler.rfile.read(length)
        try:
            value = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    def _authorized(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> bool:
        if not self.token:
            return True
        provided = body.get("token") or handler.headers.get("X-EdgeBot-Token")
        return provided == self.token

    def _handle_poll(self, handler: BaseHTTPRequestHandler) -> None:
        body = self._read_body(handler)
        if not self._authorized(handler, body):
            handler._json(401, {"error": "invalid token"})  # type: ignore[attr-defined]
            return
        client_id = str(body.get("clientId") or "default")
        with self._lock:
            self._clients[client_id] = time.monotonic()
        self._connected_event.set()
        try:
            command: dict[str, Any] | None = self._commands.get(timeout=self.poll_timeout)
        except queue.Empty:
            command = None
        finally:
            with self._lock:
                self._clients[client_id] = time.monotonic()
        if command is None:
            handler._json(204, None)  # type: ignore[attr-defined]
            return
        try:
            handler._json(200, command)  # type: ignore[attr-defined]
        except OSError:
            # The poller vanished while we were answering; keep the command.
            self._commands.put(command)
            raise

    def _handle_response(self, handler: BaseHTTPRequestHandler) -> None:
        body = self._read_body(handler)
        if not self._authorized(handler, body):
            handler._json(401, {"error": "invalid token"})  # type: ignore[attr-defined]
            return
        cmd_id = body.get("id")
        fut: Future[Any] | None = None
        if isinstance(cmd_id, str):
            with self._lock:
                fut = self._pending.pop(cmd_id, None)
        if fut is not None and not fut.done():
            if body.get("ok"):
                fut.set_result(body.get("result"))
            else:
                fut.set_exception(
                    ExtensionBridgeError(body.get("error") or "Unknown extension error")
                )
        handler._json(200, {"ok": True})  # type: ignore[attr-defined]

    async def send_command(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
        client_id: str | None = None,
        wait_for_client: float = 0.0,
    ) -> Any:
        """Queue a command for the extension and await its result."""
        if wait_for_client > 0 and not self.is_connected:
            try:
                await self.wait_until_connected(timeout=wait_for_client)
            except asyncio.TimeoutError:
                raise ExtensionBridgeError(
                    "Nenhuma extensão Chrome conectada ao EdgeBot."
                ) from None
        if not self.is_connected:
            raise ExtensionBridgeError("Nenhuma extensão Chrome conectada ao EdgeBot.")

        cmd_id = uuid.uuid4().hex
        fut: Future[Any] = Future()
        with self._lock:
            self._pending[cmd_id] = fut
        self._commands.put({
            "id": cmd_id,
            "action": action,
            "params": params or {},
        })
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=timeout)
        except asyncio.TimeoutError:
            with self._lock:
                self._pending.pop(cmd_id, None)
            raise ExtensionBridgeError(
                f"Extensão Chrome não respondeu em {timeout:g}s."
            ) from None

    # High-level convenience methods
    async def list_tabs(self) -> list[dict[str, Any]]:
        return await self.send_command("list_tabs")

    async def get_active_tab(self) -> dict[str, Any] | None:
        return await self.send_command("get_active_tab")

    async def open_tab(self, url: str = "about:blank", active: bool = True) -> dict[str, Any]:
        return await self.send_command("open_tab", {"url": url, "active": active})

    async def close_tab(self, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("close_tab", {"tabId": tab_id})

    async def activate_tab(self, tab_id: int) -> dict[str, Any]:
        return await self.send_command("activate_tab", {"tabId": tab_id})

    async def navigate(self, url: str, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("navigate", {"url": url, "tabId": tab_id})

    async def reload_tab(self, tab_id: int | None = None, bypass_cache: bool = False) -> dict[str, Any]:
        return await self.send_command("reload_tab", {"tabId": tab_id, "bypassCache": bypass_cache})

    async def go_back(self, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("go_back", {"tabId": tab_id})

    async def go_forward(self, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("go_forward", {"tabId": tab_id})

    async def capture_screenshot(self, tab_id: int | None = None, fmt: str = "png") -> dict[str, Any]:
        return await self.send_command("capture_screenshot", {"tabId": tab_id, "format": fmt})

    async def get_page_info(self, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("get_page_info", {"tabId": tab_id})

    async def get_dom(
        self,
        selector: str = "body",
        tab_id: int | None = None,
        all_elements: bool = False,
        include_html: bool = False,
        limit: int = 50,
    ) -> Any:
        return await self.send_command(
            "get_dom",
            {
                "selector": selector,
                "tabId": tab_id,
                "all": all_elements,
                "includeHtml": include_html,
                "limit": limit,
            },
        )

    async def click(self, selector: str, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("click", {"selector": selector, "tabId": tab_id})

    async def fill(self, selector: str, value: str, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("fill", {"selector": selector, "value": value, "tabId": tab_id})

    async def select_option(self, selector: str, value: str, tab_id: int | None = None) -> dict[str, Any]:
        return await self.send_command("select_option", {"selector": selector, "value": value, "tabId": tab_id})

    async def scroll(
        self,
        x: int = 0,
        y: int = 0,
        selector: str | None = None,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        return await self.send_command("scroll", {"x": x, "y": y, "selector": selector, "tabId": tab_id})

    async def wait_for_selector(
        self,
        selector: str,
        timeout_ms: int = 10000,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        return await self.send_command(
            "wait_for_selector",
            {"selector": selector, "timeoutMs": timeout_ms, "tabId": tab_id},
            timeout=(timeout_ms / 1000.0) + 5.0,
        )

    async def evaluate(
        self,
        script: str,
        tab_id: int | None = None,
        world: str = "MAIN",
    ) -> Any:
        return await self.send_command("evaluate", {"script": script, "tabId": tab_id, "world": world})


async def _run_cli() -> None:
    server = ExtensionBridgeServer()
    await server.start()
    print(f"EdgeBot Extension Bridge ouvindo em http://{server.host}:{server.port}")
    print("A extensão Chrome conecta sob demanda; não é preciso prepará-la antes.")
    try:
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()


def main() -> None:
    asyncio.run(_run_cli())


if __name__ == "__main__":
    main()
