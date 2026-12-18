"""Local owner authentication primitives for the loopback web panel."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
import uuid


class LocalOwnerAuth:
    SESSION_SECONDS = 8 * 60 * 60
    MAX_FAILURES = 5
    FAILURE_WINDOW = 15 * 60
    PAIRING_SECONDS = 15 * 60

    def __init__(self, db: sqlite3.Connection, *, clock=time.time):
        self.db = db
        self.clock = clock
        self.db.execute("CREATE TABLE IF NOT EXISTS local_auth (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS local_sessions (session_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
        self.db.execute("CREATE TABLE IF NOT EXISTS local_auth_attempts (remote TEXT PRIMARY KEY, count INTEGER NOT NULL, window REAL NOT NULL, blocked_until REAL NOT NULL)")

    @staticmethod
    def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
        if type(password) is not str or not 12 <= len(password) <= 256:
            raise ValueError("A senha deve ter entre 12 e 256 caracteres.")
        salt = salt or secrets.token_bytes(16)
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
        return salt.hex(), derived.hex()

    def initialized(self) -> bool:
        return self.db.execute("SELECT 1 FROM local_auth WHERE key='password_hash'").fetchone() is not None

    def set_password(self, password: str, *, expected_pairing: str | None = None,
                     pairing_hash: str | None = None) -> None:
        if self.initialized():
            raise PermissionError("proprietário já configurado")
        try:
            pairing_digest, expires = pairing_hash.rsplit(":", 1) if pairing_hash else ("", "0")
            valid_pairing = float(expires) > self.clock() and hmac.compare_digest(
                hashlib.sha256(expected_pairing.encode()).hexdigest(), pairing_digest)
        except (ValueError, AttributeError):
            valid_pairing = False
        if not valid_pairing:
            raise PermissionError("código de pareamento inválido")
        salt, value = self.hash_password(password)
        self.db.execute("INSERT INTO local_auth VALUES('password_salt', ?)", (salt,))
        self.db.execute("INSERT INTO local_auth VALUES('password_hash', ?)", (value,))
        self.db.execute("DELETE FROM local_auth WHERE key='pairing_hash'")

    def reset_password_locally(self, password: str) -> None:
        """Replace the owner password for an explicitly local recovery command."""
        if not self.initialized():
            raise PermissionError("proprietário ainda não configurado")
        salt, value = self.hash_password(password)
        self.db.execute("INSERT OR REPLACE INTO local_auth VALUES('password_salt', ?)", (salt,))
        self.db.execute("INSERT OR REPLACE INTO local_auth VALUES('password_hash', ?)", (value,))
        self.revoke_all()

    def install_pairing(self, code: str) -> None:
        digest = hashlib.sha256(code.encode()).hexdigest()
        self.db.execute("INSERT OR REPLACE INTO local_auth VALUES('pairing_hash', ?)",
                        (f"{digest}:{self.clock() + self.PAIRING_SECONDS}",))

    def verify_password(self, password: str) -> bool:
        rows = dict(self.db.execute("SELECT key,value FROM local_auth WHERE key IN ('password_salt','password_hash')"))
        if set(rows) != {"password_salt", "password_hash"} or type(password) is not str:
            return False
        try:
            computed = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(rows["password_salt"]),
                                      n=2**14, r=8, p=1).hex()
        except (ValueError, UnicodeError):
            return False
        return hmac.compare_digest(computed, rows["password_hash"])

    def blocked(self, remote: str) -> bool:
        row = self.db.execute("SELECT blocked_until FROM local_auth_attempts WHERE remote=?", (remote,)).fetchone()
        return bool(row and row[0] > self.clock())

    def record_failure(self, remote: str) -> None:
        now = self.clock()
        row = self.db.execute("SELECT count,window FROM local_auth_attempts WHERE remote=?", (remote,)).fetchone()
        count, window = row if row and now - row[1] < self.FAILURE_WINDOW else (0, now)
        count += 1
        blocked_until = now + self.FAILURE_WINDOW if count >= self.MAX_FAILURES else 0
        self.db.execute("INSERT OR REPLACE INTO local_auth_attempts VALUES(?,?,?,?)",
                        (remote, count, window, blocked_until))

    def clear_failures(self, remote: str) -> None:
        self.db.execute("DELETE FROM local_auth_attempts WHERE remote=?", (remote,))

    def create_session(self) -> tuple[str, str, float]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expires = self.clock() + self.SESSION_SECONDS
        self.db.execute("INSERT INTO local_sessions(session_hash,csrf,expires,revoked) VALUES(?,?,?,0)",
                        (hashlib.sha256(token.encode()).hexdigest(), csrf, expires))
        return token, csrf, expires

    def session(self, token: str | None):
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = self.db.execute("SELECT csrf,expires,revoked FROM local_sessions WHERE session_hash=?", (digest,)).fetchone()
        if not row or row[2] or row[1] <= self.clock():
            return None
        return {"csrf": row[0], "expires": row[1]}

    def revoke(self, token: str | None) -> None:
        if token:
            digest = hashlib.sha256(token.encode()).hexdigest()
            self.db.execute("UPDATE local_sessions SET revoked=1 WHERE session_hash=?", (digest,))

    def revoke_all(self) -> None:
        self.db.execute("UPDATE local_sessions SET revoked=1")

