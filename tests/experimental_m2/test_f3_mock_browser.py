"""F3 mock-only tests. This module must be run only under the approved sandbox."""

import unittest

from experimental.m2.f3 import (
    BrowserState,
    create_browser,
    ElementKind,
    ElementSpec,
    ExternalNavigationRejected,
    F3Coordinator,
    IdempotencyConflictError,
    InvalidFixtureError,
    InvalidTransitionError,
    OperationCancelledError,
    RecoveryRejectedError,
    SyntheticPage,
    SyntheticScenario,
    SyntheticText,
    TimeoutExceededError,
    UnsafeElementError,
)
from experimental.m2.f3.fixtures import sample_catalog


class F3MockBrowserTests(unittest.TestCase):
    def make_coordinator(self, timeout_ms: int = 1000) -> F3Coordinator:
        return F3Coordinator(sample_catalog(), "f3_demo", timeout_ms=timeout_ms)

    def test_navigation_is_fixture_only(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        for target in (
            "https://example.invalid/",
            "file:///tmp/fixture",
            "mock://fixture/welcome?redirect=https://example.invalid",
            "mock://fixture/unknown",
        ):
            with self.subTest(target=target), self.assertRaises((ExternalNavigationRejected, InvalidFixtureError)):
                coordinator.navigate(target)
        self.assertEqual(coordinator.state, BrowserState.READY)
        self.assertEqual(coordinator.navigate("mock://fixture/welcome").page_id, "welcome")

    def test_factory_exposes_only_fixed_mock_coordinator(self):
        coordinator = create_browser(sample_catalog(), "f3_demo")
        self.assertIsInstance(coordinator, F3Coordinator)
        self.assertEqual(coordinator.state, BrowserState.NEW)

    def test_fixture_flow_and_synthetic_evidence(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        first = coordinator.perform_action("continue_button", "continue-once")
        self.assertEqual(first.page_id, "details")
        filled = coordinator.fill_text("display_name", "fixture_name")
        self.assertEqual(filled.elements[0].filled_value_key, "fixture_name")
        second = coordinator.perform_action("finish_button", "finish-once")
        self.assertEqual(second.page_id, "complete")
        evidence = coordinator.capture_evidence()
        self.assertTrue(evidence.synthetic)
        self.assertEqual(evidence.page_id, "complete")

    def test_fill_accepts_only_fixture_value_keys(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        coordinator.perform_action("continue_button", "continue-once")
        with self.assertRaises(InvalidFixtureError):
            coordinator.fill_text("display_name", "SYNTHETIC:raw-data-is-not-a-key")

    def test_action_is_idempotent_and_conflicting_reuse_rejected(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        result = coordinator.perform_action("continue_button", "action-1")
        event_number = result.event_number
        replay = coordinator.perform_action("continue_button", "action-1")
        self.assertEqual(replay.event_number, event_number)
        with self.assertRaises(IdempotencyConflictError):
            coordinator.perform_action("finish_button", "action-1")

    def test_checkpoint_recovery_preserves_action_idempotence(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        coordinator.perform_action("continue_button", "continue-once")
        checkpoint = coordinator.checkpoint()
        recovered = F3Coordinator.recover(sample_catalog(), checkpoint)
        event_number = recovered.read_state().event_number
        replay = recovered.perform_action("continue_button", "continue-once")
        self.assertEqual(replay.event_number, event_number)
        self.assertEqual(replay.page_id, "details")

    def test_cannot_fill_action_or_secret_fields(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        with self.assertRaises(UnsafeElementError):
            coordinator.fill_text("continue_button", "fixture_name")
        with self.assertRaises(InvalidFixtureError):
            ElementSpec("password_field", ElementKind.TEXT_INPUT, "not allowed")
        with self.assertRaises(InvalidFixtureError):
            ElementSpec("secret_field", ElementKind.SECRET_INPUT, "secret")

    def test_timeouts_fail_closed(self):
        page = SyntheticPage("slow", "Synthetic slow page", simulated_cost_ms=20)
        scenario = SyntheticScenario("timeout_case", "slow", (page,))
        from experimental.m2.f3 import ScenarioCatalog

        catalog = ScenarioCatalog((scenario,))
        coordinator = F3Coordinator(catalog, "timeout_case", timeout_ms=10)
        coordinator.initialize()
        with self.assertRaises(TimeoutExceededError):
            coordinator.navigate("mock://fixture/slow")
        self.assertEqual(coordinator.state, BrowserState.FAILED)

    def test_cancel_and_close_are_idempotent(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.cancel()
        coordinator.cancel()
        self.assertEqual(coordinator.state, BrowserState.CANCELLED)
        with self.assertRaises(OperationCancelledError):
            coordinator.navigate("mock://fixture/welcome")
        coordinator.close()
        coordinator.close()
        self.assertEqual(coordinator.state, BrowserState.CLOSED)

    def test_recovery_restores_only_synthetic_checkpoint(self):
        coordinator = self.make_coordinator()
        coordinator.initialize()
        coordinator.navigate("mock://fixture/welcome")
        checkpoint = coordinator.checkpoint()
        recovered = F3Coordinator.recover(sample_catalog(), checkpoint)
        self.assertEqual(recovered.state, BrowserState.NAVIGATED)
        self.assertEqual(recovered.read_state().page_id, "welcome")

    def test_recovery_rejects_terminal_checkpoint(self):
        from experimental.m2.f3 import SessionCheckpoint

        checkpoint = SessionCheckpoint("f3_demo", BrowserState.CANCELLED, None, (), (), 2)
        with self.assertRaises(RecoveryRejectedError):
            F3Coordinator.recover(sample_catalog(), checkpoint)

    def test_recovery_rejects_unknown_page(self):
        from experimental.m2.f3 import SessionCheckpoint

        checkpoint = SessionCheckpoint("f3_demo", BrowserState.NAVIGATED, "outside", (), (), 2)
        with self.assertRaises(RecoveryRejectedError):
            F3Coordinator.recover(sample_catalog(), checkpoint)

    def test_state_transitions_require_initialization(self):
        coordinator = self.make_coordinator()
        with self.assertRaises(InvalidTransitionError):
            coordinator.read_state()
        coordinator.initialize()
        with self.assertRaises(InvalidTransitionError):
            coordinator.read_state()

    def test_fixture_values_must_be_marked_synthetic(self):
        from experimental.m2.f3 import ScenarioCatalog

        with self.assertRaises(InvalidFixtureError):
            SyntheticScenario("bad_fixture", "page", (SyntheticPage("page", "Page"),), (("value", "not synthetic"),))
        with self.assertRaises(InvalidFixtureError):
            SyntheticText("SYNTHETIC:")
        synthetic = SyntheticScenario(
            "good_fixture", "page", (SyntheticPage("page", "Page"),), (("value", SyntheticText("SYNTHETIC:only")),)
        )
        self.assertEqual(ScenarioCatalog((synthetic,)).scenario("good_fixture").value("value").value, "SYNTHETIC:only")


if __name__ == "__main__":
    unittest.main()
