"""Synthetic F4/F5 fixtures; no person, account, or real message data."""

from datetime import datetime, timedelta, timezone

from .application_flow import (
    ApplicationAuthorization,
    MatchPolicy,
    SyntheticApplicant,
    SyntheticFeed,
    SyntheticJob,
    SyntheticJobProvider,
    SyntheticSubmitProvider,
)
from .auth_flow import SyntheticActivationMessage, SyntheticCandidate, SyntheticMailbox


def sample_candidate() -> SyntheticCandidate:
    return SyntheticCandidate(
        candidate_ref="fixture:candidate:alpha",
        intake_ref="fixture:intake:alpha",
        revision_ref="fixture:revision:alpha-v1",
        profile_complete=True,
    )


def sample_mailbox(now: datetime | None = None) -> SyntheticMailbox:
    timestamp = now or datetime(2030, 1, 1, tzinfo=timezone.utc)
    if timestamp.tzinfo is None:
        raise ValueError("fixture clock must be timezone-aware")
    message = SyntheticActivationMessage(
        message_ref="fixture:message:activation-1",
        candidate_ref="fixture:candidate:alpha",
        sender_ref="fixture:sender:approved",
        activation_ref="fixture:activation:one-shot-1",
        received_at=timestamp - timedelta(minutes=1),
        expires_at=timestamp + timedelta(minutes=5),
    )
    return SyntheticMailbox((message,))


def sample_application_stack(now: datetime | None = None):
    timestamp = now or datetime(2030, 1, 1, tzinfo=timezone.utc)
    applicant = SyntheticApplicant(
        candidate_ref="fixture:candidate:alpha",
        intake_ref="fixture:intake:alpha",
        revision_ref="fixture:revision:alpha-v1",
        skill_tags=frozenset({"react", "typescript", "javascript"}),
        application_answer_refs=(
            ("city", "fixture:value:city-remote", "fixture:evidence:profile-city", "supported"),
            ("work_mode", "fixture:value:remote", "fixture:evidence:profile-work-mode", "supported"),
            ("resume", "fixture:value:resume-artifact", "fixture:evidence:resume-artifact", "supported"),
        ),
        resume_artifact_ref="fixture:artifact:synthetic-resume",
        resume_size_bytes=4_096,
    )
    job = SyntheticJob(
        job_ref="fixture:job:frontend-001",
        platform_ref="fixture:platform:alpha",
        title="Synthetic frontend role",
        category_ref="fixture:category:engineering",
        location_ref="fixture:location:remote",
        work_mode="remote",
        salary_min=80_000,
        salary_max=120_000,
        required_skills=frozenset({"react", "typescript"}),
        application_form_fields=("city", "work_mode", "resume"),
    )
    excluded = SyntheticJob(
        job_ref="fixture:job:backend-002",
        platform_ref="fixture:platform:beta",
        title="Synthetic backend role",
        category_ref="fixture:category:engineering",
        location_ref="fixture:location:remote",
        work_mode="remote",
        salary_min=75_000,
        salary_max=110_000,
        required_skills=frozenset({"rust", "kubernetes"}),
        application_form_fields=("city", "work_mode", "resume"),
    )
    feeds = SyntheticJobProvider((
        SyntheticFeed("fixture:platform:alpha", (job,)),
        SyntheticFeed("fixture:platform:beta", (excluded,)),
    ))
    policy = MatchPolicy(
        required_skills=frozenset({"react", "typescript"}),
        minimum_score=75,
        allowed_locations=frozenset({"fixture:location:remote"}),
        allowed_work_modes=frozenset({"remote"}),
        salary_floor=70_000,
    )
    authorization = ApplicationAuthorization(
        authorization_ref="fixture:authorization:beta",
        approver_ref="fixture:approver:synthetic",
        allowed_platforms=frozenset({"fixture:platform:alpha", "fixture:platform:beta"}),
        allowed_categories=frozenset({"fixture:category:engineering"}),
        allowed_locations=frozenset({"fixture:location:remote"}),
        allowed_work_modes=frozenset({"remote"}),
        minimum_match_score=75,
        daily_limit=2,
        total_limit=3,
        valid_from=timestamp - timedelta(days=1),
        valid_until=timestamp + timedelta(days=1),
        allowed_actions=frozenset({"discover", "evaluate", "prepare", "submit_simulated"}),
        salary_floor=70_000,
        salary_ceiling=150_000,
    )
    return applicant, feeds, policy, authorization, SyntheticSubmitProvider()
