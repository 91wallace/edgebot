"""Conservative Chrome DevTools Protocol client.

This adapter attaches only to a user-configured Chrome debugging port on
127.0.0.1. It never launches Chrome, scans ports, reads browser profiles, or
persists page data. Navigation defaults to loopback HTTP. Public HTTPS origins
are available only through an explicit exact-origin configuration and every
request is intercepted to block off-origin redirects/subresources.
The class is intentionally separate from the fixed synthetic F3 provider.
"""

from __future__ import annotations

from collections import deque
import base64
from dataclasses import dataclass
from enum import Enum
import http.client
import json
import os
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from websockets.sync.client import ClientConnection, connect


class ChromeCdpError(RuntimeError):
    """Base class for safe, non-sensitive CDP errors."""


class CdpConfigurationError(ChromeCdpError):
    pass


class CdpProtocolError(ChromeCdpError):
    pass


class CdpTimeoutError(ChromeCdpError, TimeoutError):
    pass


class CdpCancelledError(ChromeCdpError):
    pass


class CdpDisconnectedError(ChromeCdpError):
    pass


class CdpElementError(ChromeCdpError):
    pass


class CdpState(str, Enum):
    NEW = "new"
    CONNECTED = "connected"
    TAB_SELECTED = "tab_selected"
    CANCELLED = "cancelled"
    CLOSED = "closed"


_WS_PATH = re.compile(r"^/devtools/(?:browser|page)/[A-Za-z0-9._-]{1,160}$")
_SAFE_SELECTOR_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,512}$")
_SECRET_NAME = re.compile(r"password|passwd|credential|cookie|session|token|secret|otp|mfa", re.I)
_MAX_HTTP_BODY = 1_048_576
_MAX_WS_MESSAGE = 2_097_152
_MAX_EVENTS = 256
_INSPECT_SCRIPT = """(() => ({
  title: document.title || '',
  href: location.href,
  elements: Array.from(document.querySelectorAll('input,textarea,select,button,a,[role="button"]')).slice(0, 250).map((e, i) => ({
    index: i,
    tag: (e.tagName || '').toLowerCase(),
    id: e.id || '',
    name: e.getAttribute('name') || '',
    type: (e.getAttribute('type') || '').toLowerCase(),
    role: e.getAttribute('role') || '',
    label: (e.getAttribute('aria-label') || e.innerText || e.textContent || '').trim().slice(0, 240),
    disabled: Boolean(e.disabled)
  }))
}))()"""


@dataclass(frozen=True, slots=True)
class ChromeCdpConfig:
    """Explicit endpoint configuration; no port discovery or process launch."""

    port: int
    timeout_seconds: float = 5.0
    max_page_elements: int = 250
    allowed_origins: tuple[str, ...] = ()
    allow_auth_routes: bool = False
    allow_existing_origin_tabs: bool = False
    allow_session_headers: bool = False

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise CdpConfigurationError("CDP port must be an explicit TCP port")
        if type(self.timeout_seconds) not in (float, int) or not 0.05 <= self.timeout_seconds <= 60:
            raise CdpConfigurationError("timeout_seconds must be between 0.05 and 60")
        if type(self.max_page_elements) is not int or not 1 <= self.max_page_elements <= 250:
            raise CdpConfigurationError("max_page_elements must be between 1 and 250")
        if type(self.allowed_origins) is not tuple or len(self.allowed_origins) > 16:
            raise CdpConfigurationError("allowed_origins must be a tuple of at most 16 exact HTTPS origins")
        if len(set(self.allowed_origins)) != len(self.allowed_origins):
            raise CdpConfigurationError("allowed_origins must be unique")
        for origin in self.allowed_origins:
            _validate_exact_https_origin(origin)
        if any(type(value) is not bool for value in
               (self.allow_auth_routes, self.allow_existing_origin_tabs, self.allow_session_headers)):
            raise CdpConfigurationError("CDP opt-in policy flags must be boolean")
        if (self.allow_existing_origin_tabs or self.allow_session_headers) and not self.allow_auth_routes:
            raise CdpConfigurationError("existing tabs and session headers require explicit auth-remote opt-in")


@dataclass(frozen=True, slots=True)
class ChromeTab:
    target_id: str
    title: str
    url: str


@dataclass(frozen=True, slots=True)
class PageElement:
    index: int
    tag: str
    element_id: str
    name: str
    input_type: str
    role: str
    label: str
    disabled: bool


@dataclass(frozen=True, slots=True)
class PageState:
    title: str
    url: str
    elements: tuple[PageElement, ...]


@dataclass(frozen=True, slots=True)
class DomCardSnapshot:
    stable_id: str | None
    href: str | None
    fields: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True, slots=True)
class CdpEvidence:
    """Metadata-only evidence. No pixels, page text, field values, or secrets."""

    origin: str
    element_count: int
    captured_at_monotonic: float


