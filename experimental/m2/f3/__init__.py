"""F3 simulated browser infrastructure; intentionally no real browser provider."""

from .contracts import (
    BrowserState,
    ElementNotFoundError,
    ElementKind,
    ElementSpec,
    ExternalNavigationRejected,
    F3Error,
    IdempotencyConflictError,
    InvalidFixtureError,
    InvalidTransitionError,
    OperationCancelledError,
    PageSnapshot,
    RecoveryRejectedError,
    ScenarioCatalog,
    SessionCheckpoint,
    SyntheticPage,
    SyntheticScenario,
    SyntheticText,
    TimeoutExceededError,
    UnsafeElementError,
)
from .coordinator import F3Coordinator
from .factory import create_browser
from .mock_browser import MockBrowserAdapter

__all__ = [
    "BrowserState",
    "create_browser",
    "ElementNotFoundError",
    "ElementKind",
    "ElementSpec",
    "ExternalNavigationRejected",
    "F3Coordinator",
    "F3Error",
    "IdempotencyConflictError",
    "InvalidFixtureError",
    "InvalidTransitionError",
    "MockBrowserAdapter",
    "OperationCancelledError",
    "PageSnapshot",
    "RecoveryRejectedError",
    "ScenarioCatalog",
    "SessionCheckpoint",
    "SyntheticPage",
    "SyntheticScenario",
    "SyntheticText",
    "TimeoutExceededError",
    "UnsafeElementError",
]
