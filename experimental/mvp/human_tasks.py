"""Durable, secret-free human checkpoints in the existing jobs SQLite catalog."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone


STATES = frozenset({"RUNNING", "WAITING_FOR_HUMAN", "VERIFYING_SESSION", "RESUMING",
                    "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"})
REQUESTS = frozenset({"login", "confirmation_code", "mfa", "operation_approval",
                      "document_review", "unexpected_question"})
OPERATIONS = frozenset({"job_discovery", "application_preparation"})
GUI_OPERATIONS = frozenset({"gui_interaction"})
_SECRET_KEY = re.compile(r"password|passwd|cookie|secret|token|credential|auth|code|otp|mfa", re.I)
_TERMINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED", "EXPIRED"})


def _safe_context(value, depth: int = 0):
    if depth > 5:
        raise ValueError("checkpoint context is too deeply nested")
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str:
        if len(value) > 1000:
            raise ValueError("checkpoint text exceeds 1000 characters")
        return value
    if type(value) is list:
        if len(value) > 50:
            raise ValueError("checkpoint list is too large")
        return [_safe_context(item, depth + 1) for item in value]
    if type(value) is dict:
        if len(value) > 50:
            raise ValueError("checkpoint object is too large")
        result = {}
        for key, item in value.items():
            if type(key) is not str or len(key) > 80 or _SECRET_KEY.search(key) and key not in {"authorization_verified"}:
                raise ValueError("checkpoint contains a prohibited secret field")
            result[key] = _safe_context(item, depth + 1)
        return result
    raise ValueError("checkpoint must contain JSON-safe values")


class HumanTaskStore:
    """Keep resumable task state beside jobs, with optimistic state transitions."""

    def __init__(self, catalog_path: str | Path):
        self.path = Path(catalog_path)
        self.db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("""CREATE TABLE IF NOT EXISTS human_tasks (
            task_id TEXT PRIMARY KEY, request_type TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('RUNNING','WAITING_FOR_HUMAN','VERIFYING_SESSION','RESUMING','COMPLETED','FAILED','CANCELLED','EXPIRED')),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            message TEXT NOT NULL, checkpoint_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
            execution_id TEXT, source TEXT, job_id TEXT, profile_revision TEXT, result_json TEXT)""")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(human_tasks)")}
        for name in ("execution_id", "source", "job_id", "profile_revision", "result_json"):
            if name not in columns:
                self.db.execute(f"ALTER TABLE human_tasks ADD COLUMN {name} TEXT")
        self.db.execute("""CREATE TABLE IF NOT EXISTS human_task_audit (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
            event TEXT NOT NULL, occurred_at TEXT NOT NULL, metadata_json TEXT NOT NULL)""")

    def create(self, request_type: str, *, message: str = "", checkpoint: dict | None = None,
               ttl_hours: int = 24, execution_id: str | None = None, source: str | None = None,
               job_id: str | None = None, profile_revision: str | None = None) -> dict:
        if request_type not in REQUESTS or type(message) is not str or len(message) > 500:
            raise ValueError("invalid human request")
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= 168:
            raise ValueError("task expiry must be between 1 and 168 hours")
        safe = _safe_context(checkpoint or {})
        if type(safe) is not dict:
            raise ValueError("checkpoint must be an object")
        now = datetime.now(timezone.utc)
        task_id = uuid.uuid4().hex
        row = (task_id, request_type, "WAITING_FOR_HUMAN", now.isoformat(), now.isoformat(),
               (now + timedelta(hours=ttl_hours)).isoformat(), message.strip(),
               json.dumps(safe, ensure_ascii=False, sort_keys=True), 0)
        execution_id = execution_id or uuid.uuid4().hex
        for value, name in ((execution_id, "execution_id"), (source, "source"), (job_id, "job_id"),
                            (profile_revision, "profile_revision")):
            if value is not None and (type(value) is not str or len(value) > 200):
                raise ValueError(f"invalid {name}")
        if self.db.execute("SELECT 1 FROM human_tasks WHERE execution_id=?", (execution_id,)).fetchone():
            raise ValueError("execution identity already exists")
        self.db.execute("INSERT INTO human_tasks (task_id,request_type,state,created_at,updated_at,expires_at,message,checkpoint_json,revision,execution_id,source,job_id,profile_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (*row, execution_id, source, job_id, profile_revision))
        self.record_event(task_id, "task_created", {"request_type": request_type, "source": source})
        return self.get(task_id)

    def start_operation(self, request_type: str, *, message: str, checkpoint: dict,
                        execution_id: str, source: str, job_id: str | None = None,
                        profile_revision: str | None = None, ttl_hours: int = 24) -> dict:
        """Persist a real local discovery/preparation operation as RUNNING."""
        if request_type not in OPERATIONS | GUI_OPERATIONS or type(message) is not str or len(message) > 500:
            raise ValueError("invalid operation checkpoint")
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= 168:
            raise ValueError("task expiry must be between 1 and 168 hours")
        safe = _safe_context(checkpoint)
        if type(safe) is not dict:
            raise ValueError("checkpoint must contain an object")
        for value, name in ((execution_id, "execution_id"), (source, "source"), (job_id, "job_id"),
                            (profile_revision, "profile_revision")):
            if value is not None and (type(value) is not str or len(value) > 200):
                raise ValueError(f"invalid {name}")
        now = datetime.now(timezone.utc)
        task_id = uuid.uuid4().hex
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # This is a cross-process SQLite lease: the web UI and stdio MCP server
            # must not launch overlapping discovery operations against the same catalog.
            if request_type == "job_discovery" and source in {"remotive", "ashby"} and self.db.execute(
                    "SELECT 1 FROM human_tasks WHERE request_type='job_discovery' AND source IN ('remotive','ashby') "
                    "AND state='RUNNING' LIMIT 1").fetchone():
                raise RuntimeError("a public discovery operation is already running")
            self.db.execute("""INSERT INTO human_tasks
                (task_id,request_type,state,created_at,updated_at,expires_at,message,checkpoint_json,
                 revision,execution_id,source,job_id,profile_revision)
                VALUES (?,?, 'RUNNING', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)""",
                (task_id, request_type, now.isoformat(), now.isoformat(),
                 (now + timedelta(hours=ttl_hours)).isoformat(), message.strip(),
                 json.dumps(safe, ensure_ascii=False, sort_keys=True), execution_id, source, job_id,
                 profile_revision))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self.record_event(task_id, "operation_started", {"request_type": request_type, "source": source})
        return self.get(task_id)

    def update_operation_checkpoint(self, task_id: str, *, checkpoint: dict,
                                    event: str, metadata: dict | None = None) -> dict:
        """Persist a redacted GUI step before/after input; never persist the input itself."""
        safe = _safe_context(checkpoint)
        if type(safe) is not dict or type(event) is not str or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", event):
            raise ValueError("operation checkpoint update is invalid")
        encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True)
        if len(encoded) > 16_384:
            raise ValueError("operation checkpoint exceeds its size limit")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if current is None:
                raise KeyError("operation checkpoint not found")
            if current["request_type"] not in GUI_OPERATIONS or current["state"] != "RUNNING":
                raise RuntimeError("GUI operation is not active")
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE human_tasks SET checkpoint_json=?,updated_at=?,revision=revision+1 "
                            "WHERE task_id=? AND state='RUNNING' AND revision=?",
                            (encoded, now, task_id, current["revision"]))
            if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("GUI operation checkpoint changed concurrently")
            self.record_event(task_id, event, metadata or {})
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def update_review_checkpoint(self, task_id: str, *, checkpoint: dict,
                                 event: str) -> dict:
        """Persist an owner-selected decision for a pending document review."""
        safe = _safe_context(checkpoint)
        if type(safe) is not dict or event not in {"ats_decision_selected"}:
            raise ValueError("review checkpoint update is invalid")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if (current is None or current["request_type"] != "document_review"
                    or current["checkpoint"].get("resume_action") != "approve-ats-document"
                    or current["state"] not in {"WAITING_FOR_HUMAN", "RESUMING"}):
                raise RuntimeError("document review is not active")
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE human_tasks SET checkpoint_json=?,updated_at=?,revision=revision+1 "
                            "WHERE task_id=? AND revision=?",
                            (json.dumps(safe, ensure_ascii=False, sort_keys=True), now, task_id, current["revision"]))
            if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("document review changed concurrently")
            self.record_event(task_id, event, {"decision": safe.get("decision")})
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def update_auth_checkpoint(self, task_id: str, *, checkpoint: dict,
                               event: str = "remote_auth_started") -> dict:
        """Persist non-secret remote-auth endpoint metadata on a waiting login task."""
        safe = _safe_context(checkpoint)
        if type(safe) is not dict or event not in {"remote_auth_started", "remote_auth_closed"}:
            raise ValueError("remote auth checkpoint update is invalid")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if current is None or current["request_type"] not in {"login", "confirmation_code", "mfa"}:
                raise RuntimeError("task is not a human authentication checkpoint")
            allowed_states = {"WAITING_FOR_HUMAN", "VERIFYING_SESSION", "RESUMING"}
            if event == "remote_auth_closed":
                allowed_states.update({"COMPLETED", "CANCELLED", "EXPIRED", "FAILED"})
            if current["state"] not in allowed_states:
                raise RuntimeError("authentication checkpoint is not active")
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE human_tasks SET checkpoint_json=?,updated_at=?,revision=revision+1 WHERE task_id=? AND revision=?",
                (json.dumps(safe, ensure_ascii=False, sort_keys=True), now, task_id, current["revision"]))
            if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("authentication checkpoint changed concurrently")
            self.record_event(task_id, event, {"remote_access": bool(safe.get("remote_access_address"))})
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def finish_operation(self, task_id: str, *, result: dict, error_type: str | None = None) -> dict:
        """Finish a durable operation once; callers may retry after a crash safely."""
        safe = _safe_context(result)
        if type(safe) is not dict or (error_type is not None and
                                       (type(error_type) is not str or len(error_type) > 80)):
            raise ValueError("operation result is invalid")
        target = "FAILED" if error_type else "COMPLETED"
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if current is None:
                raise KeyError("operation checkpoint not found")
            if current["state"] in {"COMPLETED", "FAILED"}:
                self.db.execute("COMMIT")
                return current
            if current["state"] != "RUNNING":
                raise RuntimeError("operation is not running")
            encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True)
            now = datetime.now(timezone.utc).isoformat()
            message = "Operação concluída." if not error_type else f"Operação interrompida ({error_type})."
            self.db.execute("UPDATE human_tasks SET state=?,updated_at=?,message=?,result_json=?,revision=revision+1 "
                            "WHERE task_id=? AND state='RUNNING' AND revision=?",
                            (target, now, message, encoded, task_id, current["revision"]))
            if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("operation checkpoint changed during completion")
            self.record_event(task_id, "operation_finished", {"state": target, "error_type": error_type})
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def list(self, *, include_terminal: bool = True) -> list[dict]:
        rows = self.db.execute("SELECT task_id,request_type,state,created_at,updated_at,expires_at,message,checkpoint_json,revision,execution_id,source,job_id,profile_revision,result_json FROM human_tasks ORDER BY created_at DESC").fetchall()
        results = [self._unpack(row) for row in rows]
        now = datetime.now(timezone.utc)
        for item in results:
            if item["state"] not in _TERMINAL and datetime.fromisoformat(item["expires_at"]) <= now:
                self.transition(item["task_id"], "EXPIRED", expected_revision=item["revision"],
                                message="Solicitação expirada.")
        results = [self.get(item["task_id"]) for item in results]
        return results if include_terminal else [item for item in results if item["state"] not in _TERMINAL]

    def get(self, task_id: str) -> dict | None:
        row = self.db.execute("SELECT task_id,request_type,state,created_at,updated_at,expires_at,message,checkpoint_json,revision,execution_id,source,job_id,profile_revision,result_json FROM human_tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._unpack(row) if row else None

    def transition(self, task_id: str, target: str, *, expected_revision: int | None = None,
                   message: str = "") -> dict:
        allowed = {
            "WAITING_FOR_HUMAN": {"VERIFYING_SESSION", "RESUMING", "CANCELLED", "FAILED", "EXPIRED"},
            "VERIFYING_SESSION": {"RESUMING", "WAITING_FOR_HUMAN", "CANCELLED", "FAILED", "EXPIRED"},
            "RESUMING": {"RUNNING", "COMPLETED", "WAITING_FOR_HUMAN", "FAILED", "CANCELLED", "EXPIRED"},
            "RUNNING": {"WAITING_FOR_HUMAN", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"},
        }
        if target not in STATES or type(message) is not str or len(message) > 500:
            raise ValueError("invalid task transition")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if current is None:
                raise KeyError("human task not found")
            if current["state"] == target:
                self.db.execute("COMMIT")
                return current
            if expected_revision is not None and current["revision"] != expected_revision:
                raise RuntimeError("task changed; refresh before retrying")
            if target != "EXPIRED" and datetime.fromisoformat(current["expires_at"]) <= datetime.now(timezone.utc):
                now = datetime.now(timezone.utc).isoformat()
                self.db.execute("UPDATE human_tasks SET state='EXPIRED',updated_at=?,message='Solicitação expirada.',revision=revision+1 WHERE task_id=?",
                                (now, task_id))
                self.db.execute("COMMIT")
                return self.get(task_id)
            if target not in allowed.get(current["state"], set()):
                raise ValueError(f"transition {current['state']} -> {target} is not allowed")
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE human_tasks SET state=?,updated_at=?,message=?,revision=revision+1 WHERE task_id=?",
                            (target, now, message.strip(), task_id))
            self.record_event(task_id, "state_changed", {"from": current["state"], "to": target})
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    @staticmethod
    def _unpack(row) -> dict:
        return {"task_id": row[0], "request_type": row[1], "state": row[2], "created_at": row[3],
                "updated_at": row[4], "expires_at": row[5], "message": row[6],
                "checkpoint": json.loads(row[7]), "revision": row[8], "execution_id": row[9],
                "source": row[10], "job_id": row[11], "profile_revision": row[12],
                "result": json.loads(row[13]) if row[13] else None}

    def complete_execution(self, task_id: str, *, expected_revision: int, result: dict) -> dict:
        """Commit a synthetic, idempotent resume result exactly once."""
        safe = _safe_context(result)
        if type(safe) is not dict:
            raise ValueError("execution result must be an object")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.get(task_id)
            if current is None:
                raise KeyError("human task not found")
            if current["state"] == "COMPLETED":
                self.db.execute("COMMIT")
                return current
            if datetime.fromisoformat(current["expires_at"]) <= datetime.now(timezone.utc):
                now = datetime.now(timezone.utc).isoformat()
                self.db.execute("UPDATE human_tasks SET state='EXPIRED',updated_at=?,message='Solicitação expirada.',revision=revision+1 WHERE task_id=?",
                                (now, task_id))
                self.db.execute("COMMIT")
                return self.get(task_id)
            if current["state"] != "RESUMING" or current["revision"] != expected_revision:
                raise RuntimeError("task changed or is not resumable")
            encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True)
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE human_tasks SET state='COMPLETED',updated_at=?,message=?,result_json=?,revision=revision+1 WHERE task_id=? AND state='RESUMING' AND revision=?",
                            (now, "Execução sintética retomada e concluída.", encoded, task_id, expected_revision))
            if self.db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("task changed during completion")
            self.db.execute("COMMIT")
            return self.get(task_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def close(self):
        self.db.close()

    def record_event(self, task_id: str, event: str, metadata: dict | None = None) -> None:
        if type(event) is not str or len(event) > 80:
            raise ValueError("invalid audit event")
        safe = _safe_context(metadata or {})
        encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True)
        self.db.execute("INSERT INTO human_task_audit(task_id,event,occurred_at,metadata_json) VALUES(?,?,?,?)",
                        (task_id, event, datetime.now(timezone.utc).isoformat(), encoded))

    def audit(self, task_id: str) -> list[dict]:
        rows = self.db.execute("SELECT event,occurred_at,metadata_json FROM human_task_audit WHERE task_id=? ORDER BY event_id", (task_id,)).fetchall()
        return [{"event": row[0], "occurred_at": row[1], "metadata": json.loads(row[2])} for row in rows]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
