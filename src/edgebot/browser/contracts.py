"""Immutable F3 contracts shared by the synthetic coordinator and adapter.

This module is deliberately limited to the Python standard library and has no
import-time I/O, browser, process, credential, or network behavior.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Protocol, runtime_checkable


class F3Error(Exception):
    """Base class for deterministic mock-browser failures."""


class InvalidFixtureError(F3Error):
    pass


class InvalidTransitionError(F3Error):
    pass


class ExternalNavigationRejected(F3Error):
    pass


class ElementNotFoundError(F3Error):
    pass


class UnsafeElementError(F3Error):
    pass


class TimeoutExceededError(F3Error):
    pass


class OperationCancelledError(F3Error):
    pass


class RecoveryRejectedError(F3Error):
    pass


class IdempotencyConflictError(F3Error):
    pass


class BrowserState(str, Enum):
    NEW = "new"
    READY = "ready"
    NAVIGATED = "navigated"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CLOSED = "closed"


class ElementKind(str, Enum):
    TEXT_INPUT = "text_input"
    BUTTON = "button"
    LINK = "link"
    SECRET_INPUT = "secret_input"
    FILE_INPUT = "file_input"


_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SECRET_TERMS = ("password", "passwd", "credential", "cookie", "session", "token", "secret", "otp")


def validate_synthetic_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise InvalidFixtureError(f"{name} must be a lowercase synthetic identifier")


@dataclass(frozen=True, slots=True)
class ElementSpec:
    element_id: str
    kind: ElementKind
    label: str

    def __post_init__(self) -> None:
        validate_synthetic_id(self.element_id, "element_id")
        if not isinstance(self.kind, ElementKind):
            raise InvalidFixtureError("kind must be an ElementKind")
        if not isinstance(self.label, str) or not self.label.strip():
            raise InvalidFixtureError("synthetic element label must be non-empty")
        if any(term in self.element_id.casefold() or term in self.label.casefold() for term in _SECRET_TERMS):
            raise InvalidFixtureError("secret-like element identifiers are forbidden in F3 fixtures")
        if self.kind in (ElementKind.SECRET_INPUT, ElementKind.FILE_INPUT):
            raise InvalidFixtureError("secret and file inputs are outside mock F3")


@dataclass(frozen=True, slots=True)
class SyntheticText:
    """Fixture-only content; raw values are never passed to fill_text()."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value.startswith("SYNTHETIC:") or not self.value[10:].strip():
            raise InvalidFixtureError("fixture text must carry the SYNTHETIC: marker")


@dataclass(frozen=True, slots=True)
class SyntheticPage:
    page_id: str
    title: str
    elements: tuple[ElementSpec, ...] = ()
    # Each pair maps an actionable element ID to a target page ID in this fixture.
    action_targets: tuple[tuple[str, str], ...] = ()
    simulated_cost_ms: int = 0

    def __post_init__(self) -> None:
        validate_synthetic_id(self.page_id, "page_id")
        if not isinstance(self.title, str) or not self.title.strip():
            raise InvalidFixtureError("synthetic page title must be non-empty")
        if not isinstance(self.elements, tuple) or any(not isinstance(item, ElementSpec) for item in self.elements):
            raise InvalidFixtureError("elements must be a tuple of ElementSpec")
        ids = [item.element_id for item in self.elements]
        if len(ids) != len(set(ids)):
            raise InvalidFixtureError("duplicate element_id in synthetic page")
        if not isinstance(self.action_targets, tuple):
            raise InvalidFixtureError("action_targets must be an immutable tuple")
        if any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not all(isinstance(item, str) for item in pair)
            for pair in self.action_targets
        ):
            raise InvalidFixtureError("action_targets entries must be (element_id, page_id) string pairs")
        if type(self.simulated_cost_ms) is not int or self.simulated_cost_ms < 0:
            raise InvalidFixtureError("simulated_cost_ms must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class SyntheticScenario:
    scenario_id: str
    start_page_id: str
    pages: tuple[SyntheticPage, ...]
    # Fixture-owned values only; callers pass a value key, never a credential/value payload.
    text_values: tuple[tuple[str, SyntheticText], ...] = ()

    def __post_init__(self) -> None:
        validate_synthetic_id(self.scenario_id, "scenario_id")
        validate_synthetic_id(self.start_page_id, "start_page_id")
        if not isinstance(self.pages, tuple) or any(not isinstance(page, SyntheticPage) for page in self.pages):
            raise InvalidFixtureError("pages must be a tuple of SyntheticPage")
        page_ids = [page.page_id for page in self.pages]
        if not page_ids or len(page_ids) != len(set(page_ids)) or self.start_page_id not in page_ids:
            raise InvalidFixtureError("scenario pages must be unique and include start_page_id")
        element_ids = [element.element_id for page in self.pages for element in page.elements]
        if len(element_ids) != len(set(element_ids)):
            raise InvalidFixtureError("element IDs must be unique across a synthetic scenario")
        known_pages = set(page_ids)
        for page in self.pages:
            element_map = {element.element_id: element for element in page.elements}
            targets = [pair[0] for pair in page.action_targets]
            if len(targets) != len(set(targets)):
                raise InvalidFixtureError("duplicate action target in synthetic page")
            for element_id, target_page_id in page.action_targets:
                if element_id not in element_map or element_map[element_id].kind not in (ElementKind.BUTTON, ElementKind.LINK):
                    raise InvalidFixtureError("action target must reference a button or link element")
                if target_page_id not in known_pages:
                    raise InvalidFixtureError("action target must stay within this scenario")
        if not isinstance(self.text_values, tuple):
            raise InvalidFixtureError("text_values must be an immutable tuple")
        keys: set[str] = set()
        if any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not isinstance(pair[1], SyntheticText)
            for pair in self.text_values
        ):
            raise InvalidFixtureError("text_values entries must be (key, SyntheticText) pairs")
        for key, value in self.text_values:
            validate_synthetic_id(key, "fixture value key")
            if any(term in key.casefold() for term in _SECRET_TERMS):
                raise InvalidFixtureError("secret-like fixture value keys are forbidden")
            if key in keys or not isinstance(value, SyntheticText):
                raise InvalidFixtureError("fixture value keys must be unique and values must be SyntheticText")
            keys.add(key)

    def page(self, page_id: str) -> SyntheticPage:
        for page in self.pages:
            if page.page_id == page_id:
                return page
        raise InvalidFixtureError("page is not present in this synthetic scenario")

    def value(self, value_key: str) -> SyntheticText:
        for key, value in self.text_values:
            if key == value_key:
                return value
        raise InvalidFixtureError("value key is not present in this synthetic scenario")


