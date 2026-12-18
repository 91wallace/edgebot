"""Explicit fail-closed API/navigation/GUI/human route selection."""

import unittest

from experimental.mvp.task_executor import ExecutionCancelled, ExecutionRoute, RouteFailure, TaskExecutionRouter


class TaskExecutionRouterTests(unittest.TestCase):
    def test_api_success_has_priority(self):
        called = []
        result = TaskExecutionRouter().execute(api=lambda: called.append("api") or "ok",
            navigation=lambda: called.append("navigation") or "wrong",
            gui_fallback=lambda _reason: called.append("gui") or "wrong",
            human_intervention=lambda _reason: called.append("human") or "wrong",
            authorized=True, gui_compatible=True)
        self.assertEqual(result.route, ExecutionRoute.API)
        self.assertEqual(result.value, "ok")
        self.assertEqual(called, ["api"])

    def test_typed_api_and_navigation_failures_select_compatible_gui(self):
        received = []
        def failed_api():
            raise RouteFailure("temporarily_unavailable", retryable=True)
        def failed_navigation():
            raise RouteFailure("navigation_failed", retryable=True)
        result = TaskExecutionRouter().execute(api=failed_api, navigation=failed_navigation,
            gui_fallback=lambda reason: received.append(reason) or "gui-result",
            human_intervention=lambda reason: "human:" + reason,
            authorized=True, gui_compatible=True)
        self.assertEqual(result.route, ExecutionRoute.GUI_FALLBACK)
        self.assertEqual(result.value, "gui-result")
        self.assertEqual(received, ["navigation_failed"])
        self.assertEqual(result.attempts, ("api", "navigation", "gui_fallback"))

    def test_prohibition_revocation_and_unknown_errors_never_activate_gui(self):
        called = []
        def prohibited():
            raise RouteFailure("automation_prohibited", retryable=True, prohibited=True)
        result = TaskExecutionRouter().execute(api=prohibited, navigation=None,
            gui_fallback=lambda _reason: called.append("gui"),
            human_intervention=lambda reason: called.append(reason) or "paused",
            authorized=True, gui_compatible=True)
        self.assertEqual(result.route, ExecutionRoute.HUMAN)
        self.assertEqual(result.reason, "automation_prohibited")
        self.assertEqual(called, ["automation_prohibited"])

        called.clear()
        result = TaskExecutionRouter().execute(api=lambda: (_ for _ in ()).throw(RuntimeError("unknown")),
            navigation=None, gui_fallback=lambda _reason: called.append("gui"),
            human_intervention=lambda reason: called.append(reason) or "paused",
            authorized=True, gui_compatible=True)
        self.assertEqual(result.route, ExecutionRoute.HUMAN)
        self.assertEqual(result.reason, "unclassified_failure")
        self.assertEqual(called, ["unclassified_failure"])

    def test_unauthorized_or_incompatible_tasks_go_to_human(self):
        called = []
        for authorized, compatible in ((False, True), (True, False)):
            result = TaskExecutionRouter().execute(api=None, navigation=None,
                gui_fallback=lambda _reason: called.append("gui"),
                human_intervention=lambda reason: called.append(reason) or "paused",
                authorized=authorized, gui_compatible=compatible)
            self.assertEqual(result.route, ExecutionRoute.HUMAN)
        self.assertEqual(called, ["task_not_authorized", "no_route_attempted"])

    def test_cancellation_escapes_without_fallback_or_human_intervention(self):
        with self.assertRaises(ExecutionCancelled):
            TaskExecutionRouter().execute(
                api=lambda: (_ for _ in ()).throw(ExecutionCancelled()),
                navigation=lambda: self.fail("navigation after cancellation"),
                gui_fallback=lambda _reason: self.fail("GUI after cancellation"),
                human_intervention=lambda _reason: self.fail("human route after cancellation"),
                authorized=True, gui_compatible=True,
            )


if __name__ == "__main__":
    unittest.main()
