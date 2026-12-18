"""Persistent confirmed answers and checkpointed assisted applications."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApplicationAssistStore:
    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS confirmed_answers (
            answer_id TEXT PRIMARY KEY, question TEXT NOT NULL, category TEXT NOT NULL,
            answer TEXT NOT NULL, evidence TEXT NOT NULL, confirmed_at TEXT NOT NULL,
            contexts_json TEXT NOT NULL, profile_revision TEXT, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS assisted_applications (
            run_id TEXT PRIMARY KEY, stable_key TEXT NOT NULL, status TEXT NOT NULL,
            document_digest TEXT NOT NULL, profile_revision TEXT NOT NULL,
            page_url TEXT, checkpoint_json TEXT NOT NULL, authorization_digest TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, result_json TEXT);
        CREATE INDEX IF NOT EXISTS assisted_applications_job ON assisted_applications(stable_key,created_at);
        """)
        self.db.commit()

    def confirm_answer(self, question: str, category: str, answer: str, evidence: str,
                       contexts: list[str], profile_revision: str | None = None) -> dict:
        fields = (question, category, answer, evidence)
        limits = (500, 80, 4000, 1000)
        if any(type(v) is not str or not v.strip() or len(v) > n for v, n in zip(fields, limits)):
            raise ValueError("pergunta, categoria, resposta e evidência são obrigatórias")
        if type(contexts) is not list or len(contexts) > 30 or any(type(x) is not str or not x.strip() or len(x) > 120 for x in contexts):
            raise ValueError("contextos inválidos")
        answer_id = uuid.uuid4().hex
        stamp = _now()
        with self.db:
            self.db.execute("INSERT INTO confirmed_answers VALUES (?,?,?,?,?,?,?,?,1)",
                (answer_id, question.strip(), category.strip(), answer.strip(), evidence.strip(), stamp,
                 json.dumps(sorted(set(x.strip() for x in contexts)), ensure_ascii=False), profile_revision))
        return self.get_answer(answer_id)

    def get_answer(self, answer_id: str) -> dict | None:
        row = self.db.execute("SELECT answer_id,question,category,answer,evidence,confirmed_at,contexts_json,profile_revision FROM confirmed_answers WHERE answer_id=? AND active=1", (answer_id,)).fetchone()
        return self._answer(row) if row else None

    def answers(self, context: str | None = None) -> list[dict]:
        rows = self.db.execute("SELECT answer_id,question,category,answer,evidence,confirmed_at,contexts_json,profile_revision FROM confirmed_answers WHERE active=1 ORDER BY confirmed_at DESC").fetchall()
        values = [self._answer(row) for row in rows]
        return [v for v in values if context is None or context in v["contexts"]]

    @staticmethod
    def _answer(row) -> dict:
        return {"answer_id": row[0], "question": row[1], "category": row[2], "answer": row[3],
                "evidence": row[4], "confirmed_at": row[5], "contexts": json.loads(row[6]),
                "profile_revision": row[7]}

    def create_run(self, stable_key: str, document_digest: str, profile_revision: str,
                   checkpoint: dict) -> dict:
        run_id, stamp = uuid.uuid4().hex, _now()
        with self.db:
            self.db.execute("INSERT INTO assisted_applications VALUES (?,?, 'PREPARING', ?, ?, NULL, ?, NULL, ?, ?, NULL)",
                (run_id, stable_key, document_digest, profile_revision,
                 json.dumps(checkpoint, ensure_ascii=False, sort_keys=True), stamp, stamp))
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> dict | None:
        row = self.db.execute("SELECT run_id,stable_key,status,document_digest,profile_revision,page_url,checkpoint_json,authorization_digest,created_at,updated_at,result_json FROM assisted_applications WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        return {"run_id": row[0], "stable_key": row[1], "status": row[2], "document_digest": row[3],
                "profile_revision": row[4], "page_url": row[5], "checkpoint": json.loads(row[6]),
                "authorization_digest": row[7], "created_at": row[8], "updated_at": row[9],
                "result": json.loads(row[10]) if row[10] else None}

    def checkpoint(self, run_id: str, *, status: str, page_url: str | None, checkpoint: dict) -> dict:
        current = self.get_run(run_id)
        if not current:
            raise KeyError("application run not found")
        if current["status"] in {"SUBMITTED", "OUTCOME_UNKNOWN", "CANCELLED"}:
            raise RuntimeError("application run is terminal")
        with self.db:
            self.db.execute("UPDATE assisted_applications SET status=?,page_url=?,checkpoint_json=?,updated_at=? WHERE run_id=?",
                (status, page_url, json.dumps(checkpoint, ensure_ascii=False, sort_keys=True), _now(), run_id))
        return self.get_run(run_id)

    @staticmethod
    def review_digest(run: dict, values: dict) -> str:
        payload = {"stable_key": run["stable_key"], "document_digest": run["document_digest"],
                   "profile_revision": run["profile_revision"], "page_url": run["page_url"],
                   "answers": values}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def authorize(self, run_id: str, review_digest: str) -> dict:
        run = self.get_run(run_id)
        if not run or run["status"] not in {"READY_FOR_REVIEW", "AWAITING_SEND_AUTHORIZATION"}:
            raise ValueError("application must be prepared for final review")
        expected = self.review_digest(run, run["checkpoint"].get("filled_values", {}))
        if review_digest != expected:
            raise ValueError("review digest is stale or does not match this application")
        with self.db:
            self.db.execute("UPDATE assisted_applications SET status='SEND_AUTHORIZED',authorization_digest=?,updated_at=? WHERE run_id=?",
                (expected, _now(), run_id))
        return self.get_run(run_id)

    def record_result(self, run_id: str, status: str, result: dict) -> dict:
        if status not in {"SUBMITTED", "OUTCOME_UNKNOWN", "FAILED"}:
            raise ValueError("invalid application result")
        with self.db:
            self.db.execute("UPDATE assisted_applications SET status=?,result_json=?,updated_at=? WHERE run_id=?",
                (status, json.dumps(result, ensure_ascii=False, sort_keys=True), _now(), run_id))
        return self.get_run(run_id)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