class _CommandChannel:
    def __init__(self, websocket: ClientConnection) -> None:
        self._ws = websocket
        self._lock = threading.RLock()
        self._next_id = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._closed = False
        self._ignored_ids: set[int] = set()
        self._event_handler = None

    def set_event_handler(self, handler) -> None:
        with self._lock:
            self._event_handler = handler

    def send_oneway(self, method: str, params: dict[str, Any]) -> None:
        """Send a protocol acknowledgement without waiting on its response."""
        with self._lock:
            if self._closed:
                raise CdpDisconnectedError("CDP channel is closed")
            self._next_id += 1
            command_id = self._next_id
            self._ignored_ids.add(command_id)
            try:
                self._ws.send(json.dumps({"id": command_id, "method": method, "params": params},
                                         separators=(",", ":")))
            except Exception as exc:
                self._ignored_ids.discard(command_id)
                raise CdpDisconnectedError("CDP event acknowledgement failed") from exc

    def _dispatch_event(self, message: dict[str, Any]) -> None:
        handler = self._event_handler
        if handler is not None:
            try:
                if handler(message) is True:
                    return
            except Exception as exc:
                raise CdpProtocolError("CDP event guard failed closed") from exc
        if len(self._events) == self._events.maxlen:
            self._events.popleft()
        self._events.append(message)

    def command(self, method: str, params: dict[str, Any] | None, timeout: float,
                cancelled: threading.Event) -> dict[str, Any]:
        if not isinstance(method, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,127}", method):
            raise CdpProtocolError("invalid CDP method")
        with self._lock:
            if self._closed:
                raise CdpDisconnectedError("CDP channel is closed")
            if cancelled.is_set():
                raise CdpCancelledError("CDP operation cancelled")
            self._next_id += 1
            command_id = self._next_id
            try:
                self._ws.send(json.dumps({"id": command_id, "method": method, "params": params or {}},
                                         separators=(",", ":")))
            except Exception as exc:
                raise CdpDisconnectedError("CDP send failed") from exc
            deadline = time.monotonic() + timeout
            while True:
                if cancelled.is_set():
                    raise CdpCancelledError("CDP operation cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CdpTimeoutError(f"CDP command timed out: {method}")
                try:
                    raw = self._ws.recv(timeout=min(remaining, 0.1 if cancelled else remaining))
                except TimeoutError:
                    continue
                except Exception as exc:
                    raise CdpDisconnectedError("CDP connection closed while awaiting a response") from exc
                message = self._decode(raw)
                if message.get("id") == command_id:
                    if "error" in message:
                        error = message["error"]
                        code = error.get("code") if isinstance(error, dict) else None
                        raise CdpProtocolError(f"CDP command failed: {method} (code={code})")
                    result = message.get("result", {})
                    if not isinstance(result, dict):
                        raise CdpProtocolError("CDP result must be an object")
                    return result
                if "method" in message:
                    self._dispatch_event(message)
                elif message.get("id") in self._ignored_ids:
                    self._ignored_ids.discard(message["id"])

    def wait_for_event(self, event_name: str, timeout: float, cancelled: threading.Event) -> dict[str, Any]:
        if not isinstance(event_name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,127}", event_name):
            raise CdpProtocolError("invalid CDP event name")
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                for event in tuple(self._events):
                    if event.get("method") == event_name:
                        self._events.remove(event)
                        params = event.get("params", {})
                        return params if isinstance(params, dict) else {}
                if cancelled.is_set():
                    raise CdpCancelledError("CDP operation cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CdpTimeoutError(f"CDP event timed out: {event_name}")
                try:
                    raw = self._ws.recv(timeout=min(remaining, 0.1))
                except TimeoutError:
                    continue
                except Exception as exc:
                    raise CdpDisconnectedError("CDP connection closed while awaiting an event") from exc
                message = self._decode(raw)
                if message.get("method") == event_name:
                    params = message.get("params", {})
                    return params if isinstance(params, dict) else {}
                if "method" in message:
                    self._dispatch_event(message)
                elif message.get("id") in self._ignored_ids:
                    self._ignored_ids.discard(message["id"])

    @staticmethod
    def _decode(raw: str | bytes) -> dict[str, Any]:
        if not isinstance(raw, str) or len(raw.encode("utf-8", "replace")) > _MAX_WS_MESSAGE:
            raise CdpProtocolError("invalid or oversized CDP message")
        try:
            message = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CdpProtocolError("malformed CDP message") from exc
        if not isinstance(message, dict):
            raise CdpProtocolError("CDP message must be an object")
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


class ChromeCdpAdapter:
    """Attach to a configured local Chrome endpoint and control one page tab."""

    def __init__(self, config: ChromeCdpConfig) -> None:
        if type(config) is not ChromeCdpConfig:
            raise CdpConfigurationError("config must be ChromeCdpConfig")
        self.config = config
        self._cancelled = threading.Event()
        self._visual_cancelled: threading.Event | None = None
        self._browser: _CommandChannel | None = None
        self._page: _CommandChannel | None = None
        self._selected: ChromeTab | None = None
        self._target_websockets: dict[str, str] = {}
        self._managed_targets: set[str] = set()
        self._blocked_external_requests = 0
        self._closed = False
        self._state = CdpState.NEW
        self._lock = threading.RLock()

    @property
    def state(self) -> CdpState:
        return self._state

    @property
    def blocked_external_request_count(self) -> int:
        """Count only; blocked URLs and query data are never retained."""
        return self._blocked_external_requests

    def initialize(self) -> tuple[ChromeTab, ...]:
        with self._lock:
            self._ensure_open()
            if self._browser is None:
                metadata = self._http_json("/json/version")
                product = metadata.get("Browser") if isinstance(metadata, dict) else None
                if not isinstance(product, str) or not product.startswith(("Chrome/", "HeadlessChrome/")):
                    raise CdpConfigurationError("configured endpoint did not identify itself as Google Chrome")
                ws_url = metadata.get("webSocketDebuggerUrl")
                self._browser = self._connect_channel(ws_url, kind="browser")
                self._state = CdpState.CONNECTED
            return self.list_tabs()

    def list_tabs(self) -> tuple[ChromeTab, ...]:
        self._ensure_open()
        data = self._http_json("/json/list")
        if not isinstance(data, list):
            raise CdpProtocolError("Chrome target list must be an array")
        tabs: list[ChromeTab] = []
        websocket_map: dict[str, str] = {}
        for item in data:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            target_id = item.get("id")
            if not isinstance(target_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", target_id):
                continue
            title = item.get("title", "")
            url = item.get("url", "")
            if not isinstance(title, str) or not isinstance(url, str):
                raise CdpProtocolError("Chrome target metadata has invalid types")
            if url == "about:blank" and target_id in self._managed_targets:
                pass
            elif not self._url_allowed_for_target(url, target_id):
                # Do not expose ids, titles, URLs, or WebSocket handles for
                # tabs outside this phase's local-page boundary.
                continue
            ws_url = item.get("webSocketDebuggerUrl")
            self._validate_websocket_url(ws_url, kind="page")
            websocket_map[target_id] = ws_url
            tabs.append(ChromeTab(target_id, _redact_text(title, 200), _safe_url(url)))
        self._target_websockets = websocket_map
        return tuple(tabs)

    def select_tab(self, target_id: str) -> ChromeTab:
        self._ensure_open()
        if not isinstance(target_id, str):
            raise CdpConfigurationError("target id must be text")
        tab = next((item for item in self.list_tabs() if item.target_id == target_id), None)
        if tab is None:
            raise CdpProtocolError("configured Chrome tab is unavailable")
        self._close_page_channel()
        ws_url = self._target_websockets.get(tab.target_id)
        if ws_url is None:
            raise CdpProtocolError("validated target connection metadata is unavailable")
        self._page = self._connect_channel(ws_url, kind="page")
        self._selected = tab
        self._page.set_event_handler(lambda event, channel=self._page: self._guard_fetch_event(channel, event))
        self._page.command("Page.enable", {}, self.config.timeout_seconds, self._cancelled)
        self._page.command("Runtime.enable", {}, self.config.timeout_seconds, self._cancelled)
        self._page.command("Fetch.enable", {"patterns": [{"urlPattern": "*"}]},
                           self.config.timeout_seconds, self._cancelled)
        self._state = CdpState.TAB_SELECTED
        return tab

    def open_tab(self, url: str) -> ChromeTab:
        self._require_browser()
        self._validate_navigation_url(url)
        result = self._browser.command("Target.createTarget", {"url": "about:blank"}, self.config.timeout_seconds, self._cancelled)
        target_id = result.get("targetId")
        if not isinstance(target_id, str):
            raise CdpProtocolError("Chrome did not return a target id")
        self._managed_targets.add(target_id)
        deadline = time.monotonic() + self.config.timeout_seconds
        while time.monotonic() < deadline:
            tab = next((item for item in self.list_tabs() if item.target_id == target_id), None)
            if tab:
                self.select_tab(tab.target_id)
                self.navigate(url)
                return next((item for item in self.list_tabs() if item.target_id == target_id), tab)
            time.sleep(0.025)
        raise CdpTimeoutError("new Chrome tab did not appear before timeout")

    def close_tab(self, target_id: str) -> bool:
        self._require_browser()
        if not isinstance(target_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", target_id):
            raise CdpConfigurationError("invalid Chrome target id")
        if not any(tab.target_id == target_id for tab in self.list_tabs()):
            raise CdpConfigurationError("only a currently visible local or explicitly managed tab may be closed")
        result = self._browser.command("Target.closeTarget", {"targetId": target_id}, self.config.timeout_seconds, self._cancelled)
        closed = result.get("success") is True
        if closed and self._selected and self._selected.target_id == target_id:
            self._close_page_channel()
            self._selected = None
            self._state = CdpState.CONNECTED
        if closed:
            self._managed_targets.discard(target_id)
        return closed

    def navigate(self, url: str) -> None:
        self._validate_navigation_url(url)
        self._require_page()
        result = self._page.command("Page.navigate", {"url": url}, self.config.timeout_seconds, self._cancelled)
        if result.get("errorText"):
            raise CdpProtocolError("Chrome rejected the requested navigation")
        self._page.wait_for_event("Page.loadEventFired", self.config.timeout_seconds, self._cancelled)
        self._selected = next((tab for tab in self.list_tabs() if tab.target_id == self._selected.target_id), self._selected)

    def inspect_page(self) -> PageState:
        self._require_page()
        expression = _INSPECT_SCRIPT.replace(
            "slice(0, 250)", f"slice(0, {self.config.max_page_elements})"
        )
        result = self._page.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        }, self.config.timeout_seconds, self._cancelled)
        value = _remote_value(result)
        if not isinstance(value, dict):
            raise CdpProtocolError("page inspection did not return an object")
        title = value.get("title", "")
        href = value.get("href", "")
        raw_elements = value.get("elements", [])
        if not isinstance(title, str) or not isinstance(href, str) or not isinstance(raw_elements, list):
            raise CdpProtocolError("page inspection returned invalid data")
        self._validate_navigation_url(href)
        elements: list[PageElement] = []
        for index, item in enumerate(raw_elements[:self.config.max_page_elements]):
            if not isinstance(item, dict):
                continue
            fields = (item.get("tag", ""), item.get("id", ""), item.get("name", ""),
                      item.get("type", ""), item.get("role", ""), item.get("label", ""))
            if any(not isinstance(field, str) for field in fields):
                continue
            elements.append(PageElement(
                index=index, tag=fields[0][:24], element_id=fields[1][:128],
                name=fields[2][:128], input_type=fields[3][:32], role=fields[4][:64],
                label=_redact_text(fields[5], 240), disabled=item.get("disabled") is True,
            ))
        return PageState(_redact_text(title, 200), _safe_url(href), tuple(elements))

    def inspect_form(self) -> dict[str, Any]:
        """Describe visible form controls and choices without returning their values."""
        self._require_page()
        expression = """(() => ({url:location.href, forms:Array.from(document.forms).slice(0,20).map((f,fi)=>({index:fi, visible:Boolean(f.getClientRects().length&&getComputedStyle(f).visibility!=='hidden'), fields:Array.from(f.querySelectorAll('input,textarea,select,button,[role=combobox],[role=checkbox]')).slice(0,100).map((e,i)=>{const id=e.id||'',name=e.getAttribute('name')||'',tag=e.tagName.toLowerCase(),type=(e.getAttribute('type')||'').toLowerCase(),label=(e.labels&&e.labels.length?Array.from(e.labels).map(x=>x.innerText).join(' '):'')||e.getAttribute('aria-label')||e.getAttribute('placeholder')||e.innerText||''; const selector=id?'#'+CSS.escape(id):name?tag+'[name="'+CSS.escape(name)+'"]':tag+':nth-of-type('+(i+1)+')'; return {selector,tag,type,label:label.trim().slice(0,200),required:Boolean(e.required||e.getAttribute('aria-required')==='true'),disabled:Boolean(e.disabled),checked:Boolean(e.checked),visible:Boolean(e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden'),options:tag==='select'?Array.from(e.options).slice(0,60).map(o=>({label:(o.label||o.textContent||'').trim().slice(0,120),value:o.value})):[]}})}))}))()"""
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        value = _remote_value(result)
        if not isinstance(value, dict) or not isinstance(value.get("forms"), list):
            raise CdpProtocolError("form inspection returned invalid data")
        href = value.get("url")
        if not isinstance(href, str):
            raise CdpProtocolError("form URL is invalid")
        self._validate_navigation_url(href)
        forms = []
        for form in value["forms"][:20]:
            if not isinstance(form, dict) or not isinstance(form.get("fields"), list):
                continue
            fields = []
            for field in form["fields"][:100]:
                if not isinstance(field, dict):
                    continue
                name = str(field.get("selector", ""))
                label = _redact_text(str(field.get("label", "")), 200)
                sensitive = bool(_SECRET_NAME.search(name + " " + label)) or field.get("type") in {"password", "hidden"}
                fields.append({**field, "label": label, "sensitive": sensitive,
                               "options": field.get("options", []) if isinstance(field.get("options"), list) else []})
            forms.append({"index": form.get("index"), "visible": form.get("visible") is True, "fields": fields})
        return {"url": _safe_url(href), "forms": forms}

    def read_dom_cards(
        self,
        card_selector: str,
        *,
        field_selectors: tuple[tuple[str, str], ...],
        link_selector: str = "a[href]",
        max_cards: int = 100,
        max_text_chars: int = 8_000,
    ) -> tuple[DomCardSnapshot, ...]:
        """Read bounded visible card text and links; never reads form values."""
        self._require_page()
        card_selector = _validate_selector(card_selector)
        link_selector = _validate_selector(link_selector)
        if type(field_selectors) is not tuple or len(field_selectors) > 24:
            raise CdpConfigurationError("field_selectors must be a small immutable tuple")
        fields: list[tuple[str, str]] = []
        for name, selector in field_selectors:
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
                raise CdpConfigurationError("invalid DOM field name")
            fields.append((name, _validate_selector(selector)))
        if len({name for name, _ in fields}) != len(fields):
            raise CdpConfigurationError("DOM field names must be unique")
        if type(max_cards) is not int or not 1 <= max_cards <= 100:
            raise CdpConfigurationError("max_cards must be between 1 and 100")
        if type(max_text_chars) is not int or not 1 <= max_text_chars <= 8_000:
            raise CdpConfigurationError("max_text_chars must be between 1 and 8000")
        expression = (
            "(() => { const cards = Array.from(document.querySelectorAll(" + json.dumps(card_selector) +
            ")).slice(0," + str(max_cards) + "); const specs = " + json.dumps(fields) + "; return cards.map(card => { "
            "const a = card.querySelector(" + json.dumps(link_selector) + "); const values = specs.map(([name, selector]) => { "
            "const node = card.querySelector(selector); const text = name === 'published_at' && node ? (node.getAttribute('datetime') || node.innerText || node.textContent || '') : (node ? (node.innerText || node.textContent || '') : ''); return [name, node ? text.trim().slice(0," +
            str(max_text_chars) + ") : null]; }); return {stable_id: card.getAttribute('data-job-id') || "
            "card.getAttribute('data-occludable-job-id') || null, href: a ? (a.href || null) : null, fields: values}; }); })()"
        )
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        value = _remote_value(result)
        if not isinstance(value, list) or len(value) > max_cards:
            raise CdpProtocolError("DOM card extraction returned invalid data")
        output: list[DomCardSnapshot] = []
        for raw in value:
            if not isinstance(raw, dict):
                continue
            stable_id, href, raw_fields = raw.get("stable_id"), raw.get("href"), raw.get("fields")
            if stable_id is not None and (not isinstance(stable_id, str) or len(stable_id) > 160):
                stable_id = None
            if href is not None and not isinstance(href, str):
                href = None
            if not isinstance(raw_fields, list):
                continue
            fields_out: list[tuple[str, str | None]] = []
            for pair in raw_fields:
                if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
                    continue
                text = pair[1]
                fields_out.append((pair[0], _redact_text(text, max_text_chars) if isinstance(text, str) else None))
            output.append(DomCardSnapshot(stable_id, _safe_url(href) if href else None, tuple(fields_out)))
        return tuple(output)

    def fill_text(self, selector: str, value: str) -> None:
        self._require_page()
        selector = _validate_selector(selector)
        if not isinstance(value, str) or len(value) > 16_384 or "\x00" in value:
            raise CdpConfigurationError("text value is invalid or too large")
        # Values are inserted as JSON literals in a fixed script; they are never
        # returned to the caller, included in exceptions, or logged.
        selector_literal = json.dumps(selector, ensure_ascii=True)
        value_literal = json.dumps(value, ensure_ascii=True)
        expression = f"""(() => {{
          const e = document.querySelector({selector_literal});
          if (!e) return {{ok:false, reason:'not_found'}};
          const tag = (e.tagName || '').toLowerCase();
          const type = (e.getAttribute('type') || '').toLowerCase();
          const name = e.getAttribute('name') || '';
          const id = e.id || '';
          if (!(['input','textarea'].includes(tag)) || (tag === 'input' && !['','text','search','email','tel','url','number','date'].includes(type)) ||
              /password|passwd|credential|cookie|session|token|secret|otp|mfa/i.test(name + ' ' + id))
            return {{ok:false, reason:'unsafe_element'}};
          const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
          setter.call(e, {value_literal});
          e.dispatchEvent(new Event('input', {{bubbles:true}}));
          e.dispatchEvent(new Event('change', {{bubbles:true}}));
          return {{ok:true}};
        }})()"""
        result = self._page.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        }, self.config.timeout_seconds, self._cancelled)
        value_result = _remote_value(result)
        if not isinstance(value_result, dict) or value_result.get("ok") is not True:
            reason = value_result.get("reason") if isinstance(value_result, dict) else None
            raise CdpElementError("text field was not filled safely" if reason != "not_found" else "text field was not found")

    def fill_choice(self, selector: str, value: str, *, checked: bool | None = None) -> None:
        """Set an explicitly selected select/radio/checkbox control and emit input events."""
        self._require_page()
        selector_literal, value_literal = json.dumps(_validate_selector(selector)), json.dumps(value)
        if type(value) is not str or len(value) > 1000 or "\x00" in value or (checked is not None and type(checked) is not bool):
            raise CdpConfigurationError("choice value is invalid")
        check_expr = "null" if checked is None else ("true" if checked else "false")
        expression = f"""(() => {{const e=document.querySelector({selector_literal}); if(!e)return {{ok:false}}; const tag=e.tagName.toLowerCase(),type=(e.type||'').toLowerCase(); if(tag==='select'){{if(!Array.from(e.options).some(o=>o.value==={value_literal}))return {{ok:false}}; e.value={value_literal};}} else if(tag==='input'&&['checkbox','radio'].includes(type)&&{check_expr}!==null){{e.checked={check_expr};}} else return {{ok:false}}; e.dispatchEvent(new Event('input',{{bubbles:true}})); e.dispatchEvent(new Event('change',{{bubbles:true}})); return {{ok:true}};}})()"""
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        if not isinstance(_remote_value(result), dict) or _remote_value(result).get("ok") is not True:
            raise CdpElementError("choice was not set; check the field selector and allowed option")

    def set_file_input(self, selector: str, file_path: str) -> None:
        """Attach a local file to a file input through CDP; caller must verify document approval."""
        self._require_page()
        selector = _validate_selector(selector)
        if type(file_path) is not str or len(file_path) > 2000 or "\x00" in file_path:
            raise CdpConfigurationError("file path is invalid")
        check = _remote_value(self._page.command("Runtime.evaluate", {"expression": f"(()=>{{const e=document.querySelector({json.dumps(selector)});return Boolean(e&&e.tagName==='INPUT'&&e.type==='file')}})()", "returnByValue": True}, self.config.timeout_seconds, self._cancelled))
        if check is not True:
            raise CdpElementError("file input was not found")
        self._page.command("DOM.enable", {}, self.config.timeout_seconds, self._cancelled)
        document = self._page.command("DOM.getDocument", {"depth": 0}, self.config.timeout_seconds, self._cancelled)
        root_node = document.get("root", {}).get("nodeId")
        if type(root_node) is not int or root_node <= 0:
            raise CdpProtocolError("DOM document node unavailable")
        found = self._page.command("DOM.querySelector", {"nodeId": root_node, "selector": selector},
                                  self.config.timeout_seconds, self._cancelled)
        node_id = found.get("nodeId")
        if type(node_id) is not int or node_id <= 0:
            raise CdpElementError("file input node unavailable")
        self._page.command("DOM.setFileInputFiles", {"files": [file_path], "nodeId": node_id},
                           self.config.timeout_seconds, self._cancelled)

    def verify_file_input(self, selector: str) -> bool:
        """Return only whether a nonempty file is present in the selected file input."""
        self._require_page()
        literal = json.dumps(_validate_selector(selector))
        expression = f"(()=>{{const e=document.querySelector({literal});return Boolean(e&&e.type==='file'&&e.files&&e.files.length===1&&e.files[0].size>0)}})()"
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        return _remote_value(result) is True

    def submit_form(self, selector: str) -> None:
        """Submit an exact form control; MCP caller must consume a matching one-use authorization first."""
        self._require_page()
        literal = json.dumps(_validate_selector(selector))
        expression = f"""(()=>{{const e=document.querySelector({literal}); if(!e||e.tagName!=='BUTTON'&&e.tagName!=='INPUT')return {{ok:false}}; const form=e.form||e.closest('form'); if(!form||e.disabled)return {{ok:false}}; form.requestSubmit(e); return {{ok:true}};}})()"""
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        if not isinstance(_remote_value(result), dict) or _remote_value(result).get("ok") is not True:
            raise CdpElementError("authorized form submit control was not found")

    def click(self, selector: str) -> None:
        """Activate a non-submit button explicitly marked safe by local page markup."""
        self._require_page()
        selector_literal = json.dumps(_validate_selector(selector), ensure_ascii=True)
        expression = f"""(() => {{
          const e = document.querySelector({selector_literal});
          if (!e) return {{ok:false, reason:'not_found'}};
          const tag = (e.tagName || '').toLowerCase();
          const type = (e.getAttribute('type') || '').toLowerCase();
          const text = (e.getAttribute('aria-label') || e.innerText || e.textContent || '').trim();
          if (tag !== 'button' || type === 'submit' || e.closest('form') ||
              e.getAttribute('data-edgebot-safe-action') !== 'true' ||
              /submit|send|apply|application|login|sign in|register|candidatar|inscrever|enviar/i.test(text))
            return {{ok:false, reason:'unsafe_action'}};
          e.click(); return {{ok:true}};
        }})()"""
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        value_result = _remote_value(result)
        if not isinstance(value_result, dict) or value_result.get("ok") is not True:
            raise CdpElementError("button was not activated; action must be a safe local control")

    def click_step(self, selector: str) -> None:
        """Advance a non-submit form step; submission and authentication controls remain blocked."""
        self._require_page()
        literal = json.dumps(_validate_selector(selector))
        expression = f"""(()=>{{const e=document.querySelector({literal});if(!e||e.tagName!=='BUTTON'&&e.tagName!=='INPUT')return {{ok:false}};const t=(e.innerText||e.value||e.getAttribute('aria-label')||'').trim(),type=(e.type||'').toLowerCase();if(e.disabled||type==='submit'||/submit|send|apply|application|login|sign in|register|candidatar|inscrever|enviar|finalizar/i.test(t))return {{ok:false}};e.click();return {{ok:true}}}})()"""
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        if not isinstance(_remote_value(result), dict) or _remote_value(result).get("ok") is not True:
            raise CdpElementError("step control is not a safe non-submit button")

    def verify_field(self, selector: str, value: str, *, checked: bool | None = None) -> bool:
        """Compare a control in-page and return only a boolean, never its value."""
        self._require_page()
        literal, expected = json.dumps(_validate_selector(selector)), json.dumps(value)
        checked_value = "null" if checked is None else ("true" if checked else "false")
        expression = f"(()=>{{const e=document.querySelector({literal});if(!e)return false;return {checked_value}===null?(e.isContentEditable?e.innerText==={expected}:e.value==={expected}):e.checked==={checked_value}}})()"
        result = self._page.command("Runtime.evaluate", {"expression": expression, "returnByValue": True},
                                   self.config.timeout_seconds, self._cancelled)
        return _remote_value(result) is True

    def application_confirmation(self) -> bool:
        """Return a boolean for common explicit post-submit confirmation language."""
        self._require_page()
        result = self._page.command("Runtime.evaluate", {"expression": "(()=>{const t=(document.body?.innerText||'').slice(0,20000);return /application (?:has been )?submitted|application received|thank you for applying|candidatura (?:enviada|recebida)|inscri[cç][aã]o (?:realizada|recebida)/i.test(t)})()", "returnByValue": True},
            self.config.timeout_seconds, self._cancelled)
        return _remote_value(result) is True

    def visual_target(self) -> dict[str, Any]:
        """Return bounded active-tab identity for the separately scoped GUI adapter."""
        self._require_page()
        state = self.inspect_page()
        focus = self._page.command("Runtime.evaluate", {
            "expression": "Boolean(document.hasFocus())", "returnByValue": True,
        }, self.config.timeout_seconds, self._visual_cancel_token())
        focused = _remote_value(focus) is True
        window_id = None
        try:
            result = self._browser.command("Browser.getWindowForTarget",
                {"targetId": self._selected.target_id}, self.config.timeout_seconds, self._cancelled)
            if type(result.get("windowId")) is int and result["windowId"] >= 0:
                window_id = result["windowId"]
        except ChromeCdpError:
            pass
        parts = urlsplit(state.url)
        origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else None
        return {"target_id": self._selected.target_id, "window_id": window_id,
                "origin": origin, "focused": focused}

    def bind_visual_cancel_event(self, event: threading.Event) -> None:
        if not isinstance(event, threading.Event):
            raise CdpConfigurationError("visual cancellation signal is invalid")
        self._visual_cancelled = event

    def clear_visual_cancel_event(self, event: threading.Event) -> None:
        if self._visual_cancelled is event:
            self._visual_cancelled = None

    def cancel_visual_task(self) -> None:
        if self._visual_cancelled is not None:
            self._visual_cancelled.set()

    def _visual_cancel_token(self) -> threading.Event:
        return self._visual_cancelled or self._cancelled

    def visual_viewport(self) -> tuple[int, int]:
        self._require_page()
        result = self._page.command("Page.getLayoutMetrics", {}, self.config.timeout_seconds, self._visual_cancel_token())
        viewport = result.get("cssVisualViewport") or result.get("cssLayoutViewport")
        if not isinstance(viewport, dict):
            raise CdpProtocolError("Chrome did not return visual viewport dimensions")
        width, height = viewport.get("clientWidth"), viewport.get("clientHeight")
        if (type(width) not in (int, float) or type(height) not in (int, float)
                or not 1 <= width <= 20_000 or not 1 <= height <= 20_000):
            raise CdpProtocolError("Chrome viewport dimensions are invalid")
        return int(width), int(height)

    def visual_capture(self) -> bytes:
        """Capture current viewport in memory; callers must not persist it by default."""
        self._require_page()
        result = self._page.command("Page.captureScreenshot", {
            "format": "png", "captureBeyondViewport": False, "fromSurface": True,
        }, self.config.timeout_seconds, self._visual_cancel_token())
        encoded = result.get("data")
        if type(encoded) is not str or len(encoded) > 12_000_000:
            raise CdpProtocolError("Chrome screenshot is invalid or too large")
        try:
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise CdpProtocolError("Chrome screenshot is malformed") from exc
        if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 8_000_000:
            raise CdpProtocolError("Chrome screenshot is invalid or too large")
        return image

    def visual_move(self, x: float, y: float) -> None:
        self._visual_coordinates(x, y)
        self._page.command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y,
            "button": "none"}, self.config.timeout_seconds, self._visual_cancel_token())

    def visual_click(self, x: float, y: float, *, button: str = "left", click_count: int = 1) -> None:
        self._visual_coordinates(x, y)
        if button not in {"left", "middle", "right"} or type(click_count) is not int or not 1 <= click_count <= 2:
            raise CdpConfigurationError("mouse button or click count is invalid")
        self.visual_move(x, y)
        for index in range(click_count):
            params = {"x": x, "y": y, "button": button, "clickCount": index + 1}
            try:
                self._page.command("Input.dispatchMouseEvent", {"type": "mousePressed", **params},
                                   self.config.timeout_seconds, self._visual_cancel_token())
            finally:
                # Always attempt release after a press, even if cancellation arrived.
                self._page.command("Input.dispatchMouseEvent", {"type": "mouseReleased", **params},
                                   self.config.timeout_seconds, threading.Event())

    def visual_type_text(self, text: str) -> None:
        self._require_page()
        if type(text) is not str or len(text) > 8_000 or "\x00" in text:
            raise CdpConfigurationError("text input is invalid or too large")
        self._page.command("Input.insertText", {"text": text}, self.config.timeout_seconds, self._visual_cancel_token())

    def visual_press_keys(self, keys: tuple[str, ...]) -> None:
        self._require_page()
        if type(keys) is not tuple or not 1 <= len(keys) <= 3:
            raise CdpConfigurationError("key combination must have one to three keys")
        modifiers = {"CTRL": ("Control", "ControlLeft", 17, 2),
                     "ALT": ("Alt", "AltLeft", 18, 1),
                     "SHIFT": ("Shift", "ShiftLeft", 16, 8),
                     "META": ("Meta", "MetaLeft", 91, 4)}
        named = {"ENTER": ("Enter", "Enter", 13), "TAB": ("Tab", "Tab", 9),
                 "ESC": ("Escape", "Escape", 27), "ESCAPE": ("Escape", "Escape", 27),
                 "BACKSPACE": ("Backspace", "Backspace", 8), "DELETE": ("Delete", "Delete", 46),
                 "SPACE": (" ", "Space", 32), "ARROWUP": ("ArrowUp", "ArrowUp", 38),
                 "ARROWDOWN": ("ArrowDown", "ArrowDown", 40), "ARROWLEFT": ("ArrowLeft", "ArrowLeft", 37),
                 "ARROWRIGHT": ("ArrowRight", "ArrowRight", 39), "HOME": ("Home", "Home", 36),
                 "END": ("End", "End", 35), "PAGEUP": ("PageUp", "PageUp", 33),
                 "PAGEDOWN": ("PageDown", "PageDown", 34)}
        modifier_keys = [key.upper() for key in keys[:-1]]
        key_name = keys[-1].upper()
        if any(key not in modifiers for key in modifier_keys):
            raise CdpConfigurationError("key combination contains an unsupported modifier")
        if len(modifier_keys) != len(set(modifier_keys)):
            raise CdpConfigurationError("key combination contains duplicate modifiers")
        descriptor = named.get(key_name)
        if descriptor is None and re.fullmatch(r"[A-Z0-9]", key_name):
            code = f"Key{key_name}" if key_name.isalpha() else f"Digit{key_name}"
            vk = ord(key_name)
            descriptor = (key_name.lower() if key_name.isalpha() else key_name, code, vk)
        if descriptor is None:
            raise CdpConfigurationError("key combination contains an unsupported key")
        flags = sum(modifiers[key][3] for key in modifier_keys)
        held = []
        try:
            for key in modifier_keys:
                name, code, vk, bit = modifiers[key]
                self._page.command("Input.dispatchKeyEvent", {"type": "keyDown", "key": name,
                    "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
                    "modifiers": flags}, self.config.timeout_seconds, self._visual_cancel_token())
                held.append((name, code, vk))
            name, code, vk = descriptor
            for event_type in ("keyDown", "keyUp"):
                self._page.command("Input.dispatchKeyEvent", {"type": event_type, "key": name,
                    "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
                    "modifiers": flags}, self.config.timeout_seconds, self._visual_cancel_token())
        finally:
            for name, code, vk in reversed(held):
                self._page.command("Input.dispatchKeyEvent", {"type": "keyUp", "key": name,
                    "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
                    "modifiers": 0}, self.config.timeout_seconds, threading.Event())

    def visual_scroll(self, x: float, y: float, delta_x: float, delta_y: float) -> None:
        self._visual_coordinates(x, y)
        if (type(delta_x) not in (int, float) or type(delta_y) not in (int, float)
                or abs(delta_x) > 2_000 or abs(delta_y) > 2_000):
            raise CdpConfigurationError("scroll delta is invalid")
        self._page.command("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
            "deltaX": delta_x, "deltaY": delta_y}, self.config.timeout_seconds, self._visual_cancel_token())

    def visual_sensitive_focus(self) -> bool:
        self._require_page()
        result = self._page.command("Runtime.evaluate", {"expression": "(() => { const e=document.activeElement; if(!e) return false; const s=[e.type,e.name,e.id,e.getAttribute('autocomplete')||''].join(' '); return /password|passwd|credential|cookie|session|token|secret|otp|mfa|one-time-code/i.test(s); })()",
            "returnByValue": True}, self.config.timeout_seconds, self._visual_cancel_token())
        return _remote_value(result) is True

    def visual_security_challenge(self) -> bool:
        self._require_page()
        result = self._page.command("Runtime.evaluate", {"expression": "(() => { const t=(document.body?.innerText||'').slice(0,20000); return Boolean(document.querySelector('iframe[src*=captcha i], [class*=captcha i], [id*=captcha i]')) || /verify you are human|security challenge|multi.factor|one.time code|código de verificação|código MFA|captcha/i.test(t); })()",
            "returnByValue": True}, self.config.timeout_seconds, self._visual_cancel_token())
        return _remote_value(result) is True

    def visual_authentication_complete(self, original_url: str) -> bool:
        """Return a bounded auth-state signal; never return page text or form values."""
        if not isinstance(original_url, str) or len(original_url) > 4096:
            raise CdpConfigurationError("original auth URL is invalid")
        state = self.inspect_page()
        before, after = urlsplit(original_url), urlsplit(state.url)
        if (before.scheme, before.netloc) != (after.scheme, after.netloc):
            return False
        auth_path = re.compile(r"(?:^|/)(?:login|signin|sign-in|signup|checkpoint|authwall|mfa|verify)(?:/|$)", re.I)
        if auth_path.search(after.path) or after.path.casefold().startswith("/uas/login"):
            return False
        result = self._page.command("Runtime.evaluate", {
            "expression": "(() => { const body=(document.body?.innerText||'').slice(0,20000); return {waiting:Boolean(document.querySelector('input[type=password],input[autocomplete=current-password],input[autocomplete=one-time-code]')) || Boolean(document.querySelector('form')) && /sign in|log in|entrar|senha|password|código|code|verify|verificar/i.test(body), account:Boolean(/sign out|log out|logout|my account|profile|conta|sair|perfil/i.test(body))}; })()",
            "returnByValue": True,
        }, self.config.timeout_seconds, self._visual_cancel_token())
        value = _remote_value(result)
        if (not isinstance(value, dict) or value.get("waiting") is True
                or self.visual_security_challenge()):
            return False
        # Some career sites serve both the pre-login gate and the application
        # form at the exact same URL. Once auth controls disappear from a fully
        # loaded page, the shared browser session has moved past the gate.
        return (after.path != before.path or after.query != before.query or
                value.get("account") is True or value.get("waiting") is False)

    def visual_authentication_pending(self) -> bool:
        """Return only whether visible password/MFA/login controls are still present."""
        self._require_page()
        result = self._page.command("Runtime.evaluate", {"expression": "(()=>{const body=(document.body?.innerText||'').slice(0,20000);return Boolean(document.querySelector('input[type=password],input[autocomplete=current-password],input[autocomplete=one-time-code]'))||Boolean(document.querySelector('form'))&&/sign in|log in|entrar|senha|password|código|code|verify|verificar/i.test(body)})()", "returnByValue": True}, self.config.timeout_seconds, self._visual_cancel_token())
        return _remote_value(result) is True

    def visual_click_may_submit(self, x: float, y: float) -> bool:
        """Return only a risk bit; never expose labels, links or field values."""
        self._visual_coordinates(x, y)
        expression = (
            "(() => { const e=document.elementFromPoint(" + str(float(x)) + "," + str(float(y)) + "); "
            "if(!e) return true; const c=e.closest('button,input,a,[role=\"button\"]')||e; "
            "const tag=(c.tagName||'').toLowerCase(), type=(c.getAttribute('type')||'').toLowerCase(); "
            "const label=(c.getAttribute('aria-label')||c.innerText||c.textContent||'').trim(); "
            "const href=c.getAttribute('href')||''; return (tag==='button'&&(!type||type==='submit')&&Boolean(c.closest('form')))|| "
            "type==='submit'||/apply|application|submit|send|candidatar|inscrever|enviar/i.test(label+' '+href); })()")
        result = self._page.command("Runtime.evaluate", {"expression": expression,
            "returnByValue": True}, self.config.timeout_seconds, self._visual_cancel_token())
        return _remote_value(result) is True

    def _visual_coordinates(self, x: float, y: float) -> None:
        self._require_page()
        if type(x) not in (int, float) or type(y) not in (int, float):
            raise CdpConfigurationError("pointer coordinates must be numeric")
        width, height = self.visual_viewport()
        if not 0 <= x < width or not 0 <= y < height:
            raise CdpConfigurationError("pointer coordinate is outside the selected tab viewport")

    def wait_for_event(self, event_name: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        self._require_page()
        if event_name not in {"Page.loadEventFired", "Page.domContentEventFired"}:
            raise CdpConfigurationError("only page lifecycle events with non-sensitive payloads are exposed")
        timeout = self.config.timeout_seconds if timeout_seconds is None else timeout_seconds
        if type(timeout) not in (float, int) or not 0.01 <= timeout <= 60:
            raise CdpConfigurationError("event timeout must be between 0.01 and 60")
        params = self._page.wait_for_event(event_name, float(timeout), self._cancelled)
        timestamp = params.get("timestamp")
        return {"timestamp": timestamp} if isinstance(timestamp, (int, float)) else {}

    def capture_evidence(self) -> CdpEvidence:
        state = self.inspect_page()
        parts = urlsplit(state.url)
        return CdpEvidence(f"{parts.scheme}://{parts.netloc}", len(state.elements), time.monotonic())

    def reconnect(self) -> None:
        """Reconnect without replaying the last command or navigation."""
        self._ensure_open()
        if self._browser is None:
            raise CdpDisconnectedError("browser connection was not initialized")
        selected_id = self._selected.target_id if self._selected else None
        self._close_page_channel()
        self._browser.close()
        self._browser = None
        self.initialize()
        if selected_id:
            self.select_tab(selected_id)

    def cancel(self) -> None:
        self._cancelled.set()
        if not self._closed:
            self._state = CdpState.CANCELLED

    def browser_uses_profile(self, profile_dir: str | os.PathLike[str]) -> bool:
        """Verify the attached Chrome's own command line without returning it."""
        browser = self._require_browser()
        result = browser.command("Browser.getBrowserCommandLine", {}, self.config.timeout_seconds,
                                 self._cancelled)
        arguments = result.get("arguments")
        if type(arguments) is not list or any(type(item) is not str for item in arguments):
            raise CdpProtocolError("Chrome did not provide a valid profile identity")
        expected = os.path.normcase(os.path.abspath(os.fspath(profile_dir)))
        actual = None
        for index, argument in enumerate(arguments):
            if argument.startswith("--user-data-dir="):
                actual = argument.split("=", 1)[1]
            elif argument == "--user-data-dir" and index + 1 < len(arguments):
                actual = arguments[index + 1]
        return actual is not None and os.path.normcase(os.path.abspath(actual)) == expected

    def shutdown_browser(self) -> None:
        """Ask Chrome to close cleanly, allowing its profile to flush to disk."""
        browser = self._require_browser()
        try:
            browser.command("Browser.close", {}, self.config.timeout_seconds, self._cancelled)
        except CdpDisconnectedError:
            # Chrome may close the WebSocket before replying to Browser.close.
            pass
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._state = CdpState.CLOSED
            self._cancelled.set()
            self._close_page_channel()
            if self._browser:
                self._browser.close()
                self._browser = None

    def _http_json(self, path: str) -> Any:
        self._ensure_open()
        connection = http.client.HTTPConnection("127.0.0.1", self.config.port,
                                                timeout=float(self.config.timeout_seconds))
        try:
            connection.request("GET", path, headers={"Host": f"127.0.0.1:{self.config.port}", "Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise CdpProtocolError(f"Chrome discovery endpoint returned HTTP {response.status}")
            body = response.read(_MAX_HTTP_BODY + 1)
            if len(body) > _MAX_HTTP_BODY:
                raise CdpProtocolError("Chrome discovery response exceeds size limit")
            try:
                return json.loads(body)
            except (ValueError, UnicodeDecodeError) as exc:
                raise CdpProtocolError("Chrome discovery response is malformed JSON") from exc
        except TimeoutError as exc:
            raise CdpTimeoutError("Chrome discovery endpoint timed out") from exc
        except OSError as exc:
            raise CdpDisconnectedError("cannot reach configured 127.0.0.1 Chrome endpoint") from exc
        finally:
            connection.close()

    def _connect_channel(self, ws_url: Any, *, kind: str) -> _CommandChannel:
        self._validate_websocket_url(ws_url, kind=kind)
        try:
            websocket = connect(
                ws_url, open_timeout=float(self.config.timeout_seconds),
                close_timeout=1, max_size=_MAX_WS_MESSAGE,
                compression=None, proxy=None,
            )
        except Exception as exc:
            raise CdpDisconnectedError("cannot connect to validated local Chrome WebSocket") from exc
        return _CommandChannel(websocket)

    def _validate_websocket_url(self, value: Any, *, kind: str) -> None:
        if not isinstance(value, str) or len(value) > 512:
            raise CdpConfigurationError("Chrome WebSocket URL is missing or invalid")
        parsed = urlsplit(value)
        expected_path = "browser" if kind == "browser" else "page"
        if (parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or parsed.port != self.config.port
                or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
                or not re.fullmatch(rf"/devtools/{expected_path}/[A-Za-z0-9._-]{{1,160}}", parsed.path)):
            raise CdpConfigurationError("Chrome WebSocket URL violates the configured loopback endpoint policy")

    def _validate_navigation_url(self, url: str) -> None:
        if not isinstance(url, str) or len(url) > 4096 or any(ord(char) < 32 for char in url):
            raise CdpConfigurationError("navigation URL is invalid or too large")
        parsed = urlsplit(url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise CdpConfigurationError("navigation URL has an invalid port") from exc
        if parsed.username is not None or parsed.password is not None or parsed.fragment:
            raise CdpConfigurationError("navigation URL cannot contain credentials or a fragment")
        path_lower = parsed.path.casefold()
        if (not self.config.allow_auth_routes and
                (re.search(r"(?:^|/)(?:login|signup|checkpoint|authwall)(?:/|$)", path_lower) or path_lower.startswith("/uas/login"))):
            raise CdpConfigurationError("authentication and challenge routes are outside this phase")
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and port is not None:
            if parsed.query:
                raise CdpConfigurationError("loopback fixture navigation does not accept query strings")
            return
        origin = _url_origin(url)
        if parsed.scheme != "https" or origin not in self.config.allowed_origins:
            raise CdpConfigurationError("navigation destination is not an exact configured HTTPS origin")
        if len(parsed.query) > 2048:
            raise CdpConfigurationError("navigation query is too large")
        sensitive_keys = {"token", "access_token", "auth", "session", "password", "passwd", "code", "secret", "cookie"}
        if any(key.casefold() in sensitive_keys for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
            raise CdpConfigurationError("navigation query contains a secret-like parameter")

    def _url_allowed_for_target(self, url: str, target_id: str) -> bool:
        try:
            self._validate_navigation_url(url)
            parsed = urlsplit(url)
            if parsed.scheme == "https":
                # Existing account tabs are visible only during explicit remote
                # authentication, bound to exact user-selected origins.
                return target_id in self._managed_targets or self.config.allow_existing_origin_tabs
            return True
        except CdpConfigurationError:
            return False

    def _guard_fetch_event(self, channel: _CommandChannel, event: dict[str, Any]) -> bool:
        if event.get("method") != "Fetch.requestPaused":
            return False
        params = event.get("params")
        request = params.get("request") if isinstance(params, dict) else None
        request_id = params.get("requestId") if isinstance(params, dict) else None
        url = request.get("url") if isinstance(request, dict) else None
        headers = request.get("headers", {}) if isinstance(request, dict) else None
        if (not isinstance(request_id, str) or len(request_id) > 256 or not isinstance(url, str)
                or not isinstance(headers, dict)):
            raise CdpProtocolError("Fetch guard received invalid request metadata")
        # Values are deliberately not inspected, retained or logged. Any
        # ambient browser credential/session header stops the request.
        sensitive_headers = {"cookie", "authorization", "proxy-authorization", "x-li-user-session-key"}
        has_sensitive_header = any(type(name) is str and name.casefold() in sensitive_headers for name in headers)
        try:
            self._validate_navigation_url(url)
            allowed = not has_sensitive_header or self.config.allow_session_headers
        except CdpConfigurationError:
            allowed = False
        if allowed:
            channel.send_oneway("Fetch.continueRequest", {"requestId": request_id})
        else:
            channel.send_oneway("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            self._blocked_external_requests += 1
        return True

    def _require_browser(self) -> _CommandChannel:
        self._ensure_open()
        if self._browser is None:
            self.initialize()
        assert self._browser is not None
        return self._browser

    def _require_page(self) -> _CommandChannel:
        self._ensure_open()
        if self._cancelled.is_set():
            raise CdpCancelledError("CDP operation cancelled")
        if self._page is None:
            raise CdpProtocolError("select or open a Chrome tab first")
        return self._page

    def _ensure_open(self) -> None:
        if self._closed:
            raise CdpDisconnectedError("Chrome CDP adapter is closed")
        if self._cancelled.is_set():
            raise CdpCancelledError("CDP operation cancelled")

    def _close_page_channel(self) -> None:
        if self._page:
            self._page.close()
            self._page = None

    def __enter__(self) -> "ChromeCdpAdapter":
        self.initialize()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _remote_value(result: dict[str, Any]) -> Any:
    remote = result.get("result")
    if not isinstance(remote, dict):
        raise CdpProtocolError("CDP returned no remote result")
    if result.get("exceptionDetails"):
        raise CdpProtocolError("page operation raised an exception")
    return remote.get("value")


def _validate_selector(selector: str) -> str:
    if not isinstance(selector, str) or not _SAFE_SELECTOR_RE.fullmatch(selector.strip()):
        raise CdpConfigurationError("CSS selector must be non-empty, bounded text")
    return selector.strip()


def _safe_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            return "[non-http URL]"
        if parsed.username is not None or parsed.password is not None:
            return f"{parsed.scheme}://[redacted]@{parsed.hostname or ''}/[redacted]"
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except Exception:
        return "[invalid URL]"


def _url_origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if not parsed.scheme or not parsed.hostname:
            return ""
        default_port = 443 if parsed.scheme == "https" else 80
        port = parsed.port
        authority = parsed.hostname.casefold()
        if port is not None and port != default_port:
            authority = f"{authority}:{port}"
        return f"{parsed.scheme.casefold()}://{authority}"
    except ValueError:
        return ""


def _validate_exact_https_origin(origin: str) -> None:
    if not isinstance(origin, str) or len(origin) > 255 or any(ord(char) < 32 for char in origin):
        raise CdpConfigurationError("allowed origin must be an exact HTTPS origin")
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError as exc:
        raise CdpConfigurationError("allowed origin has an invalid port") from exc
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query
            or parsed.fragment or port not in (None, 443) or parsed.hostname in ("localhost", "127.0.0.1", "::1")):
        raise CdpConfigurationError("allowed_origins entries must be exact public HTTPS origins without paths")
    host = parsed.hostname.casefold()
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
        raise CdpConfigurationError("allowed origin hostname is invalid")
    canonical = f"https://{host}"
    if origin.rstrip("/") != canonical:
        raise CdpConfigurationError("allowed origin must use a canonical lowercase host and default HTTPS port")


def _redact_text(value: str, limit: int) -> str:
    value = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[redacted-email]", value, flags=re.I)
    value = re.sub(r"(?<!\w)(?:\+?\d[\d(). -]{7,}\d)(?!\w)", "[redacted-phone]", value)
    return value[:limit]
