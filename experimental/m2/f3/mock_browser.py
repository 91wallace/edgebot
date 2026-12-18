"""Deterministic browser simulator. No real browser or external I/O is available."""

from __future__ import annotations

from threading import Event
from urllib.parse import urlsplit

from .contracts import (
    BrowserState,
    ElementKind,
    ElementNotFoundError,
    ElementSnapshot,
    ExternalNavigationRejected,
    IdempotencyConflictError,
    InvalidTransitionError,
    OperationCancelledError,
    PageSnapshot,
    RecoveryRejectedError,
    ScenarioCatalog,
    SessionCheckpoint,
    SyntheticEvidence,
    SyntheticScenario,
    TimeoutExceededError,
    UnsafeElementError,
    validate_synthetic_id,
)


class MockBrowserAdapter:
    """Fixed mock-only provider backed by immutable fixtures.

    There is deliberately no provider-selection argument, browser executable,
    profile path, network client, cookie jar, credential input or filesystem sink.
    """

    def __init__(self, catalog: ScenarioCatalog, scenario_id: str, *, timeout_ms: int = 1000) -> None:
        if type(catalog) is not ScenarioCatalog:
            raise TypeError("F3 accepts only the immutable ScenarioCatalog")
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30_000:
            raise ValueError("timeout_ms must be an integer from 1 to 30000")
        self._scenario: SyntheticScenario = catalog.scenario(scenario_id)
        self._timeout_ms = timeout_ms
        self._state = BrowserState.NEW
        self._current_page_id: str | None = None
        self._filled: dict[str, str] = {}
        self._actions: dict[str, tuple[str, str]] = {}
        self._event_number = 0
        self._cancelled = Event()

    @property
    def state(self) -> BrowserState:
        return self._state

    def _require_active(self) -> None:
        if self._state is BrowserState.CANCELLED:
            raise OperationCancelledError("mock operation cancelled")
        if self._state in (BrowserState.FAILED, BrowserState.CLOSED):
            raise InvalidTransitionError(f"operation is unavailable in state {self._state.value}")
        if self._cancelled.is_set():
            raise OperationCancelledError("mock operation cancelled")

    def _charge(self, cost_ms: int = 0) -> None:
        self._require_active()
        if cost_ms > self._timeout_ms:
            self._state = BrowserState.FAILED
            raise TimeoutExceededError("simulated operation exceeded configured timeout")

    def _snapshot(self) -> PageSnapshot:
        if self._current_page_id is None:
            raise InvalidTransitionError("no synthetic page is currently selected")
        page = self._scenario.page(self._current_page_id)
        return PageSnapshot(
            scenario_id=self._scenario.scenario_id,
            page_id=page.page_id,
            title=page.title,
            elements=tuple(
                ElementSnapshot(
                    element_id=element.element_id,
                    kind=element.kind,
                    label=element.label,
                    filled_value_key=self._filled.get(element.element_id),
                )
                for element in page.elements
            ),
            state=self._state,
            event_number=self._event_number,
        )

    def initialize(self) -> None:
        self._require_active()
        if self._state is BrowserState.READY:
            return
        if self._state is not BrowserState.NEW:
            raise InvalidTransitionError("initialize is allowed only from new")
        self._charge()
        self._state = BrowserState.READY
        self._event_number += 1

    def navigate(self, target: str) -> PageSnapshot:
        self._require_active()
        if self._state not in (BrowserState.READY, BrowserState.NAVIGATED):
            raise InvalidTransitionError("navigate requires ready or navigated state")
        self._charge()
        if not isinstance(target, str):
            raise ExternalNavigationRejected("navigation target must be a synthetic fixture URI")
        try:
            parsed = urlsplit(target)
            port = parsed.port
        except ValueError as exc:
            raise ExternalNavigationRejected("malformed navigation target") from exc
        if (
            parsed.scheme != "mock"
            or parsed.netloc != "fixture"
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
            or port is not None
        ):
            raise ExternalNavigationRejected("only mock://fixture/<page_id> targets are accepted")
        page_id = parsed.path.removeprefix("/")
        if not page_id or "/" in page_id or parsed.path.count("/") != 1:
            raise ExternalNavigationRejected("malformed synthetic fixture URI")
        page = self._scenario.page(page_id)
        self._charge(page.simulated_cost_ms)
        self._current_page_id = page.page_id
        self._state = BrowserState.NAVIGATED
        self._event_number += 1
        return self._snapshot()

    def read_state(self) -> PageSnapshot:
        self._require_navigated()
        self._charge(self._scenario.page(self._current_page_id).simulated_cost_ms)  # type: ignore[arg-type]
        return self._snapshot()

    def _require_navigated(self) -> None:
        self._require_active()
        if self._state is not BrowserState.NAVIGATED or self._current_page_id is None:
            raise InvalidTransitionError("operation requires a navigated synthetic page")

    def find_element(self, element_id: str) -> ElementSnapshot:
        self._require_navigated()
        for element in self._scenario.page(self._current_page_id).elements:  # type: ignore[arg-type]
            if element.element_id == element_id:
                return ElementSnapshot(element.element_id, element.kind, element.label, self._filled.get(element_id))
        raise ElementNotFoundError("element is not present on the selected synthetic page")

    def fill_text(self, element_id: str, value_key: str) -> PageSnapshot:
        self._require_navigated()
        self._charge(self._scenario.page(self._current_page_id).simulated_cost_ms)  # type: ignore[arg-type]
        element = self.find_element(element_id)
        if element.kind is not ElementKind.TEXT_INPUT:
            raise UnsafeElementError("only non-secret synthetic text inputs can be filled")
        # Resolve a fixture-owned value key; no raw value/credential is accepted by this API.
        self._scenario.value(value_key)
        self._filled[element_id] = value_key
        self._event_number += 1
        return self._snapshot()

    def perform_action(self, element_id: str, action_id: str) -> PageSnapshot:
        self._require_navigated()
        if not isinstance(action_id, str) or not action_id or len(action_id) > 64:
            raise ValueError("action_id must be a non-empty idempotency key of at most 64 characters")
        validate_synthetic_id(action_id, "action_id")
        prior = self._actions.get(action_id)
        if prior is not None:
            if prior[1] != element_id:
                raise IdempotencyConflictError("action_id was already used for another element")
            return self._snapshot()
        element = self.find_element(element_id)
        if element.kind not in (ElementKind.BUTTON, ElementKind.LINK):
            raise UnsafeElementError("only fixture-defined buttons or links can be activated")
        page = self._scenario.page(self._current_page_id)  # type: ignore[arg-type]
        self._charge(page.simulated_cost_ms)
        target_page = dict(page.action_targets).get(element_id)
        if target_page is None:
            raise UnsafeElementError("element has no action declared by its fixture")
        self._actions[action_id] = (self._current_page_id, element_id)  # type: ignore[arg-type]
        self._current_page_id = target_page
        self._event_number += 1
        return self._snapshot()

    def capture_evidence(self) -> SyntheticEvidence:
        self._require_navigated()
        snapshot = self._snapshot()
        return SyntheticEvidence(
            evidence_id=f"{self._scenario.scenario_id}-{self._event_number:04d}",
            scenario_id=snapshot.scenario_id,
            page_id=snapshot.page_id,
            event_number=self._event_number,
            element_ids=tuple(element.element_id for element in snapshot.elements),
        )

    def checkpoint(self) -> SessionCheckpoint:
        self._require_active()
        return SessionCheckpoint(
            scenario_id=self._scenario.scenario_id,
            state=self._state,
            current_page_id=self._current_page_id,
            filled_value_keys=tuple(sorted(self._filled.items())),
            action_records=tuple(sorted((key, page_id, element_id) for key, (page_id, element_id) in self._actions.items())),
            event_number=self._event_number,
        )

    @classmethod
    def recover(
        cls,
        catalog: ScenarioCatalog,
        checkpoint: SessionCheckpoint,
        *,
        timeout_ms: int = 1000,
    ) -> "MockBrowserAdapter":
        if type(checkpoint) is not SessionCheckpoint:
            raise RecoveryRejectedError("checkpoint type is invalid")
        if checkpoint.state not in (BrowserState.READY, BrowserState.NAVIGATED):
            raise RecoveryRejectedError("terminal or uninitialized checkpoints cannot be resumed")
        try:
            adapter = cls(catalog, checkpoint.scenario_id, timeout_ms=timeout_ms)
            if type(checkpoint.event_number) is not int or checkpoint.event_number < 1:
                raise RecoveryRejectedError("checkpoint event number is invalid")
            if checkpoint.state is BrowserState.NAVIGATED:
                if checkpoint.current_page_id is None:
                    raise RecoveryRejectedError("navigated checkpoint has no page")
                adapter._scenario.page(checkpoint.current_page_id)
            elif checkpoint.current_page_id is not None:
                raise RecoveryRejectedError("ready checkpoint cannot refer to a current page")
            elif checkpoint.filled_value_keys or checkpoint.action_records:
                raise RecoveryRejectedError("ready checkpoint cannot contain page operations")
            adapter._state = checkpoint.state
            adapter._current_page_id = checkpoint.current_page_id
            filled_ids: set[str] = set()
            for element_id, value_key in checkpoint.filled_value_keys:
                if element_id in filled_ids:
                    raise RecoveryRejectedError("checkpoint repeats a filled element")
                filled_ids.add(element_id)
                element = adapter._find_fixture_element(element_id)
                if element.kind is not ElementKind.TEXT_INPUT:
                    raise RecoveryRejectedError("checkpoint contains a non-text fill")
                adapter._scenario.value(value_key)
                adapter._filled[element_id] = value_key
            action_ids: set[str] = set()
            for action_id, source_page_id, element_id in checkpoint.action_records:
                validate_synthetic_id(action_id, "action_id")
                if action_id in action_ids:
                    raise RecoveryRejectedError("checkpoint repeats an idempotency key")
                action_ids.add(action_id)
                source_page = adapter._scenario.page(source_page_id)
                element = next((item for item in source_page.elements if item.element_id == element_id), None)
                target = dict(source_page.action_targets).get(element_id)
                if element is None or element.kind not in (ElementKind.BUTTON, ElementKind.LINK) or target is None or not action_id:
                    raise RecoveryRejectedError("checkpoint contains an invalid action record")
                adapter._actions[action_id] = (source_page_id, element_id)
            adapter._event_number = checkpoint.event_number
            return adapter
        except RecoveryRejectedError:
            raise
        except Exception as exc:
            raise RecoveryRejectedError("checkpoint does not match the synthetic catalog") from exc

    def _find_fixture_element(self, element_id: str):
        for page in self._scenario.pages:
            for element in page.elements:
                if element.element_id == element_id:
                    return element
        raise RecoveryRejectedError("checkpoint element is absent from fixture")

    def cancel(self) -> None:
        if self._state in (BrowserState.CLOSED, BrowserState.CANCELLED, BrowserState.FAILED):
            return
        self._cancelled.set()
        self._state = BrowserState.CANCELLED
        self._event_number += 1

    def close(self) -> None:
        if self._state is BrowserState.CLOSED:
            return
        self._cancelled.set()
        self._state = BrowserState.CLOSED
        self._current_page_id = None
        self._event_number += 1
