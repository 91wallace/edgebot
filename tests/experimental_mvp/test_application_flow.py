"""Synthetic-only M3/M4 application-flow checks using fixture data."""

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import unittest

from experimental.mvp.application_flow import (
    ApplicationRecord,
    ApplicationStatus,
    MvpApplicationCoordinator,
    SubmissionResult,
    SyntheticApplicationStore,
    SyntheticFeed,
    SyntheticJobProvider,
    SyntheticSubmitProvider,
)
from experimental.mvp.auth_flow import (
    AuthAction,
    AuthRequest,
    AuthWorkflow,
    SyntheticIdentityProvider,
    SyntheticProviderState,
)
from experimental.mvp.fixtures import sample_application_stack, sample_candidate, sample_mailbox
from experimental.mvp.runner import ExperimentalMvpRunner


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def authenticated_outcome():
    workflow = AuthWorkflow(
        SyntheticIdentityProvider(SyntheticProviderState.AUTHENTICATED),
        sample_mailbox(NOW),
    )
    return workflow.execute(
        AuthRequest("fixture:operation:auth", sample_candidate(), AuthAction.CHECK_ONLY),
        now=NOW,
    )


class ApplicationFlowTests(unittest.TestCase):
    def test_synthetic_end_to_end_match_submit_evidence_and_deduplicate(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        store = SyntheticApplicationStore()
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        result = coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha", "fixture:platform:beta"),
            now=NOW, operation_prefix="fixture:run:demo",
        )
        self.assertEqual([item.status for item in result], [ApplicationStatus.SUBMITTED, ApplicationStatus.REJECTED])
        self.assertEqual(len(store.evidence()), 1)
        self.assertEqual(store.evidence()[0].wizard_steps, (1, 2, 3))
        replay = coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha", "fixture:platform:beta"),
            now=NOW, operation_prefix="fixture:run:demo",
        )
        self.assertEqual(replay, result)
        self.assertEqual(len(store.evidence()), 1)
        restored = SyntheticApplicationStore.restore(store.snapshot())
        self.assertEqual(restored.records(), store.records())
        self.assertEqual(restored.evidence(), store.evidence())

    def test_authentication_from_another_revision_is_rejected(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        altered = replace(applicant, revision_ref="fixture:revision:alpha-v2")
        coordinator = MvpApplicationCoordinator(SyntheticApplicationStore(), jobs, submitter)
        with self.assertRaises(PermissionError):
            coordinator.run(
                altered, authenticated_outcome(), authorization, match_policy,
                ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:mismatch",
            )

        store = SyntheticApplicationStore()
        store.register_profile(applicant)
        newer = replace(applicant, revision_ref="fixture:revision:alpha-v2")
        store.associate_profile_revision(newer, expected_current_revision_ref=applicant.revision_ref)
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        with self.assertRaises(PermissionError):
            coordinator.run(
                applicant, authenticated_outcome(), authorization, match_policy,
                ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:stale-current",
            )
        self.assertEqual(store.records(), ())

    def test_unknown_legal_answer_requires_human_and_is_not_submitted(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        legal_job = replace(
            next(job for job in applicant_jobs(jobs) if job.job_ref == "fixture:job:frontend-001"),
            application_form_fields=("work_authorization",),
        )
        legal_applicant = replace(
            applicant,
            application_answer_refs=applicant.application_answer_refs + (
                ("work_authorization", "fixture:value:unknown", "fixture:evidence:insufficient", "unknown"),
            ),
        )
        legal_feeds = SyntheticJobProvider((SyntheticFeed("fixture:platform:alpha", (legal_job,)),))
        store = SyntheticApplicationStore()
        coordinator = MvpApplicationCoordinator(store, legal_feeds, submitter)
        results = coordinator.run(
            legal_applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:legal",
        )
        self.assertEqual(results[0].status, ApplicationStatus.NEEDS_HUMAN)
        self.assertEqual(store.evidence(), ())

    def test_interrupted_submission_recovers_to_unknown_without_resend(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        job = jobs._feeds[0].jobs[0]
        key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
        store = SyntheticApplicationStore()
        prepared = ApplicationRecord(
            applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
            job.platform_ref, job.job_ref, ApplicationStatus.PREPARED, 100,
        )
        store.put_if_absent(key, prepared)
        store.replace(key, replace(prepared, status=ApplicationStatus.SUBMITTING))
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        recovered = coordinator.recover_inflight()
        self.assertEqual(recovered[0].status, ApplicationStatus.OUTCOME_UNKNOWN)
        again = coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:recovery",
        )
        self.assertEqual(again[0].status, ApplicationStatus.OUTCOME_UNKNOWN)
        self.assertEqual(store.evidence(), ())

    def test_salary_scope_and_revocation_are_fail_closed(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        store = SyntheticApplicationStore()
        store.revoke(authorization.authorization_ref)
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        with self.assertRaises(PermissionError):
            coordinator.run(
                applicant, authenticated_outcome(), authorization, match_policy,
                ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:revoked",
            )

        expired = replace(authorization, authorization_ref="fixture:authorization:expired", valid_until=NOW)
        with self.assertRaises(PermissionError):
            MvpApplicationCoordinator(SyntheticApplicationStore(), jobs, submitter).run(
                applicant, authenticated_outcome(), expired, match_policy,
                ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:expired",
            )

        first_job = jobs.feeds[0].jobs[0]
        second_job = replace(first_job, job_ref="fixture:job:frontend-second", platform_ref="fixture:platform:beta")
        eligible_jobs = SyntheticJobProvider((
            SyntheticFeed("fixture:platform:alpha", (first_job,)),
            SyntheticFeed("fixture:platform:beta", (second_job,)),
        ))
        limited = replace(
            authorization,
            authorization_ref="fixture:authorization:one-slot",
            daily_limit=1,
            total_limit=1,
        )
        limited_results = MvpApplicationCoordinator(SyntheticApplicationStore(), eligible_jobs, submitter).run(
            applicant, authenticated_outcome(), limited, match_policy,
            ("fixture:platform:alpha", "fixture:platform:beta"),
            now=NOW, operation_prefix="fixture:run:one-slot",
        )
        self.assertEqual([item.status for item in limited_results], [ApplicationStatus.SUBMITTED, ApplicationStatus.REJECTED])
        self.assertEqual(limited_results[1].reason_code, "authorization_limit_reached")

    def test_simulated_unknown_submit_is_not_retried(self):
        applicant, jobs, match_policy, authorization, _ = sample_application_stack(NOW)
        job = jobs._feeds[0].jobs[0]
        digest = hashlib.sha256(f"fixture:run:unknown:{job.platform_ref}:{job.job_ref}".encode()).hexdigest()[:16]
        submitter = SyntheticSubmitProvider({f"fixture:submit:{digest}": SubmissionResult.UNKNOWN})
        store = SyntheticApplicationStore()
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        first = coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:unknown",
        )
        second = coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:unknown",
        )
        self.assertEqual(first[0].status, ApplicationStatus.OUTCOME_UNKNOWN)
        self.assertEqual(second, first)
        self.assertEqual(store.evidence(), ())

    def test_snapshot_rejects_daily_quota_counts_below_reserved_submissions(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        store = SyntheticApplicationStore()
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)
        coordinator.run(
            applicant, authenticated_outcome(), authorization, match_policy,
            ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:quota-snapshot",
        )
        snapshot = store.snapshot()
        data = json.loads(snapshot.payload)
        data["daily_counts"] = []
        malformed = type(snapshot)(json.dumps(data).encode("utf-8"))
        with self.assertRaises(ValueError):
            SyntheticApplicationStore.restore(malformed)

    def test_failure_before_atomic_finalization_leaves_unknown_recoverable_state(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        store = SyntheticApplicationStore()
        coordinator = MvpApplicationCoordinator(store, jobs, submitter)

        def fail_finalize(*args, **kwargs):
            raise OSError("synthetic finalization fault")

        store.finalize_with_evidence = fail_finalize
        with self.assertRaises(OSError):
            coordinator.run(
                applicant, authenticated_outcome(), authorization, match_policy,
                ("fixture:platform:alpha",), now=NOW, operation_prefix="fixture:run:finalize-fault",
            )
        self.assertEqual(store.evidence(), ())
        self.assertEqual(store.records()[0].status, ApplicationStatus.SUBMITTING)
        recovered = MvpApplicationCoordinator(store, jobs, submitter).recover_inflight()
        self.assertEqual(recovered[0].status, ApplicationStatus.OUTCOME_UNKNOWN)
        self.assertEqual(store.evidence(), ())

    def test_full_synthetic_mvp_composes_browser_auth_discovery_and_application(self):
        applicant, jobs, match_policy, authorization, submitter = sample_application_stack(NOW)
        auth = AuthWorkflow(
            SyntheticIdentityProvider(SyntheticProviderState.AUTHENTICATED),
            sample_mailbox(NOW),
        )
        applications = MvpApplicationCoordinator(SyntheticApplicationStore(), jobs, submitter)
        runner = ExperimentalMvpRunner(auth, applications)
        request = AuthRequest(
            "fixture:operation:e2e",
            sample_candidate(),
            AuthAction.CHECK_ONLY,
        )
        report = runner.run(
            request,
            applicant,
            authorization,
            match_policy,
            ("fixture:platform:alpha",),
            now=NOW,
        )
        self.assertTrue(report.synthetic)
        self.assertEqual(report.auth_outcome.status.value, "already_authenticated")
        self.assertEqual(report.applications[0].status, ApplicationStatus.SUBMITTED)
        self.assertTrue(report.browser_evidence_ref.startswith("f3_demo-"))


def applicant_jobs(provider):
    """Test helper that reads only immutable synthetic fixture catalogues."""
    return tuple(job for feed in provider.feeds for job in feed.jobs)


if __name__ == "__main__":
    unittest.main()
