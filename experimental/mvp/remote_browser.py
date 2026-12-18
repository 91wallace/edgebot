"""Interactive remote controller for EdgeBot's dedicated Chrome session.

Connects strictly to Chrome's loopback DevTools endpoint (127.0.0.1) managed by
ChromeSessionManager and exposes bounded tab management, viewport screenshots,
and user input actions for the authenticated Web Panel. Never enables request
interception on the interactive page so logins, CDNs, MFA, and OAuth flows work
natively; never logs or persists typed text, cookies, or CDP credentials.
"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
import http.client
import json
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from websockets.sync.client import ClientConnection, connect

from experimental.mvp.chrome_session import ChromeSessionError, ChromeSessionManager


class RemoteBrowserError(RuntimeError):
    """Safe, non-sensitive error from the remote browser controller."""


_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
_WS_PATH_RE = re.compile(r"^/devtools/(?:browser|page)/[A-Za-z0-9._-]{1,160}$")
_MAX_HTTP_BODY = 1_048_576
_MAX_WS_MESSAGE = 12_000_000
_MAX_EVENTS = 128

_MODIFIERS: dict[str, tuple[str, str, int, int]] = {
    "CTRL": ("Control", "ControlLeft", 17, 2),
    "ALT": ("Alt", "AltLeft", 18, 1),
    "SHIFT": ("Shift", "ShiftLeft", 16, 8),
    "META": ("Meta", "MetaLeft", 91, 4),
}

_NAMED_KEYS: dict[str, tuple[str, str, int]] = {
    "ENTER": ("Enter", "Enter", 13),
    "TAB": ("Tab", "Tab", 9),
    "ESC": ("Escape", "Escape", 27),
    "ESCAPE": ("Escape", "Escape", 27),
    "BACKSPACE": ("Backspace", "Backspace", 8),
    "DELETE": ("Delete", "Delete", 46),
    "SPACE": (" ", "Space", 32),
    "ARROWUP": ("ArrowUp", "ArrowUp", 38),
    "ARROWDOWN": ("ArrowDown", "ArrowDown", 40),
    "ARROWLEFT": ("ArrowLeft", "ArrowLeft", 37),
    "ARROWRIGHT": ("ArrowRight", "ArrowRight", 39),
    "HOME": ("Home", "Home", 36),
    "END": ("End", "End", 35),
    "PAGEUP": ("PageUp", "PageUp", 33),
    "PAGEDOWN": ("PageDown", "PageDown", 34),
}


def _validate_remote_url(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("URL inválida.")
    candidate = url.strip()
    if not candidate or len(candidate) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        raise ValueError("URL inválida ou fora do limite permitido.")
    parsed = urlsplit(candidate)
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Apenas URLs http:// ou https:// são permitidas.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs com usuário ou senha embutidos não são permitidas.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Porta da URL inválida.") from exc
    return candidate


def _safe_display_url(url: str) -> str:
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "[invalid URL]"
    if parsed.scheme not in {"http", "https"}:
        if url == "about:blank":
            return "about:blank"
        return "[non-http URL]"
    if parsed.username is not None or parsed.password is not None:
        host = parsed.hostname or ""
        return f"{parsed.scheme}://[redacted]@{host}{parsed.path}"
    # Strip query string and fragment so OAuth codes/tokens never reach UI state or logs.
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _redact_title(title: str) -> str:
    if not isinstance(title, str):
        return ""
    cleaned = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in title).strip()
    return cleaned[:200]


@dataclass(frozen=True, slots=True)
class RemoteTab:
    target_id: str
    title: str
    url: str


class _RemoteChannel:
    """Thread-safe synchronous CDP WebSocket command channel."""

    def __init__(self, websocket: ClientConnection) -> None:
        self._ws = websocket
        self._lock = threading.RLock()
        self._next_id = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._closed = False

    def command(self, method: str, params: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        if not isinstance(method, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,127}", method):
            raise RemoteBrowserError("invalid CDP method")
        with self._lock:
            if self._closed:
                raise RemoteBrowserError("CDP channel is closed")
            self._next_id += 1
            command_id = self._next_id
            try:
                self._ws.send(json.dumps({"id": command_id, "method": method, "params": params or {}},
                                         separators=(",", ":")))
            except Exception as exc:
                raise RemoteBrowserError("CDP send failed") from exc
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RemoteBrowserError(f"CDP command timed out: {method}")
                try:
                    raw = self._ws.recv(timeout=min(remaining, 0.25))
                except TimeoutError:
                    continue
                except Exception as exc:
                    raise RemoteBrowserError("CDP connection closed while awaiting a response") from exc
                message = self._decode(raw)
                if message.get("id") == command_id:
                    if "error" in message:
                        error = message["error"]
                        code = error.get("code") if isinstance(error, dict) else None
                        raise RemoteBrowserError(f"CDP command failed: {method} (code={code})")
                    result = message.get("result", {})
                    if not isinstance(result, dict):
                        raise RemoteBrowserError("CDP result must be an object")
                    return result
                if "method" in message:
                    self._events.append(message)

    @staticmethod
    def _decode(raw: str | bytes) -> dict[str, Any]:
        if not isinstance(raw, str) or len(raw.encode("utf-8", "replace")) > _MAX_WS_MESSAGE:
            raise RemoteBrowserError("invalid or oversized CDP message")
        try:
            message = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise RemoteBrowserError("malformed CDP message") from exc
        if not isinstance(message, dict):
            raise RemoteBrowserError("CDP message must be an object")
        return message

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._ws.close()
            except Exception:
                pass


class RemoteBrowserController:
    """Interactive loopback CDP controller for human remote login/navigation."""

    def __init__(self, chrome_session: ChromeSessionManager | None = None, *,
                 port_provider: Callable[[], int] | None = None,
                 timeout_seconds: float = 5.0,
                 http_client_factory: Callable[[str, int, float], Any] | None = None,
                 ws_connector: Callable[..., Any] | None = None) -> None:
        if port_provider is None:
            if chrome_session is None:
                raise ValueError("chrome_session or port_provider is required")
            port_provider = lambda: chrome_session.active_cdp_port(attach=True)
        self._port_provider = port_provider
        self.timeout_seconds = float(timeout_seconds)
        self._http_client_factory = http_client_factory or (
            lambda host, port, timeout: http.client.HTTPConnection(host, port, timeout=timeout)
        )
        self._ws_connector = ws_connector or connect
        self._lock = threading.RLock()
        self._port: int | None = None
        self._browser: _RemoteChannel | None = None
        self._page: _RemoteChannel | None = None
        self._selected_target_id: str | None = None
        self._target_ws: dict[str, str] = {}

    def _active_port(self) -> int:
        try:
            port = self._port_provider()
        except ChromeSessionError as exc:
            self._reset_connections()
            raise RemoteBrowserError(str(exc)) from exc
        if type(port) is not int or not 1 <= port <= 65535:
            raise RemoteBrowserError("CDP loopback port is invalid")
        if self._port is not None and self._port != port:
            self._reset_connections()
        self._port = port
        return port

    def _http_json(self, port: int, path: str) -> Any:
        conn = self._http_client_factory("127.0.0.1", port, self.timeout_seconds)
        try:
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}", "Accept": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise RemoteBrowserError(f"Chrome DevTools HTTP {resp.status}")
            body = resp.read(_MAX_HTTP_BODY + 1)
            if len(body) > _MAX_HTTP_BODY:
                raise RemoteBrowserError("Chrome DevTools response exceeds size limit")
            return json.loads(body)
        except RemoteBrowserError:
            raise
        except Exception as exc:
            self._reset_connections()
            raise RemoteBrowserError("Chrome DevTools loopback endpoint unavailable") from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _validate_ws_url(self, port: int, value: Any, *, kind: str) -> str:
        if not isinstance(value, str) or len(value) > 512:
            raise RemoteBrowserError("Chrome WebSocket URL is missing or invalid")
        parsed = urlsplit(value)
        expected_prefix = f"/devtools/{kind}/"
        if (parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or parsed.port != port
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment
                or not _WS_PATH_RE.fullmatch(parsed.path)
                or not parsed.path.startswith(expected_prefix)):
            raise RemoteBrowserError("Chrome WebSocket URL violates loopback policy")
        return value

    def _connect_ws(self, port: int, ws_url: str, *, kind: str) -> _RemoteChannel:
        validated = self._validate_ws_url(port, ws_url, kind=kind)
        try:
            ws = self._ws_connector(
                validated,
                open_timeout=self.timeout_seconds,
                close_timeout=1,
                max_size=_MAX_WS_MESSAGE,
                compression=None,
                proxy=None,
            )
        except Exception as exc:
            raise RemoteBrowserError("Unable to connect to local Chrome WebSocket") from exc
        return _RemoteChannel(ws)

    def _ensure_browser(self, port: int) -> _RemoteChannel:
        if self._browser is not None:
            return self._browser
        meta = self._http_json(port, "/json/version")
        ws_url = meta.get("webSocketDebuggerUrl") if isinstance(meta, dict) else None
        self._browser = self._connect_ws(port, ws_url, kind="browser")
        return self._browser

    def _fetch_tabs(self, port: int) -> list[RemoteTab]:
        data = self._http_json(port, "/json/list")
        if not isinstance(data, list):
            raise RemoteBrowserError("Chrome target list must be an array")
        tabs: list[RemoteTab] = []
        ws_map: dict[str, str] = {}
        for item in data:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            target_id = item.get("id")
            if not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id):
                continue
            raw_url = item.get("url", "")
            raw_title = item.get("title", "")
            if not isinstance(raw_url, str) or not isinstance(raw_title, str):
                continue
            if raw_url.startswith("devtools://"):
                continue
            ws_url = item.get("webSocketDebuggerUrl")
            if not isinstance(ws_url, str):
                continue
            self._validate_ws_url(port, ws_url, kind="page")
            ws_map[target_id] = ws_url
            tabs.append(RemoteTab(target_id, _redact_title(raw_title), _safe_display_url(raw_url)))
        self._target_ws = ws_map
        return tabs

    def _close_page(self) -> None:
        if self._page is not None:
            self._page.close()
            self._page = None

    def _reset_connections(self) -> None:
        self._close_page()
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        self._selected_target_id = None
        self._target_ws = {}

    def _tabs_payload(self, tabs: list[RemoteTab]) -> dict[str, Any]:
        return {
            "tabs": [
                {
                    "target_id": t.target_id,
                    "title": t.title,
                    "url": t.url,
                    "selected": t.target_id == self._selected_target_id,
                }
                for t in tabs
            ],
            "selected_target_id": self._selected_target_id,
        }

    def list_tabs(self, *, auto_select: bool = True) -> dict[str, Any]:
        with self._lock:
            port = self._active_port()
            tabs = self._fetch_tabs(port)
            live_ids = {t.target_id for t in tabs}
            if self._selected_target_id not in live_ids:
                self._close_page()
                self._selected_target_id = None
                if auto_select and tabs:
                    self._attach_tab(port, tabs[0].target_id, bring_to_front=False)
            return self._tabs_payload(tabs)

    def _attach_tab(self, port: int, target_id: str, *, bring_to_front: bool = True) -> None:
        if not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id):
            raise ValueError("target_id inválido.")
        ws_url = self._target_ws.get(target_id)
        if not ws_url:
            self._fetch_tabs(port)
            ws_url = self._target_ws.get(target_id)
        if not ws_url:
            raise RemoteBrowserError("Aba selecionada não está mais disponível.")
        self._close_page()
        page = self._connect_ws(port, ws_url, kind="page")
        try:
            page.command("Page.enable", {}, self.timeout_seconds)
            if bring_to_front:
                page.command("Page.bringToFront", {}, self.timeout_seconds)
        except Exception:
            page.close()
            raise
        self._page = page
        self._selected_target_id = target_id

    def _ensure_page(self) -> _RemoteChannel:
        port = self._active_port()
        if self._page is not None and self._selected_target_id:
            return self._page
        tabs = self._fetch_tabs(port)
        if not tabs:
            created = self.open_tab("about:blank")
            if not created["selected_target_id"]:
                raise RemoteBrowserError("Nenhuma aba disponível no Chrome.")
            assert self._page is not None
            return self._page
        target_id = self._selected_target_id if self._selected_target_id in self._target_ws else tabs[0].target_id
        self._attach_tab(port, target_id, bring_to_front=True)
        assert self._page is not None
        return self._page

    def _with_page(self, fn: Callable[[_RemoteChannel], Any]) -> Any:
        with self._lock:
            page = self._ensure_page()
            try:
                return fn(page)
            except RemoteBrowserError:
                # Tab may have closed (e.g. OAuth popup finished) or Chrome restarted.
                self._close_page()
                self._selected_target_id = None
                page = self._ensure_page()
                return fn(page)

    def select_tab(self, target_id: str) -> dict[str, Any]:
        with self._lock:
            port = self._active_port()
            tabs = self._fetch_tabs(port)
            self._attach_tab(port, target_id, bring_to_front=True)
            return self._tabs_payload(tabs)

    def open_tab(self, url: str = "about:blank") -> dict[str, Any]:
        target_url = "about:blank" if url == "about:blank" else _validate_remote_url(url)
        with self._lock:
            port = self._active_port()
            browser = self._ensure_browser(port)
            try:
                res = browser.command("Target.createTarget", {"url": target_url}, self.timeout_seconds)
            except RemoteBrowserError:
                self._reset_connections()
                port = self._active_port()
                browser = self._ensure_browser(port)
                res = browser.command("Target.createTarget", {"url": target_url}, self.timeout_seconds)
            target_id = res.get("targetId")
            if not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id):
                raise RemoteBrowserError("Chrome não retornou um targetId válido.")
            deadline = time.monotonic() + min(3.0, self.timeout_seconds)
            tabs: list[RemoteTab] = []
            while time.monotonic() < deadline:
                tabs = self._fetch_tabs(port)
                if any(t.target_id == target_id for t in tabs):
                    break
                time.sleep(0.05)
            self._attach_tab(port, target_id, bring_to_front=True)
            return self._tabs_payload(tabs)

    def open_or_focus_url(self, url: str) -> dict[str, Any]:
        validated = _validate_remote_url(url)
        parsed = urlsplit(validated)
        target_origin = f"{parsed.scheme.casefold()}://{parsed.netloc.casefold()}"
        with self._lock:
            port = self._active_port()
            tabs = self._fetch_tabs(port)
            exact = next((t for t in tabs if t.url == _safe_display_url(validated)), None)
            if exact is not None:
                self._attach_tab(port, exact.target_id, bring_to_front=True)
                return self._tabs_payload(tabs)
            same_origin = next((t for t in tabs if t.url.casefold().startswith(target_origin + "/")
                                or t.url.casefold() == target_origin), None)
            if same_origin is not None:
                self._attach_tab(port, same_origin.target_id, bring_to_front=True)
                return self._tabs_payload(tabs)
            return self.open_tab(validated)

    def close_tab(self, target_id: str) -> dict[str, Any]:
        if not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id):
            raise ValueError("target_id inválido.")
        with self._lock:
            port = self._active_port()
            browser = self._ensure_browser(port)
            browser.command("Target.closeTarget", {"targetId": target_id}, self.timeout_seconds)
            if self._selected_target_id == target_id:
                self._close_page()
                self._selected_target_id = None
            return self.list_tabs(auto_select=True)

    def navigate(self, url: str) -> dict[str, Any]:
        validated = _validate_remote_url(url)
        with self._lock:
            self._with_page(lambda page: page.command("Page.navigate", {"url": validated}, self.timeout_seconds))
            return self.list_tabs(auto_select=True)

    def go_back(self) -> dict[str, Any]:
        with self._lock:
            def _back(page: _RemoteChannel) -> None:
                history = page.command("Page.getNavigationHistory", {}, self.timeout_seconds)
                index = history.get("currentIndex")
                entries = history.get("entries")
                if type(index) is int and isinstance(entries, list) and index > 0:
                    entry_id = entries[index - 1].get("id")
                    if type(entry_id) is int:
                        page.command("Page.navigateToHistoryEntry", {"entryId": entry_id}, self.timeout_seconds)
            self._with_page(_back)
            return self.list_tabs(auto_select=True)

    def go_forward(self) -> dict[str, Any]:
        with self._lock:
            def _forward(page: _RemoteChannel) -> None:
                history = page.command("Page.getNavigationHistory", {}, self.timeout_seconds)
                index = history.get("currentIndex")
                entries = history.get("entries")
                if type(index) is int and isinstance(entries, list) and index + 1 < len(entries):
                    entry_id = entries[index + 1].get("id")
                    if type(entry_id) is int:
                        page.command("Page.navigateToHistoryEntry", {"entryId": entry_id}, self.timeout_seconds)
            self._with_page(_forward)
            return self.list_tabs(auto_select=True)

    def reload(self) -> dict[str, Any]:
        with self._lock:
            self._with_page(lambda page: page.command("Page.reload", {}, self.timeout_seconds))
            return self.list_tabs(auto_select=True)

    def screenshot(self, fmt: str = "jpeg", quality: int = 75) -> tuple[bytes, str]:
        chosen_fmt = "png" if fmt == "png" else "jpeg"
        params: dict[str, Any] = {
            "format": chosen_fmt,
            "captureBeyondViewport": False,
            "fromSurface": True,
        }
        if chosen_fmt == "jpeg":
            params["quality"] = max(25, min(95, int(quality)))
        result = self._with_page(lambda page: page.command("Page.captureScreenshot", params, self.timeout_seconds))
        encoded = result.get("data")
        if type(encoded) is not str or len(encoded) > 12_000_000:
            raise RemoteBrowserError("Screenshot inválida ou grande demais.")
        try:
            image = base64.b64decode(encoded, validate=True)
        except Exception as exc:
            raise RemoteBrowserError("Screenshot corrompida.") from exc
        if chosen_fmt == "png":
            if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 8_000_000:
                raise RemoteBrowserError("PNG inválido ou grande demais.")
            return image, "image/png"
        if not image.startswith(b"\xff\xd8\xff") or len(image) > 8_000_000:
            raise RemoteBrowserError("JPEG inválido ou grande demais.")
        return image, "image/jpeg"

    def _viewport(self, page: _RemoteChannel) -> tuple[int, int]:
        metrics = page.command("Page.getLayoutMetrics", {}, self.timeout_seconds)
        viewport = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport")
        if not isinstance(viewport, dict):
            raise RemoteBrowserError("Chrome não retornou dimensões da viewport.")
        width = viewport.get("clientWidth")
        height = viewport.get("clientHeight")
        if (type(width) not in (int, float) or type(height) not in (int, float)
                or not 1 <= width <= 20_000 or not 1 <= height <= 20_000):
            raise RemoteBrowserError("Dimensões de viewport inválidas.")
        return int(width), int(height)

    def _press_keys(self, page: _RemoteChannel, keys: list[str]) -> None:
        if type(keys) is not list or not 1 <= len(keys) <= 3 or any(type(k) is not str for k in keys):
            raise ValueError("Sequência de teclas inválida.")
        modifier_keys = [k.upper() for k in keys[:-1]]
        key_name = keys[-1].upper()
        if any(k not in _MODIFIERS for k in modifier_keys):
            raise ValueError("Modificador de tecla não suportado.")
        if len(modifier_keys) != len(set(modifier_keys)):
            raise ValueError("Modificador duplicado.")
        descriptor = _NAMED_KEYS.get(key_name)
        if descriptor is None and re.fullmatch(r"[A-Z0-9]", key_name):
            code = f"Key{key_name}" if key_name.isalpha() else f"Digit{key_name}"
            descriptor = (key_name.lower() if key_name.isalpha() else key_name, code, ord(key_name))
        if descriptor is None:
            raise ValueError("Tecla não suportada.")
        flags = sum(_MODIFIERS[k][3] for k in modifier_keys)
        held: list[tuple[str, str, int]] = []
        try:
            for mod in modifier_keys:
                name, code, vk, _ = _MODIFIERS[mod]
                page.command("Input.dispatchKeyEvent", {
                    "type": "keyDown", "key": name, "code": code,
                    "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": flags,
                }, self.timeout_seconds)
                held.append((name, code, vk))
            name, code, vk = descriptor
            for event_type in ("keyDown", "keyUp"):
                page.command("Input.dispatchKeyEvent", {
                    "type": event_type, "key": name, "code": code,
                    "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": flags,
                }, self.timeout_seconds)
        finally:
            for name, code, vk in reversed(held):
                try:
                    page.command("Input.dispatchKeyEvent", {
                        "type": "keyUp", "key": name, "code": code,
                        "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": 0,
                    }, self.timeout_seconds)
                except Exception:
                    pass

    def perform_action(self, data: dict[str, Any]) -> dict[str, Any]:
        if type(data) is not dict:
            raise ValueError("Payload inválido.")
        kind = data.get("kind")
        if kind in {"tap", "click"}:
            x, y = data.get("x"), data.get("y")
            if type(x) not in (int, float) or type(y) not in (int, float) or not 0 <= x <= 1 or not 0 <= y <= 1:
                raise ValueError("Coordenadas normalizadas inválidas.")
            button = data.get("button", "left")
            click_count = data.get("click_count", 1)
            if button not in {"left", "middle", "right"} or type(click_count) is not int or not 1 <= click_count <= 2:
                raise ValueError("Botão ou contagem de clique inválido.")

            def _click(page: _RemoteChannel) -> None:
                width, height = self._viewport(page)
                px, py = float(x) * width, float(y) * height
                page.command("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": px, "y": py, "button": "none",
                }, self.timeout_seconds)
                for idx in range(click_count):
                    params = {"x": px, "y": py, "button": button, "clickCount": idx + 1}
                    try:
                        page.command("Input.dispatchMouseEvent", {"type": "mousePressed", **params},
                                     self.timeout_seconds)
                    finally:
                        page.command("Input.dispatchMouseEvent", {"type": "mouseReleased", **params},
                                     self.timeout_seconds)

            self._with_page(_click)
            return {"ok": True}

        if kind == "type":
            text = data.get("text")
            if type(text) is not str or not 1 <= len(text) <= 8000 or "\x00" in text:
                raise ValueError("Texto inválido.")
            press_enter = bool(data.get("press_enter", False))

            def _type(page: _RemoteChannel) -> None:
                # Never copy text into logs, audit, or responses.
                page.command("Input.insertText", {"text": text}, self.timeout_seconds)
                if press_enter:
                    self._press_keys(page, ["ENTER"])

            self._with_page(_type)
            return {"ok": True}

        if kind == "key":
            keys = data.get("keys")

            def _key(page: _RemoteChannel) -> None:
                self._press_keys(page, keys)

            self._with_page(_key)
            return {"ok": True}

        if kind == "scroll":
            delta_y = data.get("delta_y", data.get("delta", 0))
            delta_x = data.get("delta_x", 0)
            if (type(delta_x) not in (int, float) or type(delta_y) not in (int, float)
                    or not -2000 <= delta_x <= 2000 or not -2000 <= delta_y <= 2000):
                raise ValueError("Deslocamento de rolagem inválido.")
            rx = data.get("x", 0.5)
            ry = data.get("y", 0.5)
            if type(rx) not in (int, float) or type(ry) not in (int, float) or not 0 <= rx <= 1 or not 0 <= ry <= 1:
                raise ValueError("Coordenadas de rolagem inválidas.")

            def _scroll(page: _RemoteChannel) -> None:
                width, height = self._viewport(page)
                page.command("Input.dispatchMouseEvent", {
                    "type": "mouseWheel",
                    "x": float(rx) * width,
                    "y": float(ry) * height,
                    "deltaX": float(delta_x),
                    "deltaY": float(delta_y),
                }, self.timeout_seconds)

            self._with_page(_scroll)
            return {"ok": True}

        if kind == "back":
            return {"ok": True, **self.go_back()}
        if kind == "forward":
            return {"ok": True, **self.go_forward()}
        if kind == "reload":
            return {"ok": True, **self.reload()}

        raise ValueError("Ação remota não suportada.")

    def close(self) -> None:
        with self._lock:
            self._reset_connections()
            self._port = None
