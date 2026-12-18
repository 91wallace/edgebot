"""Local owner authentication, expiry and revocation checks."""

import sqlite3
import unittest

from experimental.mvp.local_auth import LocalOwnerAuth


class LocalOwnerAuthTests(unittest.TestCase):
    def test_pairing_password_session_expiry_and_revocation(self):
        now = [1000.0]
        db = sqlite3.connect(":memory:", isolation_level=None)
        auth = LocalOwnerAuth(db, clock=lambda: now[0])
        auth.install_pairing("one-time-code")
        auth.set_password("a synthetic test password", expected_pairing="one-time-code",
                          pairing_hash=dict(db.execute("SELECT key,value FROM local_auth"))["pairing_hash"])
        self.assertTrue(auth.verify_password("a synthetic test password"))
        self.assertFalse(auth.verify_password("wrong"))
        token, csrf, expires = auth.create_session()
        self.assertEqual(auth.session(token), {"csrf": csrf, "expires": expires})
        auth.revoke(token)
        self.assertIsNone(auth.session(token))
        token, _csrf, expires = auth.create_session()
        now[0] = expires + 1
        self.assertIsNone(auth.session(token))

    def test_pairing_code_expires(self):
        now = [1000.0]
        db = sqlite3.connect(":memory:", isolation_level=None)
        auth = LocalOwnerAuth(db, clock=lambda: now[0])
        auth.install_pairing("temporary-code")
        pairing_hash = dict(db.execute("SELECT key,value FROM local_auth"))["pairing_hash"]
        now[0] += auth.PAIRING_SECONDS + 1
        with self.assertRaises(PermissionError):
            auth.set_password("a synthetic test password", expected_pairing="temporary-code",
                              pairing_hash=pairing_hash)

    def test_setup_rejects_invalid_pairing_and_short_password(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        auth = LocalOwnerAuth(db)
        auth.install_pairing("valid-pairing-code")
        pairing_hash = dict(db.execute("SELECT key,value FROM local_auth"))["pairing_hash"]
        with self.assertRaises(PermissionError):
            auth.set_password("a sufficiently long password", expected_pairing="wrong-code",
                              pairing_hash=pairing_hash)
        with self.assertRaises(ValueError):
            auth.set_password("too-short", expected_pairing="valid-pairing-code",
                              pairing_hash=pairing_hash)

    def test_local_password_recovery_revokes_sessions_and_preserves_other_data(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        auth = LocalOwnerAuth(db)
        auth.install_pairing("one-time-code")
        auth.set_password("an existing strong password", expected_pairing="one-time-code",
                          pairing_hash=dict(db.execute("SELECT key,value FROM local_auth"))["pairing_hash"])
        first_token, _, _ = auth.create_session()
        second_token, _, _ = auth.create_session()
        db.execute("CREATE TABLE applications (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        db.execute("INSERT INTO applications VALUES('application-1', 'reviewed')")

        with self.assertRaises(ValueError):
            auth.reset_password_locally("short")
        self.assertIsNotNone(auth.session(first_token))
        self.assertTrue(auth.verify_password("an existing strong password"))

        auth.reset_password_locally("a replacement strong password")

        self.assertTrue(auth.verify_password("a replacement strong password"))
        self.assertFalse(auth.verify_password("an existing strong password"))
        self.assertIsNone(auth.session(first_token))
        self.assertIsNone(auth.session(second_token))
        self.assertEqual(db.execute("SELECT state FROM applications WHERE id='application-1'").fetchone()[0], "reviewed")

    def test_local_password_recovery_requires_existing_owner(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        with self.assertRaises(PermissionError):
            LocalOwnerAuth(db).reset_password_locally("a replacement strong password")

    def test_failed_login_limit_persists_and_resets_after_window(self):
        now = [1000.0]
        db = sqlite3.connect(":memory:", isolation_level=None)
        auth = LocalOwnerAuth(db, clock=lambda: now[0])
        for _ in range(auth.MAX_FAILURES):
            auth.record_failure("127.0.0.1")
        self.assertTrue(auth.blocked("127.0.0.1"))
        now[0] += auth.FAILURE_WINDOW + 1
        self.assertFalse(auth.blocked("127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
