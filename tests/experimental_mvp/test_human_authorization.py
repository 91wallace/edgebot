"""Durable simulated OAuth/device authorization checks; never contacts a provider."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from experimental.mvp.human_authorization import HumanAuthorizationStore


class HumanAuthorizationStoreTests(unittest.TestCase):
    def test_oauth_approval_callback_is_one_use_and_audit_has_no_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.sqlite3"
            db = sqlite3.connect(path, isolation_level=None)
            store = HumanAuthorizationStore(db)
            flow = store.create("a" * 32, "oauth")
            state = store.synthetic_state(flow["flow_id"])
            code = store.provider_decide_oauth(flow["flow_id"], state, approved=True)
            self.assertTrue(store.validate_oauth_state(flow["flow_id"], state))
            authorized = store.callback(flow["flow_id"], state, code)
            self.assertEqual(authorized["status"], "AUTHORIZED")
            with self.assertRaises(PermissionError):
                store.callback(flow["flow_id"], state, code)
            db.close()
            reopened = sqlite3.connect(path, isolation_level=None)
            recovered = HumanAuthorizationStore(reopened).get(flow["flow_id"])
            self.assertEqual(recovered["status"], "AUTHORIZED")
            audit_text = str(HumanAuthorizationStore(reopened).audit(flow["flow_id"]))
            for secret in (state, code):
                self.assertNotIn(secret, audit_text)
            reopened.close()

    def test_denial_expiry_revocation_and_invalid_state(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as folder:
            db = sqlite3.connect(Path(folder) / "catalog.sqlite3", isolation_level=None)
            store = HumanAuthorizationStore(db, clock=lambda: now[0])
            denied = store.create("b" * 32, "oauth")
            self.assertIsNone(store.provider_decide_oauth(denied["flow_id"], store.synthetic_state(denied["flow_id"]), approved=False))
            self.assertEqual(store.get(denied["flow_id"])["status"], "DENIED")
            expired = store.create("c" * 32, "device", ttl_seconds=30)
            now[0] += 31
            self.assertEqual(store.get(expired["flow_id"])["status"], "EXPIRED")
            with self.assertRaises(PermissionError):
                store.provider_decide_device(expired["flow_id"], expired["user_code"], approved=True)
            pending = store.create("d" * 32, "device")
            self.assertEqual(store.revoke(pending["flow_id"])["status"], "REVOKED")
            db.close()

    def test_invalid_callback_and_duplicate_active_flow_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            db = sqlite3.connect(Path(folder) / "catalog.sqlite3", isolation_level=None)
            store = HumanAuthorizationStore(db)
            flow = store.create("e" * 32, "oauth")
            with self.assertRaises(ValueError):
                store.create("e" * 32, "device")
            with self.assertRaises(PermissionError):
                store.provider_decide_oauth(flow["flow_id"], "wrong-state", approved=True)
            self.assertEqual(store.get(flow["flow_id"])["status"], "PENDING")
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
