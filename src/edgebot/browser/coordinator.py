"""Deterministic F3 workflow coordinator over the fixed mock-only adapter."""

from __future__ import annotations

from .contracts import BrowserState, PageSnapshot, ScenarioCatalog, SessionCheckpoint, SyntheticEvidence
from .mock_browser import MockBrowserAdapter


class F3Coordinator:
    """Coordinates only a synthetic scenario; no real-provider injection exists."""

    def __init__(self, catalog: ScenarioCatalog, scenario_id: str, *, timeout_ms: int = 1000) -> None:
        self._browser = MockBrowserAdapter(catalog, scenario_id, timeout_ms=timeout_ms)

    @property
    def state(self) -> BrowserState:
        return self._browser.state

    def initialize(self) -> None:
        self._browser.initialize()

    def navigate(self, fixture_uri: str) -> PageSnapshot:
        return self._browser.navigate(fixture_uri)

    def read_state(self) -> PageSnapshot:
        return self._browser.read_state()

    def find_element(self, element_id: str):
        return self._browser.find_element(element_id)

    def fill_text(self, element_id: str, value_key: str) -> PageSnapshot:
        return self._browser.fill_text(element_id, value_key)

    def perform_action(self, element_id: str, action_id: str) -> PageSnapshot:
        return self._browser.perform_action(element_id, action_id)

    def capture_evidence(self) -> SyntheticEvidence:
        return self._browser.capture_evidence()

    def checkpoint(self) -> SessionCheckpoint:
        return self._browser.checkpoint()

    @classmethod
    def recover(cls, catalog: ScenarioCatalog, checkpoint: SessionCheckpoint, *, timeout_ms: int = 1000):
        instance = cls.__new__(cls)
        instance._browser = MockBrowserAdapter.recover(catalog, checkpoint, timeout_ms=timeout_ms)
        return instance

    def cancel(self) -> None:
        self._browser.cancel()

    def close(self) -> None:
        self._browser.close()
