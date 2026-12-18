"""Durable OAuth/device-flow boundary with a local synthetic provider for tests."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone


FLOW_TYPES = frozenset({"oauth", "device"})
FLOW_STATES = frozenset({"PENDING", "AUTHORIZED", "DENIED", "EXPIRED", "REVOKED"})


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class HumanAuthorizationStore:
    """Store only digests of OAuth state, device code and synthetic provider code."""

    def __init__(self, db: sqlite3.Connection, *, clock=time.time):
        self.db, self.clock = db, clock
        self._synthetic_states: dict[str, str] = {}
        self.db.execute("""CREATE TABLE IF NOT EXISTS authorization_flows (
            flow_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, flow_type TEXT NOT NULL,
            status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
            state_hash TEXT, state_value TEXT, user_code TEXT, provider_code_hash TEXT,
            issuer TEXT, subject TEXT, revision INTEGER NOT NULL DEFAULT 0)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS authorization_audit (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, flow_id TEXT NOT NULL,
            task_id TEXT NOT NULL, event TEXT NOT NULL, occurred REAL NOT NULL,
            metadata_json TEXT NOT NULL)""")

    def create(self, task_id: str, flow_type: str, *, ttl_seconds: int = 600) -> dict:
        if type(task_id) is not str or len(task_id) != 32 or flow_type not in FLOW_TYPES:
            raise ValueError("invalid authorization flow")
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 1800:
            raise ValueError("authorization flow expiry must be 30 to 1800 seconds")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE task_id=? AND status='PENDING' AND expires<=?", (task_id, self.clock()))
            if self.db.execute("SELECT 1 FROM authorization_flows WHERE task_id=? AND status IN ('PENDING','AUTHORIZED')", (task_id,)).fetchone():
                raise ValueError("an active authorization flow already exists for this task")
            flow_id = uuid.uuid4().hex
            now, expires = self.clock(), self.clock() + ttl_seconds
            state = secrets.token_urlsafe(32)
            user_code = "-".join((secrets.token_hex(2).upper(), secrets.token_hex(2).upper())) if flow_type == "device" else None
            self.db.execute("INSERT INTO authorization_flows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
                            (flow_id, task_id, flow_type, "PENDING", now, expires,
                             _digest(state) if flow_type == "oauth" else None,
                             state if flow_type == "oauth" else None, user_code, None, None, None))
            self._audit(flow_id, task_id, "flow_created", {"flow_type": flow_type})
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        if flow_type == "oauth":
            self._synthetic_states[flow_id] = state
        return {"flow_id": flow_id, "task_id": task_id, "flow_type": flow_type,
                "status": "PENDING", "created_at": now, "expires_at": expires,
                "user_code": user_code,
                "authorization_url": f"/__auth_provider__/oauth/{flow_id}" if flow_type == "oauth" else None,
                "verification_uri": f"/__auth_provider__/device/{flow_id}" if flow_type == "device" else None}

    def get(self, flow_id: str) -> dict | None:
        row = self.db.execute("SELECT flow_id,task_id,flow_type,status,created,expires,user_code,issuer,subject,revision FROM authorization_flows WHERE flow_id=?",
                              (flow_id,)).fetchone()
        if not row:
            return None
        if row[3] == "PENDING" and row[5] <= self.clock():
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE flow_id=? AND status='PENDING'", (flow_id,))
                self._audit(flow_id, row[1], "flow_expired", {})
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise
            row = (*row[:3], "EXPIRED", *row[4:9], row[9] + 1)
        return {"flow_id": row[0], "task_id": row[1], "flow_type": row[2], "status": row[3],
                "created_at": row[4], "expires_at": row[5], "user_code": row[6],
                "issuer": row[7], "subject": row[8], "revision": row[9],
                "authorization_url": f"/__auth_provider__/oauth/{row[0]}" if row[2] == "oauth" and row[3] == "PENDING" else None,
                "verification_uri": f"/__auth_provider__/device/{row[0]}" if row[2] == "device" and row[3] == "PENDING" else None}

    def synthetic_state(self, flow_id: str) -> str:
        row = self.db.execute("SELECT state_hash,state_value,status,expires FROM authorization_flows WHERE flow_id=? AND flow_type='oauth'", (flow_id,)).fetchone()
        if not row or row[2] != "PENDING" or row[3] <= self.clock():
            raise RuntimeError("OAuth flow is no longer pending")
        state = row[1]
        if state and hmac.compare_digest(_digest(state), row[0]):
            return state
        raise RuntimeError("synthetic OAuth state is unavailable")

    def close(self) -> None:
        self.db.close()

    def list_for_task(self, task_id: str) -> list[dict]:
        ids = [row[0] for row in self.db.execute("SELECT flow_id FROM authorization_flows WHERE task_id=? ORDER BY created DESC", (task_id,))]
        return [self.get(flow_id) for flow_id in ids]

    def validate_oauth_state(self, flow_id: str, state: str) -> bool:
        row = self.db.execute("SELECT state_hash,status,expires FROM authorization_flows WHERE flow_id=? AND flow_type='oauth'", (flow_id,)).fetchone()
        valid = bool(row and row[1] == "PENDING" and row[2] > self.clock() and
                     type(state) is str and hmac.compare_digest(_digest(state), row[0] or ""))
        if row and row[1] == "PENDING" and row[2] <= self.clock():
            self.get(flow_id)
        return valid

    def provider_decide_oauth(self, flow_id: str, state: str, *, approved: bool) -> str | None:
        if type(approved) is not bool or type(state) is not str:
            raise ValueError("invalid provider decision")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire_pending()
            row = self.db.execute("SELECT task_id,flow_type,status,expires,state_hash FROM authorization_flows WHERE flow_id=?", (flow_id,)).fetchone()
            if not row or row[1] != "oauth":
                self.db.execute("ROLLBACK")
                raise KeyError("OAuth flow not found")
            if row[2] != "PENDING" or row[3] <= self.clock():
                if row[2] == "PENDING":
                    self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE flow_id=? AND status='PENDING'", (flow_id,))
                    self._audit(flow_id, row[0], "flow_expired", {})
                    self.db.execute("COMMIT")
                else:
                    self.db.execute("ROLLBACK")
                raise RuntimeError("authorization flow is no longer pending")
            if not hmac.compare_digest(_digest(state), row[4] or ""):
                self._audit(flow_id, row[0], "callback_rejected", {"reason": "state_mismatch"})
                self.db.execute("COMMIT")
                raise PermissionError("OAuth state mismatch")
            if not approved:
                self._synthetic_states.pop(flow_id, None)
                self.db.execute("UPDATE authorization_flows SET status='DENIED',state_value=NULL,revision=revision+1 WHERE flow_id=? AND status='PENDING'", (flow_id,))
                self._audit(flow_id, row[0], "authorization_denied", {"flow_type": "oauth"})
                self.db.execute("COMMIT")
                return None
            code = secrets.token_urlsafe(32)
            self.db.execute("UPDATE authorization_flows SET provider_code_hash=?,revision=revision+1 WHERE flow_id=? AND status='PENDING'",
                            (_digest(code), flow_id))
            self._audit(flow_id, row[0], "provider_approved", {"flow_type": "oauth"})
            self.db.execute("COMMIT")
            return code
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def callback(self, flow_id: str, state: str, code: str) -> dict:
        if any(type(value) is not str or len(value) > 256 for value in (state, code)):
            raise ValueError("invalid OAuth callback")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire_pending()
            row = self.db.execute("SELECT task_id,status,expires,state_hash,provider_code_hash FROM authorization_flows WHERE flow_id=? AND flow_type='oauth'", (flow_id,)).fetchone()
            if not row:
                raise KeyError("OAuth flow not found")
            if row[1] == "PENDING" and row[2] <= self.clock():
                self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE flow_id=?", (flow_id,))
                self._audit(flow_id, row[0], "flow_expired", {})
                self.db.execute("COMMIT")
                return self.get(flow_id)
            if row[1] != "PENDING" or not hmac.compare_digest(_digest(state), row[3] or "") or not hmac.compare_digest(_digest(code), row[4] or ""):
                self._audit(flow_id, row[0], "callback_rejected", {"reason": "invalid_or_replayed_callback"})
                self.db.execute("COMMIT")
                raise PermissionError("OAuth callback could not be verified")
            self.db.execute("UPDATE authorization_flows SET status='AUTHORIZED',issuer=?,subject=?,state_value=NULL,revision=revision+1 WHERE flow_id=? AND status='PENDING'",
                            ("urn:edgebot:synthetic-provider", "synthetic-owner", flow_id))
            self._synthetic_states.pop(flow_id, None)
            self._audit(flow_id, row[0], "authorization_verified", {"flow_type": "oauth", "issuer": "urn:edgebot:synthetic-provider"})
            self.db.execute("COMMIT")
            return self.get(flow_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def provider_decide_device(self, flow_id: str, user_code: str, *, approved: bool) -> dict:
        if type(user_code) is not str or type(approved) is not bool:
            raise ValueError("invalid device authorization decision")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire_pending()
            row = self.db.execute("SELECT task_id,status,expires,user_code FROM authorization_flows WHERE flow_id=? AND flow_type='device'", (flow_id,)).fetchone()
            if not row:
                self.db.execute("ROLLBACK")
                raise KeyError("device flow not found")
            if row[1] != "PENDING" or row[2] <= self.clock() or not hmac.compare_digest(user_code.upper(), row[3] or ""):
                self._audit(flow_id, row[0], "device_decision_rejected", {"reason": "invalid_or_expired"})
                if row[1] == "PENDING" and row[2] <= self.clock():
                    self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE flow_id=? AND status='PENDING'", (flow_id,))
                self.db.execute("COMMIT")
                raise PermissionError("device authorization could not be verified")
            status = "AUTHORIZED" if approved else "DENIED"
            self.db.execute("UPDATE authorization_flows SET status=?,issuer=?,subject=?,revision=revision+1 WHERE flow_id=? AND status='PENDING'",
                            (status, "urn:edgebot:synthetic-provider" if approved else None,
                             "synthetic-owner" if approved else None, flow_id))
            self._audit(flow_id, row[0], "device_authorized" if approved else "authorization_denied", {"flow_type": "device"})
            self.db.execute("COMMIT")
            return self.get(flow_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def revoke(self, flow_id: str) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire_pending()
            row = self.db.execute("SELECT task_id,status FROM authorization_flows WHERE flow_id=?", (flow_id,)).fetchone()
            if not row:
                self.db.execute("ROLLBACK")
                raise KeyError("authorization flow not found")
            if row[1] not in {"PENDING", "AUTHORIZED"}:
                self.db.execute("ROLLBACK")
                raise RuntimeError("authorization flow cannot be revoked")
            self.db.execute("UPDATE authorization_flows SET status='REVOKED',provider_code_hash=NULL,state_value=NULL,revision=revision+1 WHERE flow_id=?", (flow_id,))
            self._audit(flow_id, row[0], "authorization_revoked", {})
            self.db.execute("COMMIT")
            return self.get(flow_id)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def audit(self, flow_id: str) -> list[dict]:
        rows = self.db.execute("SELECT task_id,event,occurred,metadata_json FROM authorization_audit WHERE flow_id=? ORDER BY event_id", (flow_id,)).fetchall()
        return [{"task_id": row[0], "event": row[1], "occurred_at": row[2], "metadata": json.loads(row[3])} for row in rows]

    def audit_for_task(self, task_id: str) -> list[dict]:
        rows = self.db.execute("SELECT flow_id,event,occurred,metadata_json FROM authorization_audit WHERE task_id=? ORDER BY event_id", (task_id,)).fetchall()
        return [{"flow_id": row[0], "event": row[1], "occurred_at": row[2], "metadata": json.loads(row[3])} for row in rows]

    def _audit(self, flow_id: str, task_id: str, event: str, metadata: dict) -> None:
        self.db.execute("INSERT INTO authorization_audit(flow_id,task_id,event,occurred,metadata_json) VALUES(?,?,?,?,?)",
                        (flow_id, task_id, event, self.clock(), json.dumps(metadata, sort_keys=True, separators=(",", ":"))))

    def _expire_pending(self) -> None:
        now = self.clock()
        rows = self.db.execute("SELECT flow_id,task_id FROM authorization_flows WHERE status='PENDING' AND expires<=?", (now,)).fetchall()
        self.db.execute("UPDATE authorization_flows SET status='EXPIRED',revision=revision+1 WHERE status='PENDING' AND expires<=?", (now,))
        for flow_id, task_id in rows:
            self._audit(flow_id, task_id, "flow_expired", {})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