@dataclass(frozen=True, slots=True)
class ScenarioCatalog:
    scenarios: tuple[SyntheticScenario, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.scenarios, tuple) or any(not isinstance(item, SyntheticScenario) for item in self.scenarios):
            raise InvalidFixtureError("catalog scenarios must be an immutable tuple of SyntheticScenario")
        ids = [scenario.scenario_id for scenario in self.scenarios]
        if not self.scenarios or len(ids) != len(set(ids)):
            raise InvalidFixtureError("catalog must contain uniquely identified scenarios")

    def scenario(self, scenario_id: str) -> SyntheticScenario:
        for scenario in self.scenarios:
            if scenario.scenario_id == scenario_id:
                return scenario
        raise InvalidFixtureError("scenario is not in the synthetic catalog")


@dataclass(frozen=True, slots=True)
class ElementSnapshot:
    element_id: str
    kind: ElementKind
    label: str
    filled_value_key: str | None = None


@dataclass(frozen=True, slots=True)
class PageSnapshot:
    scenario_id: str
    page_id: str
    title: str
    elements: tuple[ElementSnapshot, ...]
    state: BrowserState
    event_number: int


@dataclass(frozen=True, slots=True)
class SyntheticEvidence:
    evidence_id: str
    scenario_id: str
    page_id: str
    event_number: int
    element_ids: tuple[str, ...]
    synthetic: bool = True


@dataclass(frozen=True, slots=True)
class SessionCheckpoint:
    """In-memory synthetic workflow checkpoint; contains no browser session data."""

    scenario_id: str
    state: BrowserState
    current_page_id: str | None
    filled_value_keys: tuple[tuple[str, str], ...]
    # (idempotency key, source page ID, element ID)
    action_records: tuple[tuple[str, str, str], ...]
    event_number: int


@runtime_checkable
class BrowserAdapter(Protocol):
    """Narrow interface; F3 currently provides only MockBrowserAdapter."""

    @property
    def state(self) -> BrowserState: ...

    def initialize(self) -> None: ...
    def navigate(self, target: str) -> PageSnapshot: ...
    def read_state(self) -> PageSnapshot: ...
    def find_element(self, element_id: str) -> ElementSnapshot: ...
    def fill_text(self, element_id: str, value_key: str) -> PageSnapshot: ...
    def perform_action(self, element_id: str, action_id: str) -> PageSnapshot: ...
    def capture_evidence(self) -> SyntheticEvidence: ...
    def checkpoint(self) -> SessionCheckpoint: ...
    def cancel(self) -> None: ...
    def close(self) -> None: ...
