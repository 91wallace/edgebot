"""Synthetic F11 sequencing checks; authored only, not authorized to run."""

from dataclasses import replace
from datetime import datetime, timezone
import unittest

from experimental.mvp.application_flow import (
    SequentialSyntheticPipeline,
    SyntheticFeed,
    SyntheticJobProvider,
    SyntheticApplicationStore,
)
from experimental.mvp.auth_flow import AuthAction, AuthRequest, AuthWorkflow, SyntheticIdentityProvider, SyntheticProviderState
from experimental.mvp.fixtures import sample_application_stack, sample_candidate, sample_mailbox


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def auth_outcome():
    workflow = AuthWorkflow(
        SyntheticIdentityProvider(SyntheticProviderState.AUTHENTICATED),
        sample_mailbox(NOW),
    )
    return workflow.execute(AuthRequest("fixture:operation:pipeline-auth", sample_candidate(), AuthAction.CHECK_ONLY), now=NOW)


class SequentialPipelineTests(unittest.TestCase):
    def test_pipeline_advances_from_exhausted_platform_to_next_fixture(self):
        applicant, feeds, policy, grant, submitter = sample_application_stack(NOW)
        suitable = replace(feeds.feeds[0].jobs[0], platform_ref="fixture:platform:wwr")
        catalog = SyntheticJobProvider((
            SyntheticFeed("fixture:platform:wwr", (suitable,)),
            SyntheticFeed("fixture:platform:nerdin", ()),
        ))
        grant = replace(grant, allowed_platforms=frozenset({"fixture:platform:nerdin", "fixture:platform:wwr"}))
        pipeline = SequentialSyntheticPipeline(catalog, SyntheticApplicationStore(), submitter)
        result = pipeline.run_roadmap_order(
            applicant, auth_outcome(), grant, policy,
            now=NOW, operation_prefix="fixture:run:sequence",
        )
        self.assertEqual([batch.discovered_count for batch in result], [0, 1])
        self.assertEqual([batch.platform_ref for batch in result], ["fixture:platform:nerdin", "fixture:platform:wwr"])
        self.assertEqual(result[1].outcomes[0].status.value, "submitted")

    def test_invalid_later_platform_is_rejected_before_any_platform_is_processed(self):
        applicant, feeds, policy, grant, submitter = sample_application_stack(NOW)
        store = SyntheticApplicationStore()
        pipeline = SequentialSyntheticPipeline(feeds, store, submitter)
        with self.assertRaises(ValueError):
            pipeline.run(
                applicant, auth_outcome(), grant, policy,
                ("fixture:platform:alpha", "fixture:platform:missing"),
                now=NOW, operation_prefix="fixture:run:invalid-sequence",
            )
        self.assertEqual(store.records(), ())

        unauthorized = replace(grant, allowed_platforms=frozenset({"fixture:platform:alpha"}))
        with self.assertRaises(PermissionError):
            pipeline.run(
                applicant, auth_outcome(), unauthorized, policy,
                ("fixture:platform:alpha", "fixture:platform:beta"),
                now=NOW, operation_prefix="fixture:run:unauthorized-sequence",
            )
        self.assertEqual(store.records(), ())

    def test_no_discovered_jobs_returns_empty_batches_without_submission(self):
        applicant, _, policy, grant, submitter = sample_application_stack(NOW)
        catalog = SyntheticJobProvider((SyntheticFeed("fixture:platform:empty", ()),))
        grant = replace(grant, allowed_platforms=frozenset({"fixture:platform:empty"}))
        store = SyntheticApplicationStore()
        pipeline = SequentialSyntheticPipeline(catalog, store, submitter)
        result = pipeline.run(
            applicant, auth_outcome(), grant, policy,
            ("fixture:platform:empty",), now=NOW, operation_prefix="fixture:run:empty",
        )
        self.assertEqual(result[0].discovered_count, 0)
        self.assertEqual(result[0].outcomes, ())
        self.assertEqual(store.records(), ())


if __name__ == "__main__":
    unittest.main()
