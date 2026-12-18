"""Task-scoped GUI interaction tests with local application fixtures."""

from __future__ import annotations

from pathlib import Path
import hashlib
import tempfile
import threading
import unittest
import uuid

from experimental.mvp.gui_interaction import (GuiAction, GuiAuthorizationError, GuiCancelled,
    GuiHumanInterventionRequired, GuiInteractionSession, GuiScope, HumanTaskGuiCheckpoint,
    VisualSnapshot, execute_authorized_gui_fallback)
from experimental.mvp.human_tasks import HumanTaskStore


PNG = b"\x89PNG\r\n\x1a\nfixture-pixels"


class FixtureAdapter:
    kind = "fixture"

    def __init__(self, target_id="fixture:window1", origin="http://127.0.0.1:8123"):
        self.target_id = target_id
        self.origin = origin
        self.focused = True
        self.state = 0
        self.actions = []
        self.values = []
        self.sensitive = False
        self.challenge = False
        self.cancelled = False

    def active_target(self):
        from experimental.mvp.gui_interaction import GuiTarget
        return GuiTarget(self.target_id, self.origin, self.focused, 1)

    def capture(self):
        content = PNG + self.state.to_bytes(4, "big")
        return content, 400, 300

    def _action(self, name, *args):
        self.actions.append(name)
        self.state += 1
        if name == "type_text":
            self.values.append(args[0])

    def move(self, x, y): self._action("move", x, y)
    def click(self, x, y, button="left"): self._action("click", x, y, button)
    def double_click(self, x, y, button="left"): self._action("double_click", x, y, button)
    def type_text(self, text): self._action("type_text", text)
    def press_keys(self, keys): self._action("press_keys", keys)
    def scroll(self, x, y, dx, dy): self._action("scroll", x, y, dx, dy)
    def sensitive_focus(self): return self.sensitive
    def security_challenge(self): return self.challenge
    def cancel(self): self.cancelled = True
    def click_may_submit(self, x, y): return False


def start_scope(store, adapter, *, allowed=None, allow_sensitive=False, authorize=None):
    allowed = allowed or frozenset({"capture", "move", "click", "double_click", "type_text",
                                    "press_keys", "scroll", "wait", "verify"})
    execution_id = uuid.uuid4().hex
    operation = HumanTaskGuiCheckpoint.start(store, execution_id=execution_id,
        target_id=adapter.target_id, allowed_actions=allowed)
    scope = GuiScope(operation["task_id"], execution_id, adapter.target_id, allowed,
                     (adapter.origin,) if adapter.origin else (), max_actions=30,
                     allow_sensitive_input=allow_sensitive)
    checkpoint = HumanTaskGuiCheckpoint(store, scope)
    authz = authorize or (lambda execution, target, action: execution == execution_id and action in allowed)
    return operation, scope, checkpoint, authz


