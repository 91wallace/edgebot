"""Reader for Remotive's documented public remote-jobs API.

Uses only the API endpoint (never site scraping), no account or key. The caller
must respect Remotive's published rate guidance and link to Remotive/source.
"""

from __future__ import annotations

from html.parser import HTMLParser
from http.client import HTTPSConnection
import json
import socket
import threading
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from experimental.m2.f3.chrome_cdp import DomCardSnapshot
from experimental.mvp.job_discovery import LinkedInJobProvider


API_URL = "https://remotive.com/api/remote-jobs"
MAX_RESPONSE_BYTES = 5_000_000
MAX_JOBS = 100


class RemotiveError(RuntimeError):
    pass


class RemotiveTimeoutError(RemotiveError, TimeoutError):
    pass


class RemotiveUnavailableError(RemotiveError):
    """A transport failure or retryable upstream server response."""


class SearchCancelledError(RemotiveError):
    pass


class SearchCancelSignal(threading.Event):
    """Event that also closes an in-flight HTTPS connection on cancellation."""

    def __init__(self):
        super().__init__()
        self._connection = None
        self._connection_lock = threading.Lock()

    def attach(self, connection):
        with self._connection_lock:
            if self.is_set():
                connection.close()
                raise SearchCancelledError("search cancelled")
            self._connection = connection

    def detach(self, connection):
        with self._connection_lock:
            if self._connection is connection:
                self._connection = None

    def set(self):
        super().set()
        with self._connection_lock:
            connection = self._connection
        if connection is not None:
            connection.close()


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _description(value: object) -> str | None:
    if type(value) is not str:
        return None
    parser = _TextExtractor()
    try:
        parser.feed(value[:40_000])
        return " ".join(" ".join(parser.parts).split())[:2_500].strip() or None
    except Exception:
        return " ".join(value.split())[:2_500].strip() or None


def _fetch(url: str, timeout: float, cancel_event: threading.Event) -> bytes:
    if cancel_event.is_set():
        raise SearchCancelledError("search cancelled")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "remotive.com" or parsed.port not in (None, 443):
        raise RemotiveError("Remotive request target is invalid")
    connection = HTTPSConnection("remotive.com", timeout=timeout)
    try:
        if isinstance(cancel_event, SearchCancelSignal):
            cancel_event.attach(connection)
        connection.request("GET", parsed.path + ("?" + parsed.query if parsed.query else ""),
                           headers={"Accept": "application/json", "User-Agent": "EdgeBotLocal/1.0"})
        response = connection.getresponse()
        if response.status != 200:
            if 500 <= response.status <= 599:
                raise RemotiveUnavailableError(f"Remotive returned HTTP {response.status}")
            raise RemotiveError(f"Remotive returned HTTP {response.status}")
        length = response.getheader("Content-Length")
        if length and int(length) > MAX_RESPONSE_BYTES:
            raise RemotiveError("Remotive response exceeds size limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            if cancel_event.is_set():
                raise SearchCancelledError("search cancelled")
            chunk = response.read(min(64_000, MAX_RESPONSE_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise RemotiveError("Remotive response exceeds size limit")
        return b"".join(chunks)
    except socket.timeout as exc:
        raise RemotiveTimeoutError("Remotive request timed out") from exc
    except OSError as exc:
        if cancel_event.is_set():
            raise SearchCancelledError("search cancelled") from exc
        raise RemotiveUnavailableError("Remotive is unavailable") from exc
    finally:
        if isinstance(cancel_event, SearchCancelSignal):
            cancel_event.detach(connection)
        connection.close()


class RemotiveJobProvider(LinkedInJobProvider):
    """Fetch, validate and normalize a bounded page from Remotive public API."""

    SELECTORS_VERSION = "remotive-public-api-v1"
    FIELD_SELECTORS = LinkedInJobProvider.FIELD_SELECTORS

    def __init__(self, *, fetcher=_fetch, timeout_seconds: float = 15.0, limit: int = MAX_JOBS,
                 role: str = "", keywords: tuple[str, ...] = (), cancel_event=None):
        if not callable(fetcher) or type(timeout_seconds) not in (int, float) or not 0.2 <= timeout_seconds <= 30:
            raise ValueError("Remotive fetcher or timeout is invalid")
        if type(limit) is not int or not 1 <= limit <= MAX_JOBS:
            raise ValueError("Remotive result limit is invalid")
        self.fetcher = fetcher
        self.timeout_seconds = float(timeout_seconds)
        self.limit = limit
        if type(role) is not str or len(role) > 120 or type(keywords) is not tuple or len(keywords) > 30:
            raise ValueError("Remotive query fields are invalid")
        self.role = role
        self.keywords = keywords
        self.cancel_event = cancel_event or threading.Event()

    def discover(self, adapter) -> tuple:
        cancel_event = self.cancel_event
        if cancel_event.is_set():
            raise SearchCancelledError("search cancelled")
        terms = tuple(item.strip() for item in (self.role, *self.keywords) if type(item) is str and item.strip())
        query = " ".join(dict.fromkeys(terms))
        params = {"limit": str(self.limit)}
        if query:
            params["search"] = query[:160]
        url = API_URL + "?" + urlencode(params)
        payload = self.fetcher(url, self.timeout_seconds, cancel_event)
        if cancel_event.is_set():
            raise SearchCancelledError("search cancelled")
        try:
            data = json.loads(payload)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemotiveError("Remotive returned invalid JSON") from exc
        if type(data) is not dict or type(data.get("jobs")) is not list:
            raise RemotiveError("Remotive response has an invalid schema")
        raw_jobs = data["jobs"]
        if len(raw_jobs) > 2_000:
            raise RemotiveError("Remotive response contains too many jobs")
        cards: list[DomCardSnapshot] = []
        for raw in raw_jobs:
            if type(raw) is not dict:
                continue
            job_id = raw.get("id")
            href = raw.get("url")
            if type(job_id) not in (str, int) or not str(job_id).isdigit() or type(href) is not str:
                continue
            cards.append(DomCardSnapshot(str(job_id), href, (
                ("title", raw.get("title") if type(raw.get("title")) is str else None),
                ("company", raw.get("company_name") if type(raw.get("company_name")) is str else None),
                ("location", raw.get("candidate_required_location") if type(raw.get("candidate_required_location")) is str else None),
                ("work_mode", "Remote"),
                ("description", _description(raw.get("description"))),
                ("published_at", raw.get("publication_date") if type(raw.get("publication_date")) is str else None),
                ("status", None),
            )))
        return self.normalize_cards(tuple(cards[:self.limit]), captured_at=datetime.now(timezone.utc))
