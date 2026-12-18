"""Deterministic synthetic property sequence against a separate reference model."""

from dataclasses import replace
from datetime import datetime, timezone
import random
import unittest

from experimental.mvp.application_flow import (
    ApplicationStatus,
    MvpApplicationCoordinator,
    SyntheticApplicationStore,
    SyntheticFeed,
    SyntheticJob,
    SyntheticJobProvider,
    SyntheticSubmitProvider,
)
from experimental.mvp.fixtures import sample_application_stack
from experimental.mvp.auth_flow import AuthAction, AuthRequest, AuthWorkflow, SyntheticIdentityProvider, SyntheticProviderState
from experimental.mvp.fixtures import sample_candidate, sample_mailbox
from .reference_model import expected_application_status, expected_score


class ReferenceModelProperties(unittest.TestCase):
    def test_seeded_job_decisions_match_independent_model_after_each_operation(self):
        seed = 20261111
        rng = random.Random(seed)
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        applicant, _, match_policy, authorization, submitter = sample_application_stack(now)
        store = SyntheticApplicationStore()
        skills = ("react", "typescript", "javascript", "rust", "kubernetes")
        operations = []

        for index in range(25):
            job_skills = frozenset(rng.sample(skills, rng.randint(0, 3)))
            location = rng.choice(("fixture:location:remote", "fixture:location:onsite"))
            mode = rng.choice(("remote", "hybrid", "onsite"))
            salary_min = rng.choice((70_000, 80_000, 100_000, 130_000, None))
            salary_max = rng.choice((110_000, 120_000, 140_000, None))
            category = rng.choice(("fixture:category:engineering", "fixture:category:other"))
            required_fields = frozenset(rng.choice(((), ("city",), ("work_authorization",))))
            if salary_min is not None and salary_max is not None and salary_min > salary_max:
                salary_min, salary_max = salary_max, salary_min
            job = SyntheticJob(
                job_ref=f"fixture:job:property-{index:02d}",
                platform_ref="fixture:platform:alpha",
                title=f"Synthetic property role {index}",
                category_ref=category,
                location_ref=location,
                work_mode=mode,
                salary_min=salary_min,
                salary_max=salary_max,
                required_skills=job_skills,
                application_form_fields=tuple(sorted(required_fields)),
            )
            feed = SyntheticJobProvider((SyntheticFeed("fixture:platform:alpha", (job,)),))
            coordinator = MvpApplicationCoordinator(store, feed, submitter)
            score = expected_score(applicant.skill_tags, job.required_skills, match_policy.required_skills)
            expected = expected_application_status(
                score=score,
                threshold=max(match_policy.minimum_score, authorization.minimum_match_score),
                category_allowed=job.category_ref in authorization.allowed_categories,
                location_allowed=job.location_ref in authorization.allowed_locations and job.location_ref in match_policy.allowed_locations,
                mode_allowed=job.work_mode in authorization.allowed_work_modes and job.work_mode in match_policy.allowed_work_modes,
                salary_min=job.salary_min,
                salary_max=job.salary_max,
                salary_floor=max(match_policy.salary_floor or 0, authorization.salary_floor or 0),
                salary_ceiling=authorization.salary_ceiling,
                required_fields=required_fields,
                supported_fields={field for field, _, _, state in applicant.application_answer_refs if state == "supported"},
            )
            operations.append((job.job_ref, tuple(sorted(job_skills)), location, mode, salary_min, salary_max, expected))
            auth_workflow = AuthWorkflow(
                SyntheticIdentityProvider(SyntheticProviderState.AUTHENTICATED),
                sample_mailbox(now),
            )
            auth_outcome = auth_workflow.execute(
                AuthRequest(f"fixture:operation:property-{index:02d}", sample_candidate(), AuthAction.CHECK_ONLY),
                now=now,
            )
            result = coordinator.run(
                applicant,
                auth_outcome,
                authorization,
                match_policy,
                ("fixture:platform:alpha",),
                now=now,
                operation_prefix=f"fixture:run:property-{index:02d}",
            )
            observed = result[0].status.value
            self.assertEqual(observed, expected, f"seed={seed}; step={index}; op={operations[-1]!r}")
            self.assertEqual(store.records()[-1].status, ApplicationStatus(observed))


if __name__ == "__main__":
    unittest.main()