class GuiInteractionTests(unittest.TestCase):
    def test_task_scoped_mouse_keyboard_visual_capture_and_redacted_audit(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            start = session.capture()
            self.assertTrue(start.png.startswith(b"\x89PNG"))
            receipts = session.execute((GuiAction("move", x=25, y=30),
                GuiAction("click", x=30, y=30), GuiAction("double_click", x=40, y=40),
                GuiAction("type_text", text="fixture-only private text"),
                GuiAction("press_keys", keys=("CTRL", "A")),
                GuiAction("scroll", x=30, y=30, delta_y=120)))
            self.assertEqual(len(receipts), 6)
            self.assertTrue(all(item.acknowledged for item in receipts))
            task = store.get(operation["task_id"])
            self.assertEqual(task["state"], "COMPLETED")
            self.assertEqual(task["result"]["actions_verified"], 6)
            audit = store.audit(operation["task_id"])
            self.assertEqual([item["event"] for item in audit].count("gui_action_started"), 7)
            self.assertNotIn("fixture-only private text", repr(task["checkpoint"]))
            self.assertNotIn("fixture-only private text", repr(task["result"]))
            self.assertNotIn(b"fixture-only private text", Path(store.path).read_bytes())

    def test_foreign_window_and_unapproved_sensitive_input_pause_with_checkpoint(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            adapter.target_id = "fixture:other-window"
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            with self.assertRaises(GuiAuthorizationError):
                session.execute((GuiAction("click", x=1, y=1),))
            self.assertEqual(adapter.actions, [])
            self.assertEqual(store.get(operation["task_id"])["state"], "FAILED")
            self.assertTrue(any(item["request_type"] == "unexpected_question"
                                for item in store.list()))

        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            adapter.sensitive = True
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            with self.assertRaises(GuiHumanInterventionRequired):
                session.execute((GuiAction("type_text", text="not-stored"),))
            self.assertEqual(adapter.values, [])
            self.assertEqual(store.get(operation["task_id"])["state"], "FAILED")

    def test_security_challenge_is_handed_off_and_submission_needs_separate_approval(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            adapter.challenge = True
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            with self.assertRaises(GuiHumanInterventionRequired):
                session.execute((GuiAction("click", x=20, y=20),))
            self.assertEqual(adapter.actions, [])
            self.assertEqual(store.get(operation["task_id"])["state"], "FAILED")
            self.assertTrue(any(item["request_type"] == "unexpected_question"
                                for item in store.list()))

        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            adapter.click_may_submit = lambda _x, _y: True
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                checkpoint=checkpoint, authorize_submission=lambda *_: False)
            with self.assertRaises(GuiAuthorizationError):
                session.execute((GuiAction("click", x=20, y=20),))
            self.assertEqual(adapter.actions, [])

    def test_cancellation_and_restart_never_replay_ambiguous_action(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                adapter = FixtureAdapter()
                operation, scope, checkpoint, authorize = start_scope(store, adapter)
                before = VisualSnapshot(scope.target_id, "now", adapter.capture()[0],
                    hashlib.sha256(adapter.capture()[0]).hexdigest(), 400, 300)
                checkpoint.action_started(0, "click", before)
                self.assertEqual(checkpoint.recovery_decision(), "human_reconciliation_required")
            with HumanTaskStore(catalog) as reopened:
                checkpoint = HumanTaskGuiCheckpoint(reopened, scope)
                self.assertEqual(checkpoint.recover_after_restart(), "human_reconciliation_required")
                self.assertEqual(reopened.get(operation["task_id"])["state"], "FAILED")
                self.assertEqual(sum(item["request_type"] == "unexpected_question" for item in reopened.list()), 1)

    def test_cancel_and_parent_authorization_revocation_stop_before_next_action(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-cancel-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            operation, scope, checkpoint, authorize = start_scope(store, adapter)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            session.cancel()
            with self.assertRaises(GuiCancelled):
                session.execute((GuiAction("click", x=10, y=10),))
            self.assertEqual(adapter.actions, [])
            self.assertEqual(store.get(operation["task_id"])["state"], "CANCELLED")
            self.assertTrue(adapter.cancelled)

        with tempfile.TemporaryDirectory(prefix="edgebot-gui-revoke-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            parent = store.start_operation("job_discovery", message="authorized fixture task",
                checkpoint={"owner_approved": True}, execution_id=uuid.uuid4().hex,
                source="fixture")
            adapter = FixtureAdapter()
            first = True
            original_action = adapter._action
            def revoke_after_first_action(name, *args):
                nonlocal first
                original_action(name, *args)
                if first:
                    first = False
                    current = store.get(parent["task_id"])
                    store.transition(parent["task_id"], "CANCELLED", expected_revision=current["revision"])
            adapter._action = revoke_after_first_action
            with self.assertRaises(GuiAuthorizationError):
                execute_authorized_gui_fallback(store=store, parent_task_id=parent["task_id"],
                    adapter=adapter, fallback_reason="navigation_failed",
                    allowed_actions=frozenset({"capture", "click"}),
                    actions=(GuiAction("click", x=10, y=10), GuiAction("click", x=20, y=20)))
            self.assertEqual(adapter.actions, ["click"])
            gui_task = next(item for item in store.list() if item["request_type"] == "gui_interaction")
            self.assertEqual(gui_task["state"], "FAILED")

    def test_wait_for_visual_change_and_visual_verification(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-gui-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            adapter = FixtureAdapter()
            actions = frozenset({"capture", "wait", "verify"})
            _operation, scope, checkpoint, authorize = start_scope(store, adapter, allowed=actions)
            session = GuiInteractionSession(adapter, scope, authorize_action=authorize,
                                            checkpoint=checkpoint)
            previous = session.capture()
            timer = threading.Timer(.1, lambda: setattr(adapter, "state", adapter.state + 1))
            timer.start()
            changed = session.wait_for_change(previous.sha256, timeout_seconds=2)
            timer.join()
            self.assertNotEqual(changed.sha256, previous.sha256)
            self.assertTrue(session.verify_current_state(changed.sha256))
            store.finish_operation(scope.task_id, result={"visual_verified": True})


if __name__ == "__main__":
    unittest.main(verbosity=2)
