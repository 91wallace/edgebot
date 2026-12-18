"""Task-scoped visual interaction with explicit authorization and redacted checkpoints.

This layer is provider-neutral. The first production adapter is the existing,
origin-restricted local Chrome/CDP transport; additional environments can
implement ``GuiAdapter`` without changing task policy or checkpoint handling.
Screenshots and typed text stay in memory and are never included in audit events.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re
import threading
import time
import uuid
from typing import Any, Callable, Protocol

from experimental.mvp.human_tasks import GUI_OPERATIONS, HumanTaskStore


class GuiInteractionError(RuntimeError):
    pass


class GuiAuthorizationError(GuiInteractionError):
    pass


class GuiHumanInterventionRequired(GuiInteractionError):
    pass


class GuiCancelled(GuiInteractionError):
    pass


@dataclass(frozen=True, slots=True)
class GuiTarget:
    target_id: str
    origin: str | None
    focused: bool
    window_id: int | None = None

    def __post_init__(self) -> None:
        if type(self.target_id) is not str or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", self.target_id):
            raise ValueError("GUI target identity is invalid")
        if self.origin is not None and (type(self.origin) is not str or len(self.origin) > 300):
            raise ValueError("GUI target origin is invalid")
        if type(self.focused) is not bool:
            raise ValueError("GUI target focus state is invalid")


@dataclass(frozen=True, slots=True)
class VisualSnapshot:
    target_id: str
    captured_at: str
    png: bytes
    sha256: str
    width: int
    height: int

    def __post_init__(self) -> None:
        if type(self.png) is not bytes or not self.png.startswith(b"\x89PNG\r\n\x1a\n") or len(self.png) > 8_000_000:
            raise ValueError("visual snapshot is invalid or too large")
        if self.sha256 != hashlib.sha256(self.png).hexdigest():
            raise ValueError("visual snapshot digest is invalid")
        if type(self.width) is not int or type(self.height) is not int or not 1 <= self.width <= 20_000 or not 1 <= self.height <= 20_000:
            raise ValueError("visual snapshot dimensions are invalid")


class GuiAdapter(Protocol):
    """Minimal visual/input contract; adapters remain independent of job providers."""

    kind: str

    def active_target(self) -> GuiTarget: ...
    def capture(self) -> tuple[bytes, int, int]: ...
    def move(self, x: float, y: float) -> None: ...
    def click(self, x: float, y: float, button: str = "left") -> None: ...
    def double_click(self, x: float, y: float, button: str = "left") -> None: ...
    def type_text(self, text: str) -> None: ...
    def press_keys(self, keys: tuple[str, ...]) -> None: ...
    def scroll(self, x: float, y: float, delta_x: float, delta_y: float) -> None: ...
    def sensitive_focus(self) -> bool: ...
    def security_challenge(self) -> bool: ...
    def cancel(self) -> None: ...


@dataclass(frozen=True, slots=True)
class GuiScope:
    """Exact task boundary issued by an authorized caller for one visual target."""

    task_id: str
    execution_id: str
    target_id: str
    allowed_actions: frozenset[str]
    allowed_origins: tuple[str, ...] = ()
    max_actions: int = 30
    timeout_seconds: float = 120.0
    allow_sensitive_input: bool = False
    allow_submission: bool = False

    def __post_init__(self) -> None:
        if type(self.task_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", self.task_id):
            raise ValueError("GUI task identity must be a persisted task id")
        if type(self.execution_id) is not str or not 1 <= len(self.execution_id) <= 200:
            raise ValueError("GUI execution identity is invalid")
        if type(self.target_id) is not str or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", self.target_id):
            raise ValueError("GUI target identity is invalid")
        actions = {"capture", "move", "click", "double_click", "type_text", "press_keys", "scroll", "wait", "verify"}
        if type(self.allowed_actions) is not frozenset or not self.allowed_actions <= actions:
            raise ValueError("GUI action allowlist is invalid")
        if type(self.allowed_origins) is not tuple or len(self.allowed_origins) > 16:
            raise ValueError("GUI origin scope is invalid")
        for origin in self.allowed_origins:
            if (type(origin) is not str or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::443)?", origin)
                    and not re.fullmatch(r"http://127\.0\.0\.1(?::\d{1,5})?", origin)):
                raise ValueError("GUI origins must be exact HTTPS or loopback origins")
        if type(self.max_actions) is not int or not 1 <= self.max_actions <= 100:
            raise ValueError("GUI action limit must be between 1 and 100")
        if type(self.timeout_seconds) not in (float, int) or not 0.05 <= self.timeout_seconds <= 300:
            raise ValueError("GUI task timeout must be between 0.05 and 300 seconds")
        if type(self.allow_sensitive_input) is not bool or type(self.allow_submission) is not bool:
            raise ValueError("GUI sensitive-action policy is invalid")


@dataclass(frozen=True, slots=True)
class GuiAction:
    kind: str
    x: float | None = None
    y: float | None = None
    text: str | None = None
    keys: tuple[str, ...] = ()
    button: str = "left"
    delta_x: float = 0
    delta_y: float = 0

    def __post_init__(self) -> None:
        if self.kind not in {"move", "click", "double_click", "type_text", "press_keys", "scroll"}:
            raise ValueError("unsupported GUI action")
        if self.kind in {"move", "click", "double_click", "scroll"}:
            if type(self.x) not in (int, float) or type(self.y) not in (int, float):
                raise ValueError("pointer action requires numeric coordinates")
        if self.kind == "type_text" and (type(self.text) is not str or len(self.text) > 8_000 or "\x00" in self.text):
            raise ValueError("GUI text input is invalid")
        if self.kind == "press_keys" and (type(self.keys) is not tuple or not self.keys):
            raise ValueError("key action requires an immutable key combination")
        if self.button not in {"left", "middle", "right"}:
            raise ValueError("GUI mouse button is invalid")


@dataclass(frozen=True, slots=True)
class InteractionReceipt:
    task_id: str
    action_index: int
    action: str
    target_id: str
    acknowledged: bool
    visual_changed: bool
    before_sha256: str
    after_sha256: str
    occurred_at: str


class HumanTaskGuiCheckpoint:
    """Bind an authorized GUI operation to the existing durable task store."""

    def __init__(self, store: HumanTaskStore, scope: GuiScope):
        if type(store) is not HumanTaskStore:
            raise TypeError("GUI checkpoints require the existing HumanTaskStore")
        task = store.get(scope.task_id)
        if (task is None or task["request_type"] not in GUI_OPERATIONS or task["state"] != "RUNNING"
                or task["execution_id"] != scope.execution_id):
            raise GuiAuthorizationError("GUI work requires its own active durable task")
        checkpoint = task["checkpoint"]
        expected_target = hashlib.sha256(scope.target_id.encode()).hexdigest()
        if checkpoint.get("target_sha256") != expected_target:
            raise GuiAuthorizationError("GUI task is bound to a different visual target")
        if not scope.allowed_actions <= frozenset(checkpoint.get("allowed_actions", ())):
            raise GuiAuthorizationError("GUI action scope exceeds the persisted task allowlist")
        self.store = store
        self.scope = scope

    @staticmethod
    def start(store: HumanTaskStore, *, execution_id: str, target_id: str,
              allowed_actions: frozenset[str], source: str = "gui_interaction",
              parent_task_id: str | None = None, fallback_reason: str | None = None) -> dict:
        """Create a task checkpoint; caller must do so only after task-specific authorization."""
        safe_actions = frozenset(allowed_actions)
        if type(target_id) is not str or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", target_id):
            raise ValueError("GUI target identity is invalid")
        if type(safe_actions) is not frozenset or not safe_actions <= {
                "capture", "move", "click", "double_click", "type_text", "press_keys",
                "scroll", "wait", "verify"}:
            raise ValueError("GUI action allowlist is invalid")
        checkpoint = {"target_sha256": hashlib.sha256(target_id.encode()).hexdigest(),
                        "allowed_actions": sorted(safe_actions), "step_state": "not_started",
                        "step_index": 0}
        if parent_task_id is not None:
            if type(parent_task_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", parent_task_id):
                raise ValueError("parent task identity is invalid")
            checkpoint["parent_task_id"] = parent_task_id
        if fallback_reason is not None:
            if fallback_reason not in {"temporarily_unavailable", "unsupported_operation", "navigation_failed"}:
                raise ValueError("fallback reason is not eligible for GUI routing")
            checkpoint["fallback_reason"] = fallback_reason
        task = store.start_operation("gui_interaction", message="Contingência gráfica autorizada em andamento.",
            checkpoint=checkpoint,
            execution_id=execution_id, source=source)
        return task

    def action_started(self, index: int, kind: str, before: VisualSnapshot) -> None:
        task = self.store.get(self.scope.task_id)
        checkpoint = {**task["checkpoint"], "step_index": index, "step_state": "in_progress",
                      "action_kind": kind, "before_sha256": before.sha256}
        self.store.update_operation_checkpoint(self.scope.task_id, checkpoint=checkpoint,
            event="gui_action_started", metadata={"index": index, "action": kind})

    def action_verified(self, index: int, kind: str, after: VisualSnapshot) -> None:
        task = self.store.get(self.scope.task_id)
        checkpoint = {**task["checkpoint"], "step_index": index + 1, "step_state": "verified",
                      "action_kind": kind, "after_sha256": after.sha256}
        self.store.update_operation_checkpoint(self.scope.task_id, checkpoint=checkpoint,
            event="gui_action_verified", metadata={"index": index, "action": kind})

    def complete(self, count: int, final_sha256: str) -> dict:
        return self.store.finish_operation(self.scope.task_id,
            result={"actions_verified": count, "final_sha256": final_sha256})

    def cancel(self) -> dict:
        task = self.store.get(self.scope.task_id)
        if task is None:
            raise KeyError("GUI task not found")
        if task["state"] == "CANCELLED":
            return task
        if task["state"] != "RUNNING":
            return task
        self.store.record_event(self.scope.task_id, "gui_cancelled", {"step_index": task["checkpoint"].get("step_index", 0)})
        return self.store.transition(self.scope.task_id, "CANCELLED", expected_revision=task["revision"],
                                     message="Contingência gráfica cancelada pelo proprietário.")

    def interrupt(self, index: int, kind: str, reason: str) -> dict:
        reason_key = re.sub(r"[^a-z0-9_]+", "_", reason.casefold())[:50] or "unknown"
        task = self.store.get(self.scope.task_id)
        self.store.create("unexpected_question", message="A interação foi pausada; confira a janela no computador.",
            checkpoint={"operation_ref": self.scope.task_id, "resume_action": "manual_visual_reconciliation",
                        "step_index": index, "action_kind": kind, "reason_category": reason_key},
            source="gui_interaction")
        return self.store.finish_operation(self.scope.task_id,
            result={"actions_verified": max(0, index), "intervention_required": True,
                    "step_state": task["checkpoint"].get("step_state", "not_started")},
            error_type="intervention_required")

    def recovery_decision(self) -> str:
        task = self.store.get(self.scope.task_id)
        if task is None or task["request_type"] not in GUI_OPERATIONS:
            raise KeyError("GUI task not found")
        if task["state"] != "RUNNING":
            return "terminal"
        phase = task["checkpoint"].get("step_state", "not_started")
        if phase == "in_progress":
            return "human_reconciliation_required"
        if phase in {"not_started", "verified"}:
            return "continue_after_verified_step"
        return "human_reconciliation_required"

    def recover_after_restart(self) -> str:
        """Never replay a possibly dispatched pointer or keyboard action."""
        decision = self.recovery_decision()
        if decision == "human_reconciliation_required":
            task = self.store.get(self.scope.task_id)
            checkpoint = task["checkpoint"]
            self.interrupt(checkpoint.get("step_index", 0),
                           checkpoint.get("action_kind", "unknown"), "process_interrupted")
        return decision


class GuiInteractionSession:
    """Execute one allowlisted, target-bound sequence without replay or secret logging."""

    def __init__(self, adapter: GuiAdapter, scope: GuiScope, *,
                 authorize_action: Callable[[str, GuiTarget, str], bool],
                 checkpoint: HumanTaskGuiCheckpoint,
                 authorize_authentication: Callable[[str, GuiTarget], bool] | None = None,
                 authorize_submission: Callable[[str, GuiTarget], bool] | None = None,
                 cancel_event: threading.Event | None = None):
        if not callable(authorize_action) or type(checkpoint) is not HumanTaskGuiCheckpoint:
            raise TypeError("GUI interaction requires task authorization and a durable checkpoint")
        if checkpoint.scope.task_id != scope.task_id:
            raise GuiAuthorizationError("checkpoint and visual scope refer to different tasks")
        self.adapter = adapter
        self.scope = scope
        self.authorize_action = authorize_action
        self.checkpoint = checkpoint
        self.authorize_authentication = authorize_authentication
        self.authorize_submission = authorize_submission
        self.cancel_event = cancel_event or threading.Event()
        binder = getattr(self.adapter, "bind_cancel_event", None)
        if callable(binder):
            binder(self.cancel_event)
        self.deadline = time.monotonic() + float(scope.timeout_seconds)
        self._actions = 0
        self._checkpoint_step = 0
        self._last_snapshot: VisualSnapshot | None = None
        self._cancelled = False

    def active_target(self) -> GuiTarget:
        return self._check_target(require_focus=False)

    def capture(self) -> VisualSnapshot:
        target = self._authorize_standalone("capture", require_focus=False)
        index = self._checkpoint_step
        before = self._capture_raw(target)
        self.checkpoint.action_started(index, "capture", before)
        after = self._capture_raw(self._check_target(require_focus=False))
        self.checkpoint.action_verified(index, "capture", after)
        self._checkpoint_step += 1
        self._actions += 1
        return after

    def execute(self, actions: tuple[GuiAction, ...]) -> tuple[InteractionReceipt, ...]:
        if type(actions) is not tuple or len(actions) > self.scope.max_actions:
            raise GuiAuthorizationError("GUI sequence exceeds its action limit")
        receipts: list[InteractionReceipt] = []
        try:
            if "capture" not in self.scope.allowed_actions:
                raise GuiAuthorizationError("visual verification requires capture in the task allowlist")
            capture_target = self._authorize_standalone("capture", require_focus=False)
            last_snapshot = self._capture_raw(capture_target)
            for action in actions:
                if type(action) is not GuiAction:
                    raise GuiAuthorizationError("GUI sequence contains an invalid action")
                receipt = self._execute_one(action, last_snapshot)
                receipts.append(receipt)
                last_snapshot = self._last_snapshot
                if last_snapshot is None:
                    raise GuiInteractionError("GUI action result was not captured")
            self.checkpoint.complete(len(receipts), last_snapshot.sha256)
            return tuple(receipts)
        except Exception as exc:
            index = len(receipts)
            kind = actions[index].kind if index < len(actions) and type(actions[index]) is GuiAction else "unknown"
            try:
                if self.cancel_event.is_set() or self._cancelled:
                    self.checkpoint.cancel()
                else:
                    self.checkpoint.interrupt(index, kind, type(exc).__name__)
            except Exception:
                pass
            raise
        finally:
            unbinder = getattr(self.adapter, "clear_cancel_event", None)
            if callable(unbinder):
                unbinder(self.cancel_event)

    def _execute_one(self, action: GuiAction, before: VisualSnapshot) -> InteractionReceipt:
        self._check_cancelled()
        target = self._check_target(require_focus=True)
        if action.kind not in self.scope.allowed_actions or self._actions >= self.scope.max_actions:
            raise GuiAuthorizationError("GUI action is outside the task allowlist")
        if not self.authorize_action(self.scope.execution_id, target, action.kind):
            raise GuiAuthorizationError("GUI action was not authorized for this task")
        if self.adapter.security_challenge():
            raise GuiHumanInterventionRequired("security_challenge")
        if action.kind == "type_text" and self.adapter.sensitive_focus():
            if (not self.scope.allow_sensitive_input or self.authorize_authentication is None
                    or not self.authorize_authentication(self.scope.execution_id, target)):
                raise GuiHumanInterventionRequired("authentication_input_requires_authorized_adapter")
        if action.kind in {"click", "double_click"} and self._click_may_submit(action):
            if (not self.scope.allow_submission or self.authorize_submission is None
                    or not self.authorize_submission(self.scope.execution_id, target)):
                raise GuiAuthorizationError("submission controls require separate task-specific approval")
        index = self._checkpoint_step
        self.checkpoint.action_started(index, action.kind, before)
        self._dispatch(action)
        after = self._capture_raw(self._check_target(require_focus=False))
        if after.target_id != target.target_id:
            raise GuiHumanInterventionRequired("visual_target_changed")
        self.checkpoint.action_verified(index, action.kind, after)
        self._checkpoint_step += 1
        self._actions += 1
        self._last_snapshot = after
        return InteractionReceipt(self.scope.task_id, index, action.kind, target.target_id, True,
            before.sha256 != after.sha256, before.sha256, after.sha256,
            datetime.now(timezone.utc).isoformat())

    def _dispatch(self, action: GuiAction) -> None:
        if action.kind == "move":
            self.adapter.move(action.x, action.y)
        elif action.kind == "click":
            self.adapter.click(action.x, action.y, action.button)
        elif action.kind == "double_click":
            self.adapter.double_click(action.x, action.y, action.button)
        elif action.kind == "type_text":
            self.adapter.type_text(action.text)
        elif action.kind == "press_keys":
            self.adapter.press_keys(action.keys)
        elif action.kind == "scroll":
            self.adapter.scroll(action.x, action.y, action.delta_x, action.delta_y)
        else:
            raise GuiAuthorizationError("unsupported GUI action")

    def _check_target(self, *, require_focus: bool) -> GuiTarget:
        self._check_cancelled()
        target = self.adapter.active_target()
        if target.target_id != self.scope.target_id:
            raise GuiAuthorizationError("active visual target changed outside this task")
        if target.origin is not None and target.origin not in self.scope.allowed_origins:
            raise GuiAuthorizationError("visual target origin is outside this task's exact allowlist")
        if require_focus and not target.focused:
            raise GuiAuthorizationError("the authorized window or tab is not focused")
        return target

    def _check_cancelled(self) -> None:
        if self.cancel_event.is_set() or self._cancelled:
            raise GuiCancelled("GUI interaction cancelled")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("GUI task deadline exceeded")

    def _click_may_submit(self, action: GuiAction) -> bool:
        classifier = getattr(self.adapter, "click_may_submit", None)
        return bool(classifier(action.x, action.y)) if callable(classifier) else False

    def wait_for_change(self, previous_sha256: str, *, timeout_seconds: float = 10) -> VisualSnapshot:
        if type(previous_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", previous_sha256):
            raise ValueError("previous visual digest is invalid")
        if type(timeout_seconds) not in (float, int) or not 0.05 <= timeout_seconds <= 60:
            raise ValueError("visual wait must be between 0.05 and 60 seconds")
        target = self._authorize_standalone("wait", require_focus=False)
        index = self._checkpoint_step
        before = self._capture_raw(target)
        self.checkpoint.action_started(index, "wait", before)
        deadline = min(self.deadline, time.monotonic() + float(timeout_seconds))
        try:
            while time.monotonic() < deadline:
                self._check_cancelled()
                snapshot = self._capture_raw(self._check_target(require_focus=False))
                if snapshot.sha256 != previous_sha256:
                    self.checkpoint.action_verified(index, "wait", snapshot)
                    self._checkpoint_step += 1
                    self._actions += 1
                    return snapshot
                self.cancel_event.wait(min(0.1, max(0, deadline - time.monotonic())))
            raise TimeoutError("visual state did not change before the deadline")
        except Exception as exc:
            self.checkpoint.interrupt(index, "wait", type(exc).__name__)
            raise

    def verify_current_state(self, expected_sha256: str) -> bool:
        """Compare visual state only; this is never proof of authenticated session."""
        target = self._authorize_standalone("verify", require_focus=False)
        index = self._checkpoint_step
        before = self._capture_raw(target)
        self.checkpoint.action_started(index, "verify", before)
        after = self._capture_raw(self._check_target(require_focus=False))
        self.checkpoint.action_verified(index, "verify", after)
        self._checkpoint_step += 1
        self._actions += 1
        return after.sha256 == expected_sha256

    def cancel(self) -> None:
        self._cancelled = True
        self.cancel_event.set()
        try:
            self.adapter.cancel()
        finally:
            # Avoid recording an action result as authentication evidence.
            pass

    def _capture_raw(self, target: GuiTarget) -> VisualSnapshot:
        self._check_cancelled()
        png, width, height = self.adapter.capture()
        return VisualSnapshot(target.target_id, datetime.now(timezone.utc).isoformat(), png,
                              hashlib.sha256(png).hexdigest(), width, height)

    def _authorize_standalone(self, action: str, *, require_focus: bool) -> GuiTarget:
        self._check_cancelled()
        target = self._check_target(require_focus=require_focus)
        if action not in self.scope.allowed_actions or self._actions >= self.scope.max_actions:
            raise GuiAuthorizationError("GUI action is outside the task allowlist")
        if not self.authorize_action(self.scope.execution_id, target, action):
            raise GuiAuthorizationError("GUI action was not authorized for this task")
        return target


def execute_authorized_gui_fallback(*, store: HumanTaskStore, parent_task_id: str,
                                   adapter: GuiAdapter, actions: tuple[GuiAction, ...],
                                   fallback_reason: str, allowed_actions: frozenset[str],
                                   max_actions: int = 30, timeout_seconds: float = 120,
                                   cancel_event: threading.Event | None = None,
                                   on_session: Callable[[str, GuiInteractionSession | None], None] | None = None,
                                   allow_sensitive_input: bool = False,
                                   allow_submission: bool = False) -> dict:
    """Run one fallback sequence under a live, explicitly authorized parent task.

    The caller supplies the operation-specific action plan; this generic layer
    never invents navigation or retries. The parent must carry the authorization
    marker written by the owner-authenticated task entry point.
    """
    parent = store.get(parent_task_id)
    if (parent is None or parent["request_type"] not in {"job_discovery", "application_preparation"}
            or parent["state"] != "RUNNING" or parent["checkpoint"].get("owner_approved") is not True):
        raise GuiAuthorizationError("GUI fallback requires an active owner-authorized parent operation")
    if fallback_reason not in {"temporarily_unavailable", "unsupported_operation", "navigation_failed"}:
        raise GuiAuthorizationError("fallback reason is not an eligible conventional-route failure")
    if type(allow_sensitive_input) is not bool or type(allow_submission) is not bool:
        raise GuiAuthorizationError("sensitive GUI action policy must be explicit")
    if allow_sensitive_input and parent["checkpoint"].get("allow_sensitive_input") is not True:
        raise GuiAuthorizationError("parent task did not authorize sensitive field input")
    if allow_submission and parent["checkpoint"].get("allow_submission") is not True:
        raise GuiAuthorizationError("parent task did not authorize submission controls")
    target = adapter.active_target()
    if not target.focused or target.origin is None:
        raise GuiAuthorizationError("GUI fallback requires a focused tab with a concrete origin")
    action_allowlist = frozenset(allowed_actions)
    if type(actions) is not tuple or any(type(action) is not GuiAction for action in actions):
        raise GuiAuthorizationError("fallback plan must be a fixed immutable action sequence")
    execution_id = uuid.uuid4().hex
    operation = HumanTaskGuiCheckpoint.start(store, execution_id=execution_id,
        target_id=target.target_id, allowed_actions=action_allowlist, source=parent["source"] or "gui_fallback",
        parent_task_id=parent_task_id, fallback_reason=fallback_reason)
    scope = GuiScope(operation["task_id"], execution_id, target.target_id, action_allowlist,
        (target.origin,), max_actions=max_actions, timeout_seconds=timeout_seconds,
        allow_sensitive_input=allow_sensitive_input, allow_submission=allow_submission)
    checkpoint = HumanTaskGuiCheckpoint(store, scope)
    signal = cancel_event or threading.Event()

    def authorized(execution: str, current: GuiTarget, action: str) -> bool:
        live_parent = store.get(parent_task_id)
        live_operation = store.get(operation["task_id"])
        return (not signal.is_set() and execution == execution_id and current == target
                and live_parent is not None and live_parent["state"] == "RUNNING"
                and live_parent["checkpoint"].get("owner_approved") is True
                and live_operation is not None and live_operation["state"] == "RUNNING"
                and action in action_allowlist)

    def owner_approves_sensitive(action_kind: str, _target: GuiTarget) -> bool:
        return _wait_for_gui_action_approval(store, operation["task_id"], action_kind,
                                             signal, timeout_seconds)

    session = GuiInteractionSession(adapter, scope, authorize_action=authorized,
        checkpoint=checkpoint,
        authorize_authentication=owner_approves_sensitive if allow_sensitive_input else None,
        authorize_submission=owner_approves_sensitive if allow_submission else None,
        cancel_event=signal)
    if on_session:
        on_session(operation["task_id"], session)
    try:
        receipts = session.execute(actions)
        result = store.get(operation["task_id"])
        return {"route": "gui_fallback", "task_id": operation["task_id"],
                "actions_verified": len(receipts), "state": result["state"]}
    finally:
        if on_session:
            on_session(operation["task_id"], None)


def _wait_for_gui_action_approval(store: HumanTaskStore, operation_id: str,
                                  action_kind: str, cancel_event: threading.Event,
                                  timeout_seconds: float) -> bool:
    """Use the existing mobile human-task approval UI for one sensitive action."""
    pending = store.create("unexpected_question",
        message=f"GUI fallback aguarda autorização para uma ação sensível ({action_kind}).",
        checkpoint={"operation_ref": operation_id, "decision_scope": "one_gui_action",
                    "action_kind": action_kind},
        source="gui_fallback")
    deadline = time.monotonic() + min(120.0, timeout_seconds)
    while time.monotonic() < deadline and not cancel_event.is_set():
        request = store.get(pending["task_id"])
        if request["state"] == "COMPLETED":
            approved = request["result"].get("approved") is True
            store.record_event(operation_id,
                "gui_sensitive_action_approved" if approved else "gui_sensitive_action_denied",
                {"action_kind": action_kind})
            return approved
        if request["state"] in {"CANCELLED", "FAILED", "EXPIRED"}:
            store.record_event(operation_id, "gui_sensitive_action_denied", {"action_kind": action_kind})
            return False
        time.sleep(0.1)
    store.record_event(operation_id, "gui_sensitive_action_expired", {"action_kind": action_kind})
    if not cancel_event.is_set():
        request = store.get(pending["task_id"])
        if request and request["state"] == "WAITING_FOR_HUMAN":
            store.transition(pending["task_id"], "EXPIRED", expected_revision=request["revision"],
                             message="Autorização da ação gráfica expirou.")
    return False


class CdpGuiAdapter:
    """Visual/mouse/keyboard adapter over the existing origin-restricted Chrome CDP session."""

    kind = "chrome_cdp"

    def __init__(self, chrome):
        required = ("visual_target", "visual_viewport", "visual_capture", "visual_move", "visual_click",
                    "visual_type_text", "visual_press_keys", "visual_scroll", "visual_sensitive_focus",
                    "visual_security_challenge", "cancel")
        if any(not callable(getattr(chrome, name, None)) for name in required):
            raise TypeError("CDP GUI adapter requires the visual ChromeCdpAdapter contract")
        self.chrome = chrome

    def active_target(self) -> GuiTarget:
        value = self.chrome.visual_target()
        return GuiTarget(value["target_id"], value["origin"], value["focused"], value["window_id"])

    def capture(self) -> tuple[bytes, int, int]:
        width, height = self.chrome.visual_viewport()
        return self.chrome.visual_capture(), width, height

    def move(self, x: float, y: float) -> None:
        self.chrome.visual_move(x, y)

    def click(self, x: float, y: float, button: str = "left") -> None:
        self.chrome.visual_click(x, y, button=button, click_count=1)

    def double_click(self, x: float, y: float, button: str = "left") -> None:
        self.chrome.visual_click(x, y, button=button, click_count=2)

    def type_text(self, text: str) -> None:
        self.chrome.visual_type_text(text)

    def press_keys(self, keys: tuple[str, ...]) -> None:
        self.chrome.visual_press_keys(keys)

    def scroll(self, x: float, y: float, delta_x: float, delta_y: float) -> None:
        self.chrome.visual_scroll(x, y, delta_x, delta_y)

    def sensitive_focus(self) -> bool:
        return self.chrome.visual_sensitive_focus()

    def security_challenge(self) -> bool:
        return self.chrome.visual_security_challenge()

    def cancel(self) -> None:
        cancel_visual = getattr(self.chrome, "cancel_visual_task", None)
        if callable(cancel_visual):
            cancel_visual()
        else:
            self.chrome.cancel()

    def bind_cancel_event(self, event: threading.Event) -> None:
        binder = getattr(self.chrome, "bind_visual_cancel_event", None)
        if callable(binder):
            binder(event)

    def clear_cancel_event(self, event: threading.Event) -> None:
        unbinder = getattr(self.chrome, "clear_visual_cancel_event", None)
        if callable(unbinder):
            unbinder(event)

    def click_may_submit(self, x: float, y: float) -> bool:
        classifier = getattr(self.chrome, "visual_click_may_submit", None)
        return bool(classifier(x, y)) if callable(classifier) else True
