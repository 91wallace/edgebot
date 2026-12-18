"""Explicit route selection for an authorized operation with safe GUI contingency.

This policy layer has no browser dependency. Its GUI callback must use the
existing GuiInteractionSession and its persisted HumanTaskStore checkpoint.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Generic, TypeVar


T = TypeVar("T")


class ExecutionRoute(str, Enum):
    API = "api"
    NAVIGATION = "navigation"
    GUI_FALLBACK = "gui_fallback"
    HUMAN = "human_intervention"


class RouteFailure(RuntimeError):
    """Typed, non-sensitive reason that a route cannot complete the operation."""

    def __init__(self, category: str, *, retryable: bool, prohibited: bool = False):
        allowed = {"temporarily_unavailable", "unsupported_operation", "navigation_failed",
                   "authentication_required", "security_challenge", "automation_prohibited",
                   "ambiguous_result"}
        if category not in allowed or type(retryable) is not bool or type(prohibited) is not bool:
            raise ValueError("invalid route failure classification")
        self.category = category
        self.retryable = retryable
        self.prohibited = prohibited or category == "automation_prohibited"
        super().__init__(category)


class ExecutionCancelled(RuntimeError):
    """Explicit cancellation must escape routing instead of becoming fallback."""


@dataclass(frozen=True, slots=True)
class RouteResult(Generic[T]):
    route: ExecutionRoute
    value: T | None
    reason: str
    attempts: tuple[str, ...]


class TaskExecutionRouter:
    """Choose API → conventional navigation → GUI → human, failing closed.

    GUI is reached only after a typed, retryable route failure, explicit task
    authorization, explicit compatibility, and no platform/tool prohibition.
    Unknown exceptions are never treated as a fallback signal.
    """

    def execute(self, *, api: Callable[[], T] | None,
                navigation: Callable[[], T] | None,
                gui_fallback: Callable[[str], T] | None,
                human_intervention: Callable[[str], T],
                authorized: bool, gui_compatible: bool,
                prohibited: bool = False) -> RouteResult[T]:
        if type(authorized) is not bool or type(gui_compatible) is not bool or type(prohibited) is not bool:
            raise TypeError("route authorization flags must be booleans")
        attempts: list[str] = []
        if not authorized:
            attempts.append(ExecutionRoute.HUMAN.value)
            return RouteResult(ExecutionRoute.HUMAN, human_intervention("task_not_authorized"),
                               "task_not_authorized", tuple(attempts))
        last_reason = "no_route_attempted"
        for route, callback in ((ExecutionRoute.API, api), (ExecutionRoute.NAVIGATION, navigation)):
            if callback is None:
                continue
            attempts.append(route.value)
            try:
                return RouteResult(route, callback(), "completed", tuple(attempts))
            except RouteFailure as exc:
                last_reason = exc.category
                if exc.prohibited or not exc.retryable:
                    break
            except ExecutionCancelled:
                raise
            except Exception:
                # A non-classified failure may reflect a security or programming
                # condition; never turn it into permission to use another surface.
                last_reason = "unclassified_failure"
                break
        if (last_reason not in {"temporarily_unavailable",
                                "unsupported_operation", "navigation_failed"}
                or prohibited):
            attempts.append(ExecutionRoute.HUMAN.value)
            return RouteResult(ExecutionRoute.HUMAN,
                human_intervention(last_reason if not prohibited else "automation_prohibited"),
                last_reason if not prohibited else "automation_prohibited", tuple(attempts))
        if not gui_compatible or gui_fallback is None:
            attempts.append(ExecutionRoute.HUMAN.value)
            return RouteResult(ExecutionRoute.HUMAN, human_intervention(last_reason),
                               last_reason, tuple(attempts))
        attempts.append(ExecutionRoute.GUI_FALLBACK.value)
        try:
            return RouteResult(ExecutionRoute.GUI_FALLBACK, gui_fallback(last_reason),
                               last_reason, tuple(attempts))
        except RouteFailure as exc:
            attempts.append(ExecutionRoute.HUMAN.value)
            return RouteResult(ExecutionRoute.HUMAN,
                human_intervention(exc.category), exc.category, tuple(attempts))
        except Exception:
            attempts.append(ExecutionRoute.HUMAN.value)
            return RouteResult(ExecutionRoute.HUMAN,
                human_intervention("gui_fallback_failed"), "gui_fallback_failed", tuple(attempts))

