"""Unauthenticated reader for Ashby's documented public job-board feed."""

from __future__ import annotations

import hashlib
import json
import re
from http.client import HTTPSConnection
import threading
from datetime import datetime, timezone
from urllib.parse import quote

from experimental.mvp.job_discovery import (ASHBY_SELECTORS_VERSION, DiscoveredJob, FieldConfidence,
                                            JobEvidence, _clean)
from experimental.mvp.remotive_provider import SearchCancelSignal, SearchCancelledError


_MAX_RESPONSE = 4_000_000
_MAX_JOBS = 500
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}\Z")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\Z")


class AshbyError(RuntimeError):
    pass


class AshbyUnavailableError(AshbyError):
    """A transport failure or retryable upstream server response."""


class AshbyJobProvider:
    """Fetch listed published roles for one user-selected public board slug."""

    SELECTORS_VERSION = ASHBY_SELECTORS_VERSION

    def __init__(self, board: str, *, timeout_seconds: float = 15,
                 cancel_event: threading.Event | None = None,
                 connection_factory=HTTPSConnection):
        if type(board) is not str or not _BOARD.fullmatch(board):
            raise ValueError("Ashby board must be a public board name from its hosted URL")
        if type(timeout_seconds) not in (int, float) or not .1 <= timeout_seconds <= 60:
            raise ValueError("Ashby timeout must be between 0.1 and 60 seconds")
        self.board = board
        self.timeout_seconds = timeout_seconds
        self.cancel_event = cancel_event or SearchCancelSignal()
        self.connection_factory = connection_factory

    def discover(self, _adapter=None, *, captured_at: datetime | None = None) -> tuple[DiscoveredJob, ...]:
        if self.cancel_event.is_set():
            raise SearchCancelledError("search cancelled")
        path = f"/posting-api/job-board/{quote(self.board, safe='')}?includeCompensation=false"
        connection = self.connection_factory("api.ashbyhq.com", timeout=self.timeout_seconds)
        if isinstance(self.cancel_event, SearchCancelSignal):
            self.cancel_event.attach(connection)
        try:
            connection.request("GET", path, headers={"Accept": "application/json", "User-Agent": "EdgeBot/1.0"})
            response = connection.getresponse()
            if self.cancel_event.is_set():
                raise SearchCancelledError("search cancelled")
            try:
                if response.status != 200:
                    if 500 <= response.status <= 599:
                        raise AshbyUnavailableError(f"Ashby public feed returned HTTP {response.status}")
                    raise AshbyError(f"Ashby public feed returned HTTP {response.status}")
                body = response.read(_MAX_RESPONSE + 1)
            finally:
                if response is not None:
                    response.close()
        except SearchCancelledError:
            raise
        except (TimeoutError, OSError) as exc:
            if self.cancel_event.is_set():
                raise SearchCancelledError("search cancelled") from exc
            raise AshbyUnavailableError("Ashby public feed connection failed") from exc
        finally:
            if isinstance(self.cancel_event, SearchCancelSignal):
                self.cancel_event.detach(connection)
            connection.close()
        if self.cancel_event.is_set():
            raise SearchCancelledError("search cancelled")
        if len(body) > _MAX_RESPONSE:
            raise AshbyError("Ashby public feed exceeded the response size limit")
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise AshbyError("Ashby public feed did not return valid JSON") from exc
        records = payload.get("jobs") if type(payload) is dict else None
        if type(records) is not list:
            raise AshbyError("Ashby public feed has an unexpected structure")
        stamp = (captured_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        jobs = []
        seen = set()
        for raw in records[:_MAX_JOBS]:
            if self.cancel_event.is_set():
                raise SearchCancelledError("search cancelled")
            if type(raw) is not dict or raw.get("isListed") is not True:
                continue
            try:
                item = self._normalize(raw, stamp)
            except (KeyError, TypeError, ValueError):
                continue
            if item.stable_key not in seen:
                seen.add(item.stable_key)
                jobs.append(item)
        return tuple(jobs)

    def _normalize(self, raw: dict, captured_at: str) -> DiscoveredJob:
        job_id = raw.get("id")
        if type(job_id) is not str or not _UUID.fullmatch(job_id):
            raise ValueError("job identity is missing")
        job_id = job_id.lower()
        title = _clean(raw.get("title"), limit=500)
        if not title:
            raise ValueError("job title is missing")
        url = f"https://jobs.ashbyhq.com/{self.board}/{job_id}"
        company = _clean(raw.get("companyName"), limit=500)
        location = _clean(raw.get("location"), limit=500)
        description = _clean(raw.get("descriptionPlain") or raw.get("descriptionHtml"), limit=8_000)
        workplace = raw.get("workplaceType")
        mode = "remote" if raw.get("isRemote") is True or workplace == "Remote" else (
            "hybrid" if workplace == "Hybrid" else "onsite" if workplace == "OnSite" else None)
        published = _clean(raw.get("publishedDate"), limit=80)
        payload = {"title": title, "company": company, "location": location, "work_mode": mode,
                   "description": description, "published_at": published, "availability": "listed", "url": url}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()
        confidence = FieldConfidence("observed", "observed" if company else "missing",
                                     "observed" if location else "missing",
                                     "observed" if mode else "missing",
                                     "observed" if description else "missing",
                                     "observed" if published else "missing")
        evidence = JobEvidence(url, ASHBY_SELECTORS_VERSION, digest, captured_at)
        return DiscoveredJob("ashby", f"ashby:{job_id}", job_id, url, title, company, location, mode,
                             description, published, "listed", confidence, evidence)
