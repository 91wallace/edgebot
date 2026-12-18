"""Small opportunity workflow tables sharing the discovery catalog SQLite file."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import re
import sqlite3
from datetime import datetime, timezone

from experimental.mvp.intelligent_matching import MatchEvaluation


STATUSES = frozenset({"new", "favorite", "discarded", "preparing", "applied", "outcome_unknown"})
_KEY = re.compile(r"(?:(?:linkedin|gupy|catho|remotive):\d+|ashby:[0-9a-f-]{36})\Z")


class OpportunityStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path, timeout=5)
        try:
            self._initialize_schema()
        except BaseException:
            self.db.close()
            raise

    def _initialize_schema(self) -> None:
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""CREATE TABLE IF NOT EXISTS opportunity_state (
            stable_key TEXT PRIMARY KEY, status TEXT NOT NULL,
            updated_at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '')""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS opportunity_assessments (
            stable_key TEXT PRIMARY KEY, evaluated_at TEXT NOT NULL, payload_json TEXT NOT NULL)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS application_drafts (
            stable_key TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS application_reviews (
            stable_key TEXT PRIMARY KEY, profile_revision TEXT NOT NULL, job_digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('review_required','approved','revoked')),
            requested_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0)""")
        # ATS document approval is bound to an immutable digest of the actual output,
        # separately from the older opportunity/profile review workflow.
        self.db.execute("""CREATE TABLE IF NOT EXISTS ats_document_reviews (
            stable_key TEXT PRIMARY KEY, document_digest TEXT NOT NULL,
            profile_revision TEXT NOT NULL, job_digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending_review','approved','rejected','revision_requested')),
            updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1)""")
        self.db.commit()

    def states(self) -> dict[str, dict]:
        return {key: {"status": status, "updated_at": updated, "note": note}
                for key, status, updated, note in self.db.execute(
                    "SELECT stable_key,status,updated_at,note FROM opportunity_state")}

    def set_state(self, key: str, status: str, note: str = "") -> dict:
        self._key(key)
        if status not in STATUSES or type(note) is not str or len(note) > 500:
            raise ValueError("invalid opportunity state")
        stamp = datetime.now(timezone.utc).isoformat()
        self.db.execute("INSERT INTO opportunity_state VALUES (?,?,?,?) ON CONFLICT(stable_key) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,note=excluded.note",
                        (key, status, stamp, note.strip()))
        self.db.commit()
        return {"status": status, "updated_at": stamp, "note": note.strip()}

    def save_assessment(self, key: str, value: MatchEvaluation) -> None:
        self._key(key)
        payload = asdict(value)
        with self.db:
            self.db.execute("INSERT INTO opportunity_assessments VALUES (?,?,?) ON CONFLICT(stable_key) DO UPDATE SET evaluated_at=excluded.evaluated_at,payload_json=excluded.payload_json",
                            (key, datetime.now(timezone.utc).isoformat(), json.dumps(payload, ensure_ascii=False)))

    def assessments(self) -> dict[str, dict]:
        return {key: {**json.loads(payload), "evaluated_at": stamp}
                for key, stamp, payload in self.db.execute(
                    "SELECT stable_key,evaluated_at,payload_json FROM opportunity_assessments")}

    def save_draft(self, key: str, payload: dict) -> dict:
        self._key(key)
        stamp = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("INSERT INTO application_drafts VALUES (?,?,?) ON CONFLICT(stable_key) DO UPDATE SET created_at=excluded.created_at,payload_json=excluded.payload_json",
                            (key, stamp, json.dumps(payload, ensure_ascii=False)))
        return {**payload, "created_at": stamp}

    def drafts(self) -> dict[str, dict]:
        return {key: {**json.loads(payload), "created_at": stamp}
                for key, stamp, payload in self.db.execute("SELECT stable_key,created_at,payload_json FROM application_drafts")}

    def reviews(self) -> dict[str, dict]:
        return {key: {"profile_revision": profile_revision, "job_digest": job_digest, "status": status,
                      "requested_at": requested_at, "updated_at": updated_at, "version": version}
                for key, profile_revision, job_digest, status, requested_at, updated_at, version in self.db.execute(
                    "SELECT stable_key,profile_revision,job_digest,status,requested_at,updated_at,version FROM application_reviews")}

    def request_review(self, key: str, profile_revision: str, job_digest: str) -> dict:
        self._key(key)
        if type(profile_revision) is not str or not re.fullmatch(r"[0-9a-f]{24}", profile_revision):
            raise ValueError("profile revision is invalid")
        if type(job_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", job_digest):
            raise ValueError("job evidence digest is invalid")
        current = self.reviews().get(key)
        if (current and current["profile_revision"] == profile_revision and current["job_digest"] == job_digest
                and current["status"] in {"review_required", "approved"}):
            return current
        stamp = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("""INSERT INTO application_reviews VALUES (?,?,?, 'review_required', ?, ?, 0)
                ON CONFLICT(stable_key) DO UPDATE SET profile_revision=excluded.profile_revision,
                job_digest=excluded.job_digest,
                status='review_required',requested_at=excluded.requested_at,updated_at=excluded.updated_at,
                version=application_reviews.version+1""", (key, profile_revision, job_digest, stamp, stamp))
        return self.reviews()[key]

    def decide_review(self, key: str, action: str, *, expected_version: int) -> dict:
        self._key(key)
        if action not in {"approve", "revoke"} or type(expected_version) is not int or expected_version < 0:
            raise ValueError("invalid application review decision")
        expected_status, target = ("review_required", "approved") if action == "approve" else ("approved", "revoked")
        stamp = datetime.now(timezone.utc).isoformat()
        with self.db:
            cursor = self.db.execute("UPDATE application_reviews SET status=?,updated_at=?,version=version+1 "
                                     "WHERE stable_key=? AND status=? AND version=?",
                                     (target, stamp, key, expected_status, expected_version))
            if cursor.rowcount != 1:
                current = self.reviews().get(key)
                if current is None:
                    raise KeyError("application review not found")
                if current["version"] != expected_version:
                    raise RuntimeError("application review changed; refresh before retrying")
                raise ValueError(f"review cannot be {action}d from state {current['status']}")
        return self.reviews()[key]

    def request_ats_review(self, key: str, *, document_digest: str,
                           profile_revision: str, job_digest: str) -> dict:
        self._key(key)
        if (type(document_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", document_digest)
                or type(profile_revision) is not str or not re.fullmatch(r"[0-9a-f]{24}", profile_revision)
                or type(job_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", job_digest)):
            raise ValueError("ATS review identity is invalid")
        row = self.db.execute("SELECT document_digest,profile_revision,job_digest,status,updated_at,version "
                              "FROM ats_document_reviews WHERE stable_key=?", (key,)).fetchone()
        if row and row[:3] == (document_digest, profile_revision, job_digest):
            return self._ats_review(row)
        stamp = datetime.now(timezone.utc).isoformat()
        with self.db:
            self.db.execute("""INSERT INTO ats_document_reviews VALUES (?,?,?,?, 'pending_review', ?, 1)
                ON CONFLICT(stable_key) DO UPDATE SET document_digest=excluded.document_digest,
                profile_revision=excluded.profile_revision,job_digest=excluded.job_digest,
                status='pending_review',updated_at=excluded.updated_at,version=ats_document_reviews.version+1""",
                (key, document_digest, profile_revision, job_digest, stamp))
        return self.ats_review(key)

    def ats_review(self, key: str) -> dict | None:
        self._key(key)
        row = self.db.execute("SELECT document_digest,profile_revision,job_digest,status,updated_at,version "
                              "FROM ats_document_reviews WHERE stable_key=?", (key,)).fetchone()
        return self._ats_review(row) if row else None

    def ats_reviews(self) -> dict[str, dict]:
        return {key: self._ats_review((digest, profile_revision, job_digest, status, updated_at, version))
                for key, digest, profile_revision, job_digest, status, updated_at, version
                in self.db.execute("SELECT stable_key,document_digest,profile_revision,job_digest,status,updated_at,version FROM ats_document_reviews")}

    def ats_reviews(self) -> dict[str, dict]:
        return {key: self._ats_review((digest, profile_revision, job_digest, status, updated_at, version))
                for key, digest, profile_revision, job_digest, status, updated_at, version
                in self.db.execute("SELECT stable_key,document_digest,profile_revision,job_digest,status,updated_at,version FROM ats_document_reviews")}

    @staticmethod
    def _ats_review(row) -> dict:
        return {"document_digest": row[0], "profile_revision": row[1], "job_digest": row[2],
                "status": row[3], "updated_at": row[4], "version": row[5]}

    def decide_ats_review(self, key: str, *, document_digest: str, action: str,
                           expected_version: int) -> dict:
        self._key(key)
        if action not in {"approve", "reject", "request_revision"}:
            raise ValueError("unsupported ATS review decision")
        if type(document_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", document_digest):
            raise ValueError("document version is invalid")
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("review version is invalid")
        target = {"approve": "approved", "reject": "rejected",
                  "request_revision": "revision_requested"}[action]
        stamp = datetime.now(timezone.utc).isoformat()
        with self.db:
            cursor = self.db.execute("""UPDATE ats_document_reviews SET status=?,updated_at=?,version=version+1
                WHERE stable_key=? AND document_digest=? AND status='pending_review' AND version=?""",
                (target, stamp, key, document_digest, expected_version))
            if cursor.rowcount != 1:
                current = self.ats_review(key)
                raise RuntimeError("ATS version changed or is no longer pending review" if current else
                                   "ATS review not found")
        return self.ats_review(key)

    @staticmethod
    def _key(key: str) -> None:
        if type(key) is not str or not _KEY.fullmatch(key):
            raise ValueError("invalid opportunity key")

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
