"""Conformance tests for the owner-mandated AUTH-AUTO-001 lifecycle policy."""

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


class AuthAutoPolicyTests(unittest.TestCase):
    def test_valid_session_is_reused_without_another_login_attempt(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        provider = SyntheticIdentityProvider(SyntheticProviderState.AUTHENTICATED)
        workflow = AuthWorkflow(provider, sample_mailbox(now))
        request = AuthRequest("fixture:operation:auto", sample_candidate(), AuthAction.LOGIN,
                              credential_ref="fixture:credential:auto")

        result = workflow.execute(request, now=now)

        self.assertEqual(result.status, AuthStatus.ALREADY_AUTHENTICATED)
        self.assertEqual(result.state_trace, ("created", "profile_checked", "auth_checked"))
        self.assertEqual(provider._operations, {})


if __name__ == "__main__":
    unittest.main()
