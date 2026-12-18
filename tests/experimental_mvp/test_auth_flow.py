"""Synthetic-only F4/F5 tests. Not part of the fixed F3 LEVEL E allowlist."""

from datetime import datetime, timezone
import unittest

from experimental.mvp.auth_flow import (
    AuthAction,
    AuthRequest,
    AuthStatus,
    AuthWorkflow,
    SyntheticIdentityProvider,
    SyntheticProviderState,
)
from experimental.mvp.fixtures import sample_candidate, sample_mailbox


class AuthWorkflowTests(unittest.TestCase):
    NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def request(self, action=AuthAction.REGISTER, *, consent=True, operation="fixture:operation:one"):
        return AuthRequest(
            operation_ref=operation,
            candidate=sample_candidate(),
            action=action,
            credential_ref="fixture:credential-ref:one" if action is AuthAction.LOGIN else None,
            registration_consent=consent,
        )

    def test_registration_activation_uses_only_the_synthetic_mailbox(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(SyntheticProviderState.REGISTRATION_REQUIRED),
            sample_mailbox(self.NOW),
        )
        result = workflow.execute(self.request(), now=self.NOW)
        self.assertEqual(result.status, AuthStatus.AUTHENTICATED)
        self.assertIn("awaiting_activation", result.state_trace)

    def test_registration_without_explicit_consent_stops_for_intervention(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(SyntheticProviderState.REGISTRATION_REQUIRED),
            sample_mailbox(self.NOW),
        )
        result = workflow.execute(self.request(consent=False), now=self.NOW)
        self.assertEqual(result.status, AuthStatus.MANUAL_INTERVENTION_REQUIRED)
        self.assertEqual(result.error_code, "registration_consent_required")

    def test_mfa_captcha_and_consent_challenges_never_auto_continue(self):
        for state in (
            SyntheticProviderState.MFA_REQUIRED,
            SyntheticProviderState.CAPTCHA_REQUIRED,
            SyntheticProviderState.CONSENT_REQUIRED,
        ):
            with self.subTest(state=state):
                workflow = AuthWorkflow(SyntheticIdentityProvider(state), sample_mailbox(self.NOW))
                result = workflow.execute(self.request(), now=self.NOW)
                self.assertEqual(result.status, AuthStatus.MANUAL_INTERVENTION_REQUIRED)

    def test_unknown_result_does_not_retry(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(
                SyntheticProviderState.LOGIN_REQUIRED,
                login_result=SyntheticProviderState.UNKNOWN,
            ),
            sample_mailbox(self.NOW),
        )
        request = self.request(AuthAction.LOGIN)
        first = workflow.execute(request, now=self.NOW)
        second = workflow.execute(request, now=self.NOW)
        self.assertEqual(first.status, AuthStatus.UNKNOWN_EXTERNAL_RESULT)
        self.assertIs(first, second)

    def test_expired_or_missing_activation_requires_intervention(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(SyntheticProviderState.REGISTRATION_REQUIRED),
            sample_mailbox(datetime(2029, 1, 1, tzinfo=timezone.utc)),
        )
        result = workflow.execute(self.request(), now=self.NOW)
        self.assertEqual(result.status, AuthStatus.MANUAL_INTERVENTION_REQUIRED)
        self.assertEqual(result.error_code, "activation_missing_or_ambiguous")

    def test_profile_and_references_must_be_synthetic_and_complete(self):
        candidate = sample_candidate()
        with self.assertRaises(ValueError):
            AuthRequest("fixture:operation:x", candidate, AuthAction.LOGIN, credential_ref="not-a-fixture")

    def test_operation_reference_cannot_be_reused_across_candidate_identity(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(SyntheticProviderState.LOGIN_REQUIRED),
            sample_mailbox(self.NOW),
        )
        original = self.request(AuthAction.LOGIN)
        workflow.execute(original, now=self.NOW)
        second_candidate = type(original.candidate)(
            "fixture:candidate:beta",
            "fixture:intake:beta",
            "fixture:revision:beta-v1",
            True,
        )
        rebound = AuthRequest(
            operation_ref=original.operation_ref,
            candidate=second_candidate,
            action=AuthAction.LOGIN,
            credential_ref=original.credential_ref,
        )
        with self.assertRaises(ValueError):
            workflow.execute(rebound, now=self.NOW)

    def test_operation_reference_cannot_be_reused_with_changed_timeout_budget(self):
        workflow = AuthWorkflow(
            SyntheticIdentityProvider(
                SyntheticProviderState.LOGIN_REQUIRED,
                simulated_cost_ms=10,
                login_result=SyntheticProviderState.UNKNOWN,
            ),
            sample_mailbox(self.NOW),
        )
        original = AuthRequest(
            "fixture:operation:timeout-binding",
            sample_candidate(),
            AuthAction.LOGIN,
            credential_ref="fixture:credential-ref:one",
            timeout_budget_ms=5,
        )
        workflow.execute(original, now=self.NOW)
        rebound = AuthRequest(
            original.operation_ref,
            original.candidate,
            original.action,
            credential_ref=original.credential_ref,
            timeout_budget_ms=20,
        )
        with self.assertRaises(ValueError):
            workflow.execute(rebound, now=self.NOW)

    def test_check_only_distinguishes_login_from_registration_required(self):
        for state, expected in (
            (SyntheticProviderState.LOGIN_REQUIRED, AuthStatus.LOGIN_REQUIRED),
            (SyntheticProviderState.REGISTRATION_REQUIRED, AuthStatus.REGISTRATION_REQUIRED),
        ):
            with self.subTest(state=state):
                workflow = AuthWorkflow(SyntheticIdentityProvider(state), sample_mailbox(self.NOW))
                result = workflow.execute(self.request(AuthAction.CHECK_ONLY), now=self.NOW)
                self.assertEqual(result.status, expected)


if __name__ == "__main__":
    unittest.main()
