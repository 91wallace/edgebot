"""Public job discovery over the existing Chrome/CDP transport.

This module only reads bounded DOM text from a caller-selected page. It does
not log in, submit applications, inspect form values, or access M1 storage.
External navigation is opt-in through the CDP adapter's exact-origin policy;
tests and fixtures remain local and synthetic.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlsplit, urlunsplit
import uuid

from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, CdpConfigurationError, DomCardSnapshot
from experimental.mvp.application_flow import MatchPolicy, score_skill_overlap


LINKEDIN_ORIGIN = "https://www.linkedin.com"
LINKEDIN_SELECTORS_VERSION = "linkedin-public-jobs-v1"
GUPY_SELECTORS_VERSION = "gupy-public-jobs-v1"
REMOTIVE_SELECTORS_VERSION = "remotive-public-api-v1"
ASHBY_SELECTORS_VERSION = "ashby-public-job-board-api-v1"
CATHO_SELECTORS_VERSION = "catho-public-jobs-v1"
_JOB_PATH = re.compile(r"^/jobs/view/(\d+)/?$")
_GUPY_PATH = re.compile(r"^/jobs/(\d+)(?:/[^/?#]+)?/?$")
_REMOTIVE_PATH = re.compile(r"^/remote-jobs/(?:[a-z0-9-]+/)*[a-z0-9-]+-(\d+)/?$", re.I)
_PERSONAL_DATA = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}|(?<!\w)\+?\d[\d(). -]{7,}\d(?!\w)", re.I)
_WORK_TERMS = {
    "remote": re.compile(r"\b(remote|remoto|remota|work from home|home office)\b", re.I),
    "hybrid": re.compile(r"\b(hybrid|híbrido|hibrido|híbrida|hibrida)\b", re.I),
    "onsite": re.compile(r"\b(on[ -]?site|presencial|in person)\b", re.I),
}


@dataclass(frozen=True, slots=True)
class FieldConfidence:
    title: str
    company: str
    location: str
    work_mode: str
    description: str
    published_at: str

    def __post_init__(self) -> None:
        allowed = {"observed", "missing", "ambiguous"}
        if any(type(getattr(self, name)) is not str or getattr(self, name) not in allowed
               for name in ("title", "company", "location", "work_mode", "description", "published_at")):
            raise ValueError("field confidence state is invalid")


@dataclass(frozen=True, slots=True)
class JobEvidence:
    source_url: str
    selector_version: str
    content_sha256: str
    captured_at: str

    def __post_init__(self) -> None:
        if self.selector_version not in {LINKEDIN_SELECTORS_VERSION, GUPY_SELECTORS_VERSION, CATHO_SELECTORS_VERSION, REMOTIVE_SELECTORS_VERSION, ASHBY_SELECTORS_VERSION} or not re.fullmatch(r"[0-9a-f]{64}", self.content_sha256):
            raise ValueError("job evidence metadata is invalid")
        canonical, _, _ = _canonical_job_url(self.source_url)
        if canonical != self.source_url:
            raise ValueError("job evidence URL must be canonical")
        try:
            timestamp = datetime.fromisoformat(self.captured_at)
        except (TypeError, ValueError) as exc:
            raise ValueError("job evidence timestamp is invalid") from exc
        if timestamp.tzinfo is None:
            raise ValueError("job evidence timestamp must include a timezone")


@dataclass(frozen=True, slots=True)
class DiscoveredJob:
    source: str
    stable_key: str
    source_job_id: str
    url: str
    title: str
    company: str | None
    location: str | None
    work_mode: str | None
    description: str | None
    published_at: str | None
    availability: str
    confidence: FieldConfidence
    evidence: JobEvidence

    def __post_init__(self) -> None:
        if type(self.confidence) is not FieldConfidence or type(self.evidence) is not JobEvidence:
            raise ValueError("discovered job evidence types are invalid")
        valid_id = type(self.source_job_id) is str and (self.source_job_id.isdigit() or
                    self.source == "ashby" and bool(re.fullmatch(
                        r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                        self.source_job_id)))
        if type(self.source) is not str or self.source not in {"linkedin", "gupy", "catho", "remotive", "ashby"} or not valid_id:
            raise ValueError("discovered job source identity is invalid")
        if self.stable_key != f"{self.source}:{self.source_job_id}":
            raise ValueError("discovered job stable key does not match its source identity")
        canonical, source_id, source = _canonical_job_url(self.url)
        if canonical != self.url or source_id != self.source_job_id or source != self.source or self.evidence.source_url != self.url:
            raise ValueError("discovered job URL and evidence identity are inconsistent")
        if type(self.title) is not str or not self.title.strip() or len(self.title) > 500:
            raise ValueError("discovered job title is invalid")
        for name, value, limit in (("company", self.company, 500), ("location", self.location, 500),
                                   ("work_mode", self.work_mode, 32), ("description", self.description, 8_000),
                                   ("published_at", self.published_at, 80)):
            if value is not None and (type(value) is not str or not value.strip() or len(value) > limit):
                raise ValueError(f"discovered job {name} is invalid")
            if value is not None and _clean(value, limit=limit) != value:
                raise ValueError(f"discovered job {name} is not normalized or contains redacted data")
        if self.work_mode not in (None, "remote", "hybrid", "onsite"):
            raise ValueError("discovered job work mode is outside the closed vocabulary")
        if type(self.availability) is not str or self.availability not in ("listed", "expired"):
            raise ValueError("discovered job availability is invalid")
        if self.confidence.title != "observed":
            raise ValueError("discovered job title confidence must be observed")
        payload = {"title": self.title, "company": self.company, "location": self.location,
                   "work_mode": self.work_mode, "description": self.description,
                   "published_at": self.published_at, "availability": self.availability,
                   "url": self.url}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")).encode("utf-8")).hexdigest()
        if digest != self.evidence.content_sha256:
            raise ValueError("job content does not match its evidence digest")
        for value, state, field in (
            (self.company, self.confidence.company, "company"),
            (self.location, self.confidence.location, "location"),
            (self.description, self.confidence.description, "description"),
            (self.published_at, self.confidence.published_at, "published_at"),
        ):
            if (value is None and state == "observed") or (value is not None and state != "observed"):
                raise ValueError(f"discovered job {field} and confidence disagree")
        if (self.work_mode is None) == (self.confidence.work_mode == "observed"):
            raise ValueError("discovered job work mode and confidence disagree")


@dataclass(frozen=True, slots=True)
class JobMatch:
    stable_key: str
    score: int
    eligible: bool
    reason: str

    def __post_init__(self) -> None:
        if (type(self.stable_key) is not str or not re.fullmatch(r"(?:linkedin|gupy|catho|remotive):\d+|ashby:[0-9a-f-]{36}", self.stable_key)
                or type(self.score) is not int or not 0 <= self.score <= 100
                or type(self.eligible) is not bool
                or type(self.reason) is not str
                or self.reason not in {"work_mode_unknown_or_disallowed", "location_unknown_or_disallowed",
                                       "salary_not_observed", "job_explicitly_expired",
                                       "match_threshold_met", "match_below_threshold",
                                       "awaiting_validated_profile"}):
            raise ValueError("job match result is invalid")
        if self.eligible != (self.reason == "match_threshold_met"):
            raise ValueError("job match eligibility contradicts its reason")


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    discovered: tuple[DiscoveredJob, ...]
    matches: tuple[JobMatch, ...]
    inserted: int


@runtime_checkable
class JobProvider(Protocol):
    """Platform-neutral boundary; providers share the same CDP transport."""

    def discover(self, adapter: ChromeCdpAdapter) -> tuple[DiscoveredJob, ...]: ...


class LinkedInJobProvider:
    """Versioned best-effort selectors for public LinkedIn job result cards."""

    SELECTORS_VERSION = LINKEDIN_SELECTORS_VERSION

    CARD_SELECTOR = "div.base-card, li.jobs-search-results__list-item, li.scaffold-layout__list-item"
    LINK_SELECTOR = "a.base-card__full-link, a[href*='/jobs/view/']"
    FIELD_SELECTORS = (
        ("title", "h3.base-search-card__title, h3, a[aria-label*='job']"),
        ("company", "h4.base-search-card__subtitle, h4, a[data-tracking-control-name*='company']"),
        ("location", "span.job-search-card__location, .job-search-card__location, .artdeco-entity-lockup__caption"),
        ("work_mode", ".job-card-container__metadata-item, .workplace-type, [data-test-workplace-type]"),
        ("description", ".base-search-card__metadata, .job-card-list__insight"),
        ("published_at", "time[datetime], time"),
        ("status", ".job-search-card__listdate, .job-card-container__footer-item"),
    )
    DETAIL_FIELD_SELECTORS = (
        ("title", "h1"),
        ("company", ".topcard__org-name-link, .job-details-jobs-unified-top-card__company-name"),
        ("location", ".topcard__flavor--bullet, .job-details-jobs-unified-top-card__primary-description-container"),
        ("work_mode", ".job-details-jobs-unified-top-card__workplace-type, .workplace-type"),
        ("description", ".show-more-less-html__markup, .description__text"),
        ("published_at", "time[datetime], time"),
        ("status", ".job-details-jobs-unified-top-card__job-insight"),
    )

    def __init__(self, *, allow_local_fixture: bool = False) -> None:
        if type(allow_local_fixture) is not bool:
            raise ValueError("allow_local_fixture must be an explicit boolean")
        self.allow_local_fixture = allow_local_fixture

    def discover(self, adapter: ChromeCdpAdapter) -> tuple[DiscoveredJob, ...]:
        if type(adapter) is not ChromeCdpAdapter:
            raise TypeError("LinkedInJobProvider requires the existing ChromeCdpAdapter")
        page = adapter.inspect_page()
        parsed = urlsplit(page.url)
        linkedin_page = (parsed.scheme == "https" and parsed.hostname == "www.linkedin.com"
                         and parsed.port in (None, 443))
        local_fixture = (self.allow_local_fixture and parsed.scheme == "http"
                         and parsed.hostname == "127.0.0.1" and parsed.port is not None)
        if not (linkedin_page or local_fixture):
            raise CdpConfigurationError("LinkedIn discovery requires an explicitly selected public LinkedIn page")
        is_linkedin_detail = bool(linkedin_page and _JOB_PATH.fullmatch(parsed.path))
        is_local_detail_fixture = bool(local_fixture and re.fullmatch(r"/job-view/\d+/?", parsed.path))
        if is_linkedin_detail or is_local_detail_fixture:
            cards = adapter.read_dom_cards(
                "body", field_selectors=self.DETAIL_FIELD_SELECTORS,
                link_selector="a[href*='/jobs/view/']", max_cards=1, max_text_chars=2_500,
            )
            if cards and cards[0].href is None and is_linkedin_detail:
                cards = (DomCardSnapshot(parsed.path.rstrip("/").rsplit("/", 1)[-1], page.url, cards[0].fields),)
        else:
            cards = adapter.read_dom_cards(
                self.CARD_SELECTOR,
                field_selectors=self.FIELD_SELECTORS,
                link_selector=self.LINK_SELECTOR,
                max_cards=30,
                max_text_chars=2_500,
            )
        return self.normalize_cards(cards, captured_at=datetime.now(timezone.utc))

    def normalize_cards(
        self,
        cards: tuple[DomCardSnapshot, ...],
        *,
        captured_at: datetime,
    ) -> tuple[DiscoveredJob, ...]:
        if type(cards) is not tuple or len(cards) > 100 or type(captured_at) is not datetime:
            raise ValueError("job cards must be a bounded immutable tuple")
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise ValueError("capture time must include a timezone")
        normalized: dict[str, DiscoveredJob] = {}
        conflicts: set[str] = set()
        for card in cards:
            if type(card) is not DomCardSnapshot:
                raise ValueError("job card has an unsupported structure")
            values: dict[str, str | None] = {}
            for name, value in card.fields:
                if name not in {field for field, _ in self.FIELD_SELECTORS} or name in values:
                    raise ValueError("job card contains unknown or duplicated fields")
                if value is not None and type(value) is not str:
                    raise ValueError("job card field has an invalid type")
                values[name] = value
            try:
                canonical_url, source_id, source = _canonical_job_url(card.href)
            except ValueError:
                # A single malformed/non-job card is excluded; no URL is
                # normalized into an accepted source record.
                continue
            if source_id in conflicts:
                continue
            if card.stable_id is not None and card.stable_id.isdigit() and card.stable_id != source_id:
                continue
            title = _clean(values.get("title"))
            if not title:
                continue
            company = _clean(values.get("company"))
            location = _clean(values.get("location"))
            raw_mode = _clean(values.get("work_mode"))
            mode, mode_state = _normalize_work_mode(raw_mode)
            description = _clean(values.get("description"), limit=8_000)
            published_at, published_state = _normalize_date(values.get("published_at"))
            status_text = _clean(values.get("status")) or ""
            availability = "expired" if _is_explicitly_expired(status_text) else "listed"
            confidence = FieldConfidence(
                title="observed", company="observed" if company else "missing",
                location="observed" if location else "missing", work_mode=mode_state,
                description="observed" if description else "missing", published_at=published_state,
            )
            payload = {"title": title, "company": company, "location": location,
                       "work_mode": mode, "description": description,
                       "published_at": published_at, "availability": availability,
                       "url": canonical_url}
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                               separators=(",", ":")).encode("utf-8")).hexdigest()
            selector_version = {"gupy": GUPY_SELECTORS_VERSION, "catho": CATHO_SELECTORS_VERSION,
                                "remotive": REMOTIVE_SELECTORS_VERSION}.get(source, LINKEDIN_SELECTORS_VERSION)
            evidence = JobEvidence(canonical_url, selector_version, digest,
                                   captured_at.astimezone(timezone.utc).isoformat())
            job = DiscoveredJob(
                source=source, stable_key=f"{source}:{source_id}", source_job_id=source_id,
                url=canonical_url, title=title, company=company, location=location,
                work_mode=mode, description=description, published_at=published_at,
                availability=availability,
                confidence=confidence, evidence=evidence,
            )
            previous = normalized.get(source_id)
            if previous is not None:
                previous_data = (previous.url, previous.title, previous.company, previous.location,
                                 previous.work_mode, previous.description, previous.published_at,
                                 previous.availability)
                current_data = (job.url, job.title, job.company, job.location, job.work_mode,
                                job.description, job.published_at, job.availability)
                if previous_data != current_data:
                    normalized.pop(source_id, None)
                    conflicts.add(source_id)
                continue
            normalized[source_id] = job
        return tuple(normalized[key] for key in sorted(normalized))


class DiscoveredJobStore:
    """Explicit-path SQLite catalog, separate from M1 and synthetic submissions."""

    def __init__(self, database_path: str | os.PathLike[str]) -> None:
        raw = Path(database_path)
        if not raw.is_absolute() or raw.name != "edgebot-jobs.sqlite3":
            raise ValueError("an absolute, explicitly selected edgebot-jobs.sqlite3 path is required")
        _reject_reparse_components(raw.parent)
        if not raw.parent.is_dir():
            raise ValueError("job catalog parent directory must already exist")
        if raw.exists() and (raw.is_symlink() or not stat.S_ISREG(os.lstat(raw).st_mode)):
            raise ValueError("job catalog must be a regular non-reparse file")
        path = raw.resolve(strict=False)
        _reject_reparse_components(path.parent)
        if path.exists() and (path.is_symlink() or not stat.S_ISREG(os.lstat(path).st_mode)):
            raise ValueError("job catalog must be a regular non-reparse file")
        self.path = path
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(path, timeout=5.0, isolation_level=None,
                                           check_same_thread=False)
        try:
            self._initialize_schema()
        except BaseException:
            self._connection.close()
            raise

    def _initialize_schema(self) -> None:
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._connection.execute("""CREATE TABLE IF NOT EXISTS app_config (
            config_key TEXT PRIMARY KEY,
            config_json TEXT NOT NULL
        )""")
        self._connection.execute("""CREATE TABLE IF NOT EXISTS discovery_runs (
            run_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('completed','failed')),
            found_count INTEGER NOT NULL CHECK(found_count >= 0),
            error_type TEXT
        )""")
        self._connection.execute("""CREATE TABLE IF NOT EXISTS discovered_jobs (
            stable_key TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            source_job_id TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT,
            location TEXT,
            work_mode TEXT,
            description TEXT,
            published_at TEXT,
            availability TEXT NOT NULL CHECK(availability IN ('listed','expired')),
            confidence_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            match_score INTEGER NOT NULL CHECK(match_score BETWEEN 0 AND 100),
            match_eligible INTEGER NOT NULL CHECK(match_eligible IN (0,1)),
            match_reason TEXT
        )""")

    def upsert(self, job: DiscoveredJob, match: JobMatch) -> bool:
        if type(job) is not DiscoveredJob or type(match) is not JobMatch or job.stable_key != match.stable_key:
            raise ValueError("job and match identity must agree")
        if not 0 <= match.score <= 100 or type(match.eligible) is not bool:
            raise ValueError("match result is invalid")
        values = (job.stable_key, job.source, job.source_job_id, job.url, job.title,
                  job.company, job.location, job.work_mode, job.description, job.published_at,
                  job.availability,
                  json.dumps(asdict(job.confidence), sort_keys=True),
                  json.dumps(asdict(job.evidence), sort_keys=True), match.score,
                  int(match.eligible), match.reason)
        with self._lock:
            cursor = self._connection.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                existing = cursor.execute("SELECT 1 FROM discovered_jobs WHERE stable_key=?",
                                          (job.stable_key,)).fetchone() is not None
                cursor.execute("""INSERT INTO discovered_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(stable_key) DO UPDATE SET
                    url=excluded.url, title=excluded.title,
                    company=excluded.company,
                    location=excluded.location,
                    work_mode=excluded.work_mode,
                    description=excluded.description,
                    published_at=excluded.published_at,
                    availability=CASE WHEN discovered_jobs.availability='expired' THEN 'expired' ELSE excluded.availability END,
                    confidence_json=excluded.confidence_json, evidence_json=excluded.evidence_json,
                    match_score=excluded.match_score, match_eligible=excluded.match_eligible,
                    match_reason=excluded.match_reason""", values)
                cursor.execute("COMMIT")
                return not existing
            except Exception:
                if self._connection.in_transaction:
                    cursor.execute("ROLLBACK")
                raise
            finally:
                cursor.close()

    def get(self, stable_key: str) -> tuple[DiscoveredJob, JobMatch] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM discovered_jobs WHERE stable_key=?",
                                           (stable_key,)).fetchone()
        return _row_to_job_match(row) if row else None

    def list_jobs(self) -> tuple[tuple[DiscoveredJob, JobMatch], ...]:
        with self._lock:
            rows = self._connection.execute("SELECT * FROM discovered_jobs ORDER BY stable_key").fetchall()
        return tuple(_row_to_job_match(row) for row in rows)

    def mark_unassessed(self) -> int:
        """Clear legacy/query-derived compatibility when no confirmed profile skills exist."""
        with self._lock:
            cursor = self._connection.execute(
                "UPDATE discovered_jobs SET match_score=0,match_eligible=0,"
                "match_reason='awaiting_validated_profile' "
                "WHERE match_score<>0 OR match_eligible<>0 OR match_reason IS NULL "
                "OR match_reason<>'awaiting_validated_profile'")
            return cursor.rowcount

    def get_config(self, key: str) -> dict[str, Any] | None:
        if type(key) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key):
            raise ValueError("catalog config key is invalid")
        with self._lock:
            row = self._connection.execute("SELECT config_json FROM app_config WHERE config_key=?", (key,)).fetchone()
        if row is None:
            return None
        value = json.loads(row[0], object_pairs_hook=_json_object_no_duplicates)
        if type(value) is not dict:
            raise ValueError("catalog config is malformed")
        return value

    def set_config(self, key: str, value: dict[str, Any]) -> None:
        if type(key) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key) or type(value) is not dict:
            raise ValueError("catalog config key or value is invalid")
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > 16_384:
            raise ValueError("catalog config exceeds its size limit")
        with self._lock:
            self._connection.execute("INSERT INTO app_config VALUES (?, ?) ON CONFLICT(config_key) DO UPDATE SET config_json=excluded.config_json", (key, encoded))

    def record_run(self, provider: str, started_at: str, state: str, found_count: int = 0,
                   error_type: str | None = None) -> None:
        if (type(provider) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider)
                or type(started_at) is not str or state not in {"completed", "failed"}
                or type(found_count) is not int or found_count < 0
                or (error_type is not None and (type(error_type) is not str or len(error_type) > 80))):
            raise ValueError("discovery run metadata is invalid")
        finished = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._connection.execute(
                "INSERT INTO discovery_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, provider, started_at, finished, state, found_count, error_type),
            )

    def list_runs(self, limit: int = 100) -> tuple[tuple[Any, ...], ...]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("history limit must be between 1 and 500")
        with self._lock:
            return tuple(self._connection.execute(
                "SELECT provider, started_at, finished_at, state, found_count, error_type "
                "FROM discovery_runs ORDER BY started_at DESC LIMIT ?", (limit,),
            ).fetchall())

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "DiscoveredJobStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class GupyJobProvider(LinkedInJobProvider):
    """Public Gupy listing/detail reader using the shared CDP and normalizer."""

    CARD_SELECTOR = "[data-testid='job-card'], li[data-job-id], a[href*='/jobs/']"
    LINK_SELECTOR = "a[href*='/jobs/']"
    FIELD_SELECTORS = (
        ("title", "[data-testid='job-title'], h1, h2, h3"),
        ("company", "[data-testid='company-name'], [class*='company']"),
        ("location", "[data-testid='job-location'], [class*='location']"),
        ("work_mode", "[data-testid='workplace-type'], [class*='workplace'], [class*='modality']"),
        ("description", "[data-testid='job-description'], [class*='description']"),
        ("published_at", "time[datetime], time"),
        ("status", "[data-testid='job-status'], [class*='status']"),
    )
    DETAIL_FIELD_SELECTORS = FIELD_SELECTORS
    SELECTORS_VERSION = GUPY_SELECTORS_VERSION

    def __init__(self, *, allow_local_fixture: bool = False) -> None:
        if type(allow_local_fixture) is not bool:
            raise ValueError("allow_local_fixture must be an explicit boolean")
        self.allow_local_fixture = allow_local_fixture

    def discover(self, adapter: ChromeCdpAdapter) -> tuple[DiscoveredJob, ...]:
        if type(adapter) is not ChromeCdpAdapter:
            raise TypeError("GupyJobProvider requires the existing ChromeCdpAdapter")
        page = adapter.inspect_page()
        parsed = urlsplit(page.url)
        gupy_page = parsed.scheme == "https" and parsed.hostname in {"www.gupy.io", "portal.gupy.io"} and parsed.port in (None, 443)
        local_fixture = self.allow_local_fixture and parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port is not None
        if not (gupy_page or local_fixture):
            raise CdpConfigurationError("Gupy discovery requires an explicitly selected public Gupy page")
        detail = bool(_GUPY_PATH.fullmatch(parsed.path))
        cards = adapter.read_dom_cards(
            "body" if detail else self.CARD_SELECTOR,
            field_selectors=self.DETAIL_FIELD_SELECTORS if detail else self.FIELD_SELECTORS,
            link_selector=self.LINK_SELECTOR, max_cards=1 if detail else 30, max_text_chars=2_500,
        )
        if detail and cards and cards[0].href is None:
            job_id = _GUPY_PATH.fullmatch(parsed.path).group(1)
            cards = (DomCardSnapshot(job_id, page.url, cards[0].fields),)
        return self.normalize_cards(cards, captured_at=datetime.now(timezone.utc))

    def normalize_cards(self, cards: tuple[DomCardSnapshot, ...], *, captured_at: datetime) -> tuple[DiscoveredJob, ...]:
        # The common normalizer applies field cleanup, confidence, matching identity,
        # duplicate conflict quarantine, and evidence hashing uniformly by source.
        return super().normalize_cards(cards, captured_at=captured_at)


class CathoJobProvider(LinkedInJobProvider):
    """Public Catho listing/detail reader over the existing CDP and normalizer."""

    SELECTORS_VERSION = CATHO_SELECTORS_VERSION
    CARD_SELECTOR = "[data-testid*='job'], [data-job-id], article, li[class*='job'], div[class*='job-card'], div[class*='vaga']"
    LINK_SELECTOR = "a[href*='/vagas/']"
    FIELD_SELECTORS = (
        ("title", "[data-testid*='title'], h2, h3, h1"),
        ("company", "[data-testid*='company'], [class*='company'], [class*='empresa']"),
        ("location", "[data-testid*='location'], [class*='location'], [class*='localidade'], [class*='cidade']"),
        ("work_mode", "[data-testid*='workplace'], [class*='modality'], [class*='modelo'], [class*='workplace']"),
        ("description", "[data-testid*='description'], [class*='description'], [class*='requisito'], [class*='jobDescription']"),
        ("published_at", "time[datetime], time"),
        ("status", "[data-testid*='status'], [class*='status']"),
    )
    DETAIL_FIELD_SELECTORS = FIELD_SELECTORS

    def __init__(self, *, allow_local_fixture: bool = False) -> None:
        if type(allow_local_fixture) is not bool:
            raise ValueError("allow_local_fixture must be an explicit boolean")
        self.allow_local_fixture = allow_local_fixture

    def discover(self, adapter: ChromeCdpAdapter) -> tuple[DiscoveredJob, ...]:
        if type(adapter) is not ChromeCdpAdapter:
            raise TypeError("CathoJobProvider requires the existing ChromeCdpAdapter")
        page = adapter.inspect_page()
        parsed = urlsplit(page.url)
        catho_page = parsed.scheme == "https" and parsed.hostname == "www.catho.com.br" and parsed.port in (None, 443)
        local_fixture = self.allow_local_fixture and parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port is not None
        if not (catho_page or local_fixture):
            raise CdpConfigurationError("Catho discovery requires an explicitly selected public Catho page")
        is_detail = bool(re.fullmatch(r"/vagas/[^/]+/(?:\d+)?/?", parsed.path))
        cards = adapter.read_dom_cards("body" if is_detail else self.CARD_SELECTOR,
            field_selectors=self.DETAIL_FIELD_SELECTORS if is_detail else self.FIELD_SELECTORS,
            link_selector=self.LINK_SELECTOR, max_cards=1 if is_detail else 30, max_text_chars=2_500)
        if is_detail and cards and cards[0].href is None:
            match = re.search(r"/(\d+)/?$", parsed.path)
            if match:
                cards = (DomCardSnapshot(match.group(1), page.url, cards[0].fields),)
        return self.normalize_cards(cards, captured_at=datetime.now(timezone.utc))

    def normalize_cards(self, cards: tuple[DomCardSnapshot, ...], *, captured_at: datetime) -> tuple[DiscoveredJob, ...]:
        return super().normalize_cards(cards, captured_at=captured_at)


class JobDiscoveryPipeline:
    """Extract, normalize, match and durably catalog jobs; never applies."""

    def __init__(self, provider: JobProvider, store: DiscoveredJobStore) -> None:
        if not isinstance(provider, JobProvider) or type(store) is not DiscoveredJobStore:
            raise TypeError("pipeline requires a normalized job provider and explicit catalog")
        self.provider = provider
        self.store = store

    def run(
        self,
        adapter: ChromeCdpAdapter,
        candidate_skills: frozenset[str],
        policy: MatchPolicy,
        *,
        location_refs: dict[str, str] | None = None,
    ) -> DiscoveryResult:
        if type(candidate_skills) is not frozenset or type(policy) is not MatchPolicy:
            raise ValueError("matching requires immutable profile skills and the existing MatchPolicy")
        started = datetime.now(timezone.utc).isoformat()
        provider_name = type(self.provider).__name__.removesuffix("JobProvider").casefold() or "provider"
        try:
            jobs = self.provider.discover(adapter)
            matches = tuple(evaluate_match(job, candidate_skills, policy, location_refs=location_refs) for job in jobs)
            inserted = sum(self.store.upsert(job, match) for job, match in zip(jobs, matches, strict=True))
        except Exception as exc:
            self.store.record_run(provider_name, started, "failed", error_type=type(exc).__name__)
            raise
        self.store.record_run(provider_name, started, "completed", len(jobs))
        return DiscoveryResult(jobs, matches, inserted)

    def run_profile(
        self,
        adapter: ChromeCdpAdapter,
        candidate_profile: object,
        policy: MatchPolicy,
        *,
        location_refs: dict[str, str] | None = None,
    ) -> DiscoveryResult:
        """Consume an already-loaded profile object without opening M1 storage."""
        return self.run(adapter, skill_tags_from_profile(candidate_profile), policy,
                        location_refs=location_refs)


def skill_tags_from_profile(candidate_profile: object) -> frozenset[str]:
    """Read only validated `skill_ratings` keys from a caller-owned profile."""
    ratings = getattr(candidate_profile, "skill_ratings", None)
    if type(ratings) is not dict or not ratings:
        raise ValueError("loaded candidate profile must expose non-empty skill_ratings")
    skills: set[str] = set()
    for name, rating in ratings.items():
        if (type(name) is not str or not name.strip() or type(rating) is not int or not 1 <= rating <= 10):
            raise ValueError("candidate profile skill ratings are invalid")
        skills.add(name.strip())
    return frozenset(skills)


def _canonical_job_url(value: str | None) -> tuple[str, str, str]:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("job card has no bounded source URL")
    parsed = urlsplit(value)
    if parsed.hostname == "www.linkedin.com":
        match = _JOB_PATH.fullmatch(parsed.path)
        source = "linkedin"
        host = "www.linkedin.com"
    elif parsed.hostname == "www.gupy.io":
        match = _GUPY_PATH.fullmatch(parsed.path) or re.fullmatch(r"/jobs/(\d+)-[^/]+/?", parsed.path)
        source = "gupy"
        host = "www.gupy.io"
    elif parsed.hostname == "portal.gupy.io":
        match = _GUPY_PATH.fullmatch(parsed.path) or re.fullmatch(r"/jobs/(\d+)-[^/]+/?", parsed.path)
        source = "gupy"
        host = "portal.gupy.io"
    elif parsed.hostname == "www.catho.com.br":
        match = re.fullmatch(r"/vagas/(?:[^/]+/)*(\d+)(?:/[^/]*)?/?", parsed.path)
        if match is None:
            match = re.fullmatch(r"/vagas/(\d+)(?:/[^/]*)?/?", parsed.path)
        source = "catho"
        host = "www.catho.com.br"
    elif parsed.hostname == "remotive.com":
        match = _REMOTIVE_PATH.fullmatch(parsed.path)
        source = "remotive"
        host = "remotive.com"
    elif parsed.hostname == "jobs.ashbyhq.com":
        match = re.fullmatch(r"/([A-Za-z0-9][A-Za-z0-9-]{0,62})/([0-9a-fA-F-]{36})/?", parsed.path)
        source = "ashby"
        host = "jobs.ashbyhq.com"
    elif parsed.hostname == "127.0.0.1":
        match = re.fullmatch(r"/job-view/(\d+)/?", parsed.path)
        source = "linkedin"
        host = "127.0.0.1"
    else:
        raise ValueError("job URL is outside supported public job origins")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("job URL has an invalid port") from exc
    allowed_scheme = parsed.scheme == "http" and host == "127.0.0.1" and port is not None
    allowed_scheme = allowed_scheme or (parsed.scheme == "https" and port in (None, 443))
    if (not allowed_scheme
            or parsed.username or parsed.password or not match or parsed.fragment):
        raise ValueError("job URL is outside a supported canonical public job path")
    if len(parsed.query) > 2048 or any(
        key.casefold() in {"token", "access_token", "auth", "session", "password", "passwd", "secret", "cookie", "code", "otp", "mfa"}
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ):
        raise ValueError("job URL contains an unsafe query parameter")
    source_id = match.group(1)
    if host == "www.linkedin.com":
        canonical = f"{LINKEDIN_ORIGIN}/jobs/view/{source_id}"
    elif host in {"www.gupy.io", "portal.gupy.io"}:
        canonical = f"https://{host}/jobs/{source_id}"
    elif host == "www.catho.com.br":
        canonical = f"https://{host}/vagas/{source_id}"
    elif host == "remotive.com":
        canonical = urlunsplit(("https", host, parsed.path.rstrip("/"), "", ""))
    elif host == "jobs.ashbyhq.com":
        board, source_id = match.groups()
        if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}", source_id):
            raise ValueError("Ashby job identifier is invalid")
        source_id = source_id.lower()
        canonical = f"https://{host}/{board}/{source_id}"
    else:
        canonical = f"http://127.0.0.1:{port}/job-view/{source_id}"
    return canonical, source_id, source


def _clean(value: Any, *, limit: int = 8_000) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    text = _PERSONAL_DATA.sub("[redacted]", text)
    text = text[:limit].strip()
    return text or None


def _normalize_work_mode(value: str | None) -> tuple[str | None, str]:
    if not value:
        return None, "missing"
    found = [mode for mode, pattern in _WORK_TERMS.items() if pattern.search(value)]
    if len(found) == 1:
        return found[0], "observed"
    return None, "ambiguous" if found else "missing"


def _normalize_date(value: Any) -> tuple[str | None, str]:
    if not isinstance(value, str) or len(value) > 80:
        return None, "missing"
    text = value.strip()
    if not text:
        return None, "missing"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "ambiguous"
    if parsed.tzinfo is None:
        return None, "ambiguous"
    return parsed.astimezone(timezone.utc).isoformat(), "observed"


def _is_explicitly_expired(value: str) -> bool:
    return bool(re.search(
        r"\b(no longer accepting applications|job no longer available|position closed|vaga encerrada|não aceita mais candidaturas|nao aceita mais candidaturas)\b",
        value, re.I,
    ))


def evaluate_match(
    job: DiscoveredJob,
    candidate_skills: frozenset[str],
    policy: MatchPolicy,
    *,
    location_refs: dict[str, str] | None = None,
) -> JobMatch:
    """Apply the existing overlap score plus fail-closed location/mode gates."""
    if type(job) is not DiscoveredJob or type(candidate_skills) is not frozenset or type(policy) is not MatchPolicy:
        raise ValueError("matching requires a normalized job, immutable skills and MatchPolicy")
    if any(type(skill) is not str or not skill.strip() for skill in candidate_skills):
        raise ValueError("candidate skill values must be meaningful text")
    location_refs = location_refs or {}
    searchable = f" {job.title} {job.description or ''} ".casefold()
    observed_skills = frozenset(
        skill.casefold() for skill in policy.required_skills
        if re.search(r"(?<![\w])" + re.escape(skill.casefold()) + r"(?![\w])", searchable)
    )
    normalized_candidate_skills = frozenset(skill.casefold() for skill in candidate_skills)
    score = score_skill_overlap(normalized_candidate_skills & observed_skills, frozenset(
        skill.casefold() for skill in policy.required_skills
    ))
    if job.work_mode is None or job.work_mode not in policy.allowed_work_modes:
        return JobMatch(job.stable_key, score, False, "work_mode_unknown_or_disallowed")
    normalized_location = (job.location or "").casefold()
    mapped_location = location_refs.get(normalized_location)
    if mapped_location is None and normalized_location in policy.allowed_locations:
        mapped_location = normalized_location
    if not mapped_location or mapped_location not in policy.allowed_locations:
        return JobMatch(job.stable_key, score, False, "location_unknown_or_disallowed")
    if policy.salary_floor is not None:
        return JobMatch(job.stable_key, score, False, "salary_not_observed")
    if job.availability == "expired":
        return JobMatch(job.stable_key, score, False, "job_explicitly_expired")
    eligible = score >= policy.minimum_score
    return JobMatch(job.stable_key, score, eligible,
                    "match_threshold_met" if eligible else "match_below_threshold")


def _row_to_job_match(row: tuple[Any, ...]) -> tuple[DiscoveredJob, JobMatch]:
    (key, source, source_id, url, title, company, location, work_mode, description,
     published_at, availability, confidence_json, evidence_json, score, eligible, reason) = row
    if type(score) is not int or type(eligible) is not int or eligible not in (0, 1):
        raise ValueError("persisted match score or eligibility is malformed")
    confidence_data = json.loads(confidence_json, object_pairs_hook=_json_object_no_duplicates)
    evidence_data = json.loads(evidence_json, object_pairs_hook=_json_object_no_duplicates)
    if type(confidence_data) is not dict or type(evidence_data) is not dict:
        raise ValueError("persisted evidence metadata is malformed")
    confidence = FieldConfidence(**confidence_data)
    evidence = JobEvidence(**evidence_data)
    job = DiscoveredJob(source, key, source_id, url, title, company, location, work_mode,
                        description, published_at, availability, confidence, evidence)
    return job, JobMatch(key, score, bool(eligible), reason)


def _reject_reparse_components(path: Path) -> None:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_flag:
            raise ValueError("job catalog path cannot contain symlinks or reparse points")


def _json_object_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("persisted job metadata contains duplicate keys")
        result[key] = value
    return result
