"""F4/F5 authentication and activation workflow using synthetic providers only.

This module deliberately has no browser, HTTP, mailbox, secret, cookie, session,
or M1-store implementation. Values named ``*_ref`` are opaque fixture handles,
not secret material or personal identifiers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import re


_SYNTHETIC_ID = re.compile(r"^fixture:[a-z0-9][a-z0-9._:-]{0,79}$")


def _require_synthetic_id(value: str, field: str) -> None:
    if type(value) is not str or not _SYNTHETIC_ID.fullmatch(value):
        raise ValueError(f"{field} must be an opaque fixture identifier")


class AuthAction(str, Enum):
    CHECK_ONLY = "check_only"
    LOGIN = "login"
    REGISTER = "register"


class SyntheticProviderState(str, Enum):
    AUTHENTICATED = "authenticated"
    LOGIN_REQUIRED = "login_required"
    REGISTRATION_REQUIRED = "registration_required"
    MFA_REQUIRED = "mfa_required"
    CAPTCHA_REQUIRED = "captcha_required"
    CONSENT_REQUIRED = "consent_required"
    UNKNOWN = "unknown"
    FAILURE = "failure"


class AuthStatus(str, Enum):
    ALREADY_AUTHENTICATED = "already_authenticated"
    AUTHENTICATED = "authenticated"
    LOGIN_REQUIRED = "login_required"
    REGISTRATION_REQUIRED = "registration_required"
    AWAITING_ACTIVATION = "awaiting_activation"
    MANUAL_INTERVENTION_REQUIRED = "manual_intervention_required"
    UNKNOWN_EXTERNAL_RESULT = "unknown_external_result"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True, slots=True)
class SyntheticCandidate:
    candidate_ref: str
    intake_ref: str
    revision_ref: str
    profile_complete: bool
    synthetic: bool = True

    def __post_init__(self) -> None:
        for field in ("candidate_ref", "intake_ref", "revision_ref"):
            _require_synthetic_id(getattr(self, field), field)
        if type(self.profile_complete) is not bool or self.synthetic is not True:
            raise ValueError("candidate must be a complete synthetic fixture")


@dataclass(frozen=True, slots=True)
class AuthRequest:
    operation_ref: str
    candidate: SyntheticCandidate
    action: AuthAction
    credential_ref: str | None = None
    registration_consent: bool = False
    timeout_budget_ms: int = 5_000
    synthetic: bool = True

    def __post_init__(self) -> None:
        _require_synthetic_id(self.operation_ref, "operation_ref")
        if type(self.candidate) is not SyntheticCandidate or self.synthetic is not True:
            raise ValueError("authentication accepts only a synthetic candidate fixture")
        if not self.candidate.profile_complete:
            raise ValueError("incomplete candidate profile cannot enter the authentication workflow")
        if type(self.action) is not AuthAction:
            raise ValueError("action must be an AuthAction")
        if self.credential_ref is not None:
            _require_synthetic_id(self.credential_ref, "credential_ref")
        if type(self.registration_consent) is not bool:
            raise ValueError("registration_consent must be an explicit boolean")
        if type(self.timeout_budget_ms) is not int or not 1 <= self.timeout_budget_ms <= 60_000:
            raise ValueError("timeout budget is outside the synthetic workflow limit")


@dataclass(frozen=True, slots=True)
class SyntheticActivationMessage:
    message_ref: str
    candidate_ref: str
    sender_ref: str
    activation_ref: str
    received_at: datetime
    expires_at: datetime
    synthetic: bool = True

    def __post_init__(self) -> None:
        for field in ("message_ref", "candidate_ref", "sender_ref", "activation_ref"):
            _require_synthetic_id(getattr(self, field), field)
        if self.synthetic is not True:
            raise ValueError("only synthetic mailbox messages are accepted")
        if self.received_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("message timestamps must be timezone-aware")
        if self.expires_at <= self.received_at:
            raise ValueError("activation message must expire after receipt")


@dataclass(frozen=True, slots=True)
class AuthOutcome:
    operation_ref: str
    status: AuthStatus
    state_trace: tuple[str, ...]
    error_code: str | None = None
    candidate_ref: str = ""
    intake_ref: str = ""
    revision_ref: str = ""
    synthetic: bool = True


class SyntheticIdentityProvider:
    """Deterministic account-state fake; has no method capable of real I/O."""

    def __init__(
        self,
        initial_state: SyntheticProviderState,
        *,
        login_result: SyntheticProviderState = SyntheticProviderState.AUTHENTICATED,
        registration_result: SyntheticProviderState = SyntheticProviderState.REGISTRATION_REQUIRED,
        activation_result: SyntheticProviderState = SyntheticProviderState.AUTHENTICATED,
        simulated_cost_ms: int = 1,
    ) -> None:
        if any(type(state) is not SyntheticProviderState for state in (initial_state, login_result, registration_result, activation_result)):
            raise ValueError("provider states must use the closed synthetic enum")
        if type(simulated_cost_ms) is not int or simulated_cost_ms < 0:
            raise ValueError("simulated cost must be a non-negative integer")
        self._state = initial_state
        self._login_result = login_result
        self._registration_result = registration_result
        self._activation_result = activation_result
        self._simulated_cost_ms = simulated_cost_ms
        self._operations: dict[tuple[str, str], tuple[str, SyntheticProviderState]] = {}

    @property
    def simulated_cost_ms(self) -> int:
        return self._simulated_cost_ms

    def check_state(self) -> SyntheticProviderState:
        return self._state

    def login(self, operation_ref: str, candidate_ref: str, credential_ref: str) -> SyntheticProviderState:
        _require_synthetic_id(operation_ref, "operation_ref")
        _require_synthetic_id(candidate_ref, "candidate_ref")
        _require_synthetic_id(credential_ref, "credential_ref")
        binding_ref = f"{candidate_ref}|{credential_ref}"
        return self._run_idempotent(operation_ref, "login", binding_ref, self._login_result)

    def register(self, operation_ref: str, candidate_ref: str) -> SyntheticProviderState:
        _require_synthetic_id(operation_ref, "operation_ref")
        _require_synthetic_id(candidate_ref, "candidate_ref")
        return self._run_idempotent(operation_ref, "register", candidate_ref, self._registration_result)

    def verify_activation(self, operation_ref: str, activation_ref: str) -> SyntheticProviderState:
        _require_synthetic_id(operation_ref, "operation_ref")
        _require_synthetic_id(activation_ref, "activation_ref")
        return self._run_idempotent(operation_ref, "activate", activation_ref, self._activation_result)

    def _run_idempotent(
        self,
        operation_ref: str,
        action: str,
        binding_ref: str,
        result: SyntheticProviderState,
    ) -> SyntheticProviderState:
        key = (operation_ref, action)
        prior = self._operations.get(key)
        if prior is not None:
            if prior[0] != binding_ref:
                raise ValueError("synthetic idempotency key cannot be rebound to another fixture")
            return prior[1]
        self._operations[key] = (binding_ref, result)
        self._state = result
        return result


class SyntheticMailbox:
    """In-memory message fixture lookup; never opens a mailbox or URL."""

    def __init__(self, messages: tuple[SyntheticActivationMessage, ...]) -> None:
        if type(messages) is not tuple or any(type(item) is not SyntheticActivationMessage for item in messages):
            raise ValueError("mailbox fixtures must be an immutable tuple of synthetic messages")
        refs = [message.message_ref for message in messages]
        if len(refs) != len(set(refs)):
            raise ValueError("synthetic message references must be unique")
        self._messages = messages

    def activation_for(self, candidate_ref: str, now: datetime) -> SyntheticActivationMessage | None:
        _require_synthetic_id(candidate_ref, "candidate_ref")
        if now.tzinfo is None:
            raise ValueError("current time must be timezone-aware")
        matching = [
            message for message in self._messages
            if message.candidate_ref == candidate_ref
            and message.received_at <= now < message.expires_at
            and message.sender_ref == "fixture:sender:approved"
        ]
        if len(matching) != 1:
            return None
        return matching[0]


class AuthWorkflow:
    """Fail-closed F4/F5 coordinator over fixed synthetic providers."""

    def __init__(self, provider: SyntheticIdentityProvider, mailbox: SyntheticMailbox) -> None:
        if type(provider) is not SyntheticIdentityProvider or type(mailbox) is not SyntheticMailbox:
            raise TypeError("only the fixed synthetic F4/F5 providers are accepted")
        self._provider = provider
        self._mailbox = mailbox
        self._completed: dict[str, tuple[tuple[object, ...], AuthOutcome]] = {}
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def execute(self, request: AuthRequest, *, now: datetime) -> AuthOutcome:
        if type(request) is not AuthRequest:
            raise TypeError("request must be an immutable AuthRequest")
        if now.tzinfo is None:
            raise ValueError("workflow time must be timezone-aware")
        signature = (
            request.candidate.candidate_ref,
            request.candidate.intake_ref,
            request.candidate.revision_ref,
            request.action,
            request.credential_ref,
            request.registration_consent,
            request.timeout_budget_ms,
        )
        prior = self._completed.get(request.operation_ref)
        if prior is not None:
            if prior[0] != signature:
                raise ValueError("operation reference cannot be reused for a different auth request")
            return prior[1]

        trace = ["created", "profile_checked"]
        if self._cancelled:
            return self._finish(request, AuthStatus.CANCELLED, trace, "cancelled")
        elapsed = self._provider.simulated_cost_ms
        if elapsed > request.timeout_budget_ms:
            return self._finish(request, AuthStatus.TIMED_OUT, trace, "synthetic_timeout")

        state = self._provider.check_state()
        trace.append("auth_checked")
        if state is SyntheticProviderState.AUTHENTICATED:
            return self._finish(request, AuthStatus.ALREADY_AUTHENTICATED, trace)
        if state in {SyntheticProviderState.MFA_REQUIRED, SyntheticProviderState.CAPTCHA_REQUIRED, SyntheticProviderState.CONSENT_REQUIRED}:
            return self._finish(request, AuthStatus.MANUAL_INTERVENTION_REQUIRED, trace, state.value)
        if state is SyntheticProviderState.UNKNOWN:
            return self._finish(request, AuthStatus.UNKNOWN_EXTERNAL_RESULT, trace, "state_unknown")
        if state is SyntheticProviderState.FAILURE:
            return self._finish(request, AuthStatus.FAILED, trace, "provider_failure")
        if request.action is AuthAction.CHECK_ONLY:
            required_status = (
                AuthStatus.LOGIN_REQUIRED
                if state is SyntheticProviderState.LOGIN_REQUIRED
                else AuthStatus.REGISTRATION_REQUIRED
            )
            return self._finish(request, required_status, trace)
        if request.action is AuthAction.LOGIN:
            if state is SyntheticProviderState.REGISTRATION_REQUIRED or request.credential_ref is None:
                return self._finish(request, AuthStatus.REJECTED, trace, "login_precondition_failed")
            trace.append("login_submitted")
            result = self._provider.login(
                request.operation_ref,
                request.candidate.candidate_ref,
                request.credential_ref,
            )
            return self._map_result(request, trace, result)
        if request.action is AuthAction.REGISTER:
            if state is not SyntheticProviderState.REGISTRATION_REQUIRED:
                return self._finish(request, AuthStatus.REJECTED, trace, "registration_precondition_failed")
            if not request.registration_consent:
                return self._finish(request, AuthStatus.MANUAL_INTERVENTION_REQUIRED, trace, "registration_consent_required")
            trace.append("registration_submitted")
            result = self._provider.register(request.operation_ref, request.candidate.candidate_ref)
            if result is SyntheticProviderState.AUTHENTICATED:
                return self._finish(request, AuthStatus.AUTHENTICATED, trace)
            if result is not SyntheticProviderState.REGISTRATION_REQUIRED:
                return self._map_result(request, trace, result)
            trace.append("awaiting_activation")
            message = self._mailbox.activation_for(request.candidate.candidate_ref, now)
            if message is None:
                return self._finish(request, AuthStatus.MANUAL_INTERVENTION_REQUIRED, trace, "activation_missing_or_ambiguous")
            if message.received_at > now or message.candidate_ref != request.candidate.candidate_ref:
                return self._finish(request, AuthStatus.REJECTED, trace, "activation_binding_invalid")
            verified = self._provider.verify_activation(request.operation_ref, message.activation_ref)
            return self._map_result(request, trace, verified, awaiting=True)
        return self._finish(request, AuthStatus.REJECTED, trace, "action_not_supported")

    def _map_result(
        self,
        request: AuthRequest,
        trace: list[str],
        result: SyntheticProviderState,
        *,
        awaiting: bool = False,
    ) -> AuthOutcome:
        trace.append("provider_result")
        if result is SyntheticProviderState.AUTHENTICATED:
            return self._finish(request, AuthStatus.AUTHENTICATED, trace)
        if result in {SyntheticProviderState.MFA_REQUIRED, SyntheticProviderState.CAPTCHA_REQUIRED, SyntheticProviderState.CONSENT_REQUIRED}:
            return self._finish(request, AuthStatus.MANUAL_INTERVENTION_REQUIRED, trace, result.value)
        if result is SyntheticProviderState.UNKNOWN:
            return self._finish(request, AuthStatus.UNKNOWN_EXTERNAL_RESULT, trace, "result_unknown")
        if result is SyntheticProviderState.FAILURE:
            return self._finish(request, AuthStatus.FAILED, trace, "provider_failure")
        if awaiting:
            return self._finish(request, AuthStatus.AWAITING_ACTIVATION, trace, "activation_not_confirmed")
        return self._finish(request, AuthStatus.REJECTED, trace, "authentication_rejected")

    def _finish(self, request: AuthRequest, status: AuthStatus, trace: list[str], error_code: str | None = None) -> AuthOutcome:
        outcome = AuthOutcome(
            request.operation_ref,
            status,
            tuple(trace),
            error_code,
            request.candidate.candidate_ref,
            request.candidate.intake_ref,
            request.candidate.revision_ref,
        )
        self._completed[request.operation_ref] = outcome
        self._completed[request.operation_ref] = (
            (
                request.candidate.candidate_ref,
                request.candidate.intake_ref,
                request.candidate.revision_ref,
                request.action,
                request.credential_ref,
                request.registration_consent,
                request.timeout_budget_ms,
            ),
            outcome,
        )
        return outcome
