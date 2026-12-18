"""End-to-end synthetic MVP orchestration; no operational adapter is selectable."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from experimental.m2.f3 import create_browser
from experimental.m2.f3.fixtures import sample_catalog

from .application_flow import (
    ApplicationAuthorization,
    ApplicationRecord,
    MatchPolicy,
    MvpApplicationCoordinator,
    SequentialSyntheticPipeline,
    SyntheticApplicant,
    SyntheticPlatformBatch,
)
from .auth_flow import AuthOutcome, AuthRequest, AuthStatus, AuthWorkflow


@dataclass(frozen=True, slots=True)
class MvpRunReport:
    operation_ref: str
    auth_outcome: AuthOutcome
    applications: tuple[ApplicationRecord, ...]
    browser_evidence_ref: str
    synthetic: bool = True
    platform_batches: tuple[SyntheticPlatformBatch, ...] = ()


class ExperimentalMvpRunner:
    """Compose the F3 simulator, F4/F5 fake auth and M3/M4 fake pipeline."""

    def __init__(self, auth: AuthWorkflow, applications: MvpApplicationCoordinator | SequentialSyntheticPipeline) -> None:
        if type(auth) is not AuthWorkflow or type(applications) not in {MvpApplicationCoordinator, SequentialSyntheticPipeline}:
            raise TypeError("only the fixed experimental coordinators are accepted")
        self._auth = auth
        self._applications = applications

    def run(
        self,
        auth_request: AuthRequest,
        applicant: SyntheticApplicant,
        authorization: ApplicationAuthorization,
        match_policy: MatchPolicy,
        platform_order: tuple[str, ...],
        *,
        now: datetime,
    ) -> MvpRunReport:
        if (auth_request.candidate.candidate_ref, auth_request.candidate.intake_ref, auth_request.candidate.revision_ref) != (
            applicant.candidate_ref,
            applicant.intake_ref,
            applicant.revision_ref,
        ):
            raise PermissionError("MVP run candidate, intake and resume revision must match")
        if now.tzinfo is None:
            raise ValueError("MVP run time must be timezone-aware")

        browser = create_browser(sample_catalog(), "f3_demo")
        try:
            browser.initialize()
            browser.navigate("mock://fixture/welcome")
            browser.perform_action("continue_button", "mvp-continue")
            browser.fill_text("display_name", "fixture_name")
            browser.perform_action("finish_button", "mvp-finish")
            browser_evidence = browser.capture_evidence()
            auth_outcome = self._auth.execute(auth_request, now=now)
            applications: tuple[ApplicationRecord, ...] = ()
            platform_batches: tuple[SyntheticPlatformBatch, ...] = ()
            if auth_outcome.status in {AuthStatus.AUTHENTICATED, AuthStatus.ALREADY_AUTHENTICATED}:
                if isinstance(self._applications, SequentialSyntheticPipeline):
                    platform_batches = self._applications.run(
                        applicant, auth_outcome, authorization, match_policy, platform_order,
                        now=now, operation_prefix=auth_request.operation_ref,
                    )
                    applications = tuple(item for batch in platform_batches for item in batch.outcomes)
                else:
                    applications = self._applications.run(
                        applicant,
                        auth_outcome,
                        authorization,
                        match_policy,
                        platform_order,
                        now=now,
                        operation_prefix=auth_request.operation_ref,
                    )
            return MvpRunReport(
                auth_request.operation_ref,
                auth_outcome,
                applications,
                browser_evidence.evidence_id,
                platform_batches=platform_batches,
            )
        finally:
            browser.close()
