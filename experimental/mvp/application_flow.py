"""M3/M4 simulated discovery, matching, authorization and application flow.

The only execution provider is an in-memory deterministic fake. No URL, browser,
resume file, network feed or external application endpoint is accepted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
import hashlib
import json
import os
import re
from threading import Event, RLock

from .auth_flow import AuthOutcome, AuthStatus


_FIXTURE = re.compile(r"^fixture:[a-z0-9][a-z0-9._:-]{0,79}$")
_REASON = re.compile(r"^[a-z0-9_]{1,80}$")
F11_SYNTHETIC_PLATFORM_ORDER = (
    "fixture:platform:nerdin",
    "fixture:platform:wwr",
    "fixture:platform:remotive",
    "fixture:platform:hn-jobs",
)


def _json_object_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("snapshot contains a duplicate JSON key")
        result[key] = value
    return result


def _fixture_id(value: str, field: str) -> None:
    if type(value) is not str or not _FIXTURE.fullmatch(value):
        raise ValueError(f"{field} must be an opaque fixture identifier")


def score_skill_overlap(candidate_skills: frozenset[str], required_skills: frozenset[str]) -> int:
    """Shared deterministic skill-overlap score used by matching adapters."""
    if type(candidate_skills) is not frozenset or type(required_skills) is not frozenset:
        raise ValueError("matching skills must be immutable sets")
    if not required_skills:
        return 0
    return (len(candidate_skills & required_skills) * 100) // len(required_skills)


@dataclass(frozen=True, slots=True)
class SyntheticApplicant:
    candidate_ref: str
    intake_ref: str
    revision_ref: str
    skill_tags: frozenset[str]
    application_answer_refs: tuple[tuple[str, str, str, str], ...] = ()
    resume_artifact_ref: str | None = None
    resume_size_bytes: int = 0
    synthetic: bool = True

    def __post_init__(self) -> None:
        for field in ("candidate_ref", "intake_ref", "revision_ref"):
            _fixture_id(getattr(self, field), field)
        if type(self.skill_tags) is not frozenset or not self.skill_tags:
            raise ValueError("synthetic applicant requires immutable skill tags")
        if any(type(tag) is not str or not tag.strip() for tag in self.skill_tags):
            raise ValueError("skill tags must be non-empty strings")
        if type(self.application_answer_refs) is not tuple:
            raise ValueError("application answer references must be an immutable tuple")
        answer_fields: set[str] = set()
        for pair in self.application_answer_refs:
            if type(pair) is not tuple or len(pair) != 4:
                raise ValueError("application answers must be (field, value-ref, evidence-ref, evidence-state) tuples")
            field, value_ref, evidence_ref, evidence_state = pair
            if type(field) is not str or not field.strip() or field in answer_fields:
                raise ValueError("application answer field is invalid or duplicated")
            _fixture_id(value_ref, "application answer value reference")
            _fixture_id(evidence_ref, "application answer evidence reference")
            if type(evidence_state) is not str or evidence_state not in {"supported", "unknown", "insufficient", "contradictory"}:
                raise ValueError("application answer evidence state is outside the closed vocabulary")
            answer_fields.add(field)
        if self.resume_artifact_ref is not None:
            _fixture_id(self.resume_artifact_ref, "resume_artifact_ref")
        if type(self.resume_size_bytes) is not int or self.resume_size_bytes < 0 or self.resume_size_bytes > 512_000:
            raise ValueError("synthetic resume must be at most 500 KB")
        if (self.resume_artifact_ref is None) != (self.resume_size_bytes == 0):
            raise ValueError("resume reference and synthetic size must be supplied together")
        if self.synthetic is not True:
            raise ValueError("only synthetic applicants are supported")


@dataclass(frozen=True, slots=True)
class SyntheticJob:
    job_ref: str
    platform_ref: str
    title: str
    category_ref: str
    location_ref: str
    work_mode: str
    salary_min: int | None
    salary_max: int | None
    required_skills: frozenset[str]
    application_form_fields: tuple[str, ...]
    synthetic: bool = True

    def __post_init__(self) -> None:
        for field in ("job_ref", "platform_ref", "category_ref", "location_ref"):
            _fixture_id(getattr(self, field), field)
        if type(self.title) is not str or not self.title.strip():
            raise ValueError("synthetic job title must be meaningful text")
        if type(self.work_mode) is not str or self.work_mode not in {"remote", "hybrid", "onsite"}:
            raise ValueError("work_mode is outside the closed synthetic vocabulary")
        if self.salary_min is not None and (type(self.salary_min) is not int or self.salary_min < 0):
            raise ValueError("salary_min must be a non-negative integer or unknown")
        if self.salary_max is not None and (type(self.salary_max) is not int or self.salary_max < 0):
            raise ValueError("salary_max must be a non-negative integer or unknown")
        if self.salary_min is not None and self.salary_max is not None and self.salary_min > self.salary_max:
            raise ValueError("job salary interval is contradictory")
        if type(self.required_skills) is not frozenset or any(not isinstance(item, str) or not item.strip() for item in self.required_skills):
            raise ValueError("required_skills must be an immutable set of meaningful values")
        if type(self.application_form_fields) is not tuple or len(self.application_form_fields) != len(set(self.application_form_fields)):
            raise ValueError("application fields must be a unique immutable tuple")
        if any(type(item) is not str or not item.strip() for item in self.application_form_fields):
            raise ValueError("application field names must be meaningful text")
        if self.synthetic is not True:
            raise ValueError("only synthetic jobs are supported")


@dataclass(frozen=True, slots=True)
class SyntheticFeed:
    platform_ref: str
    jobs: tuple[SyntheticJob, ...]
    synthetic: bool = True

    def __post_init__(self) -> None:
        _fixture_id(self.platform_ref, "platform_ref")
        if type(self.jobs) is not tuple or any(type(job) is not SyntheticJob for job in self.jobs):
            raise ValueError("feed jobs must be a tuple of SyntheticJob")
        if any(job.platform_ref != self.platform_ref for job in self.jobs):
            raise ValueError("feed cannot contain jobs from another platform")
        refs = [job.job_ref for job in self.jobs]
        if len(refs) != len(set(refs)):
            raise ValueError("feed job references must be unique")
        if self.synthetic is not True:
            raise ValueError("only local synthetic feeds are supported")


@dataclass(frozen=True, slots=True)
class MatchPolicy:
    required_skills: frozenset[str]
    minimum_score: int
    allowed_locations: frozenset[str]
    allowed_work_modes: frozenset[str]
    salary_floor: int | None = None

    def __post_init__(self) -> None:
        if type(self.required_skills) is not frozenset or type(self.allowed_locations) is not frozenset or type(self.allowed_work_modes) is not frozenset:
            raise ValueError("matching policy collections must be immutable sets")
        if type(self.minimum_score) is not int or not 0 <= self.minimum_score <= 100:
            raise ValueError("minimum_score must be between 0 and 100")
        if self.salary_floor is not None and (type(self.salary_floor) is not int or self.salary_floor < 0):
            raise ValueError("salary_floor must be non-negative or unknown")


@dataclass(frozen=True, slots=True)
class ApplicationAuthorization:
    authorization_ref: str
    approver_ref: str
    allowed_platforms: frozenset[str]
    allowed_categories: frozenset[str]
    allowed_locations: frozenset[str]
    allowed_work_modes: frozenset[str]
    minimum_match_score: int
    daily_limit: int
    total_limit: int
    valid_from: datetime
    valid_until: datetime
    allowed_actions: frozenset[str]
    salary_floor: int | None = None
    salary_ceiling: int | None = None
    synthetic: bool = True

    def __post_init__(self) -> None:
        _fixture_id(self.authorization_ref, "authorization_ref")
        _fixture_id(self.approver_ref, "approver_ref")
        for field in ("allowed_platforms", "allowed_categories", "allowed_locations", "allowed_work_modes", "allowed_actions"):
            values = getattr(self, field)
            if type(values) is not frozenset or any(type(item) is not str or not item.strip() for item in values):
                raise ValueError(f"{field} must be an immutable set of meaningful values")
        if type(self.minimum_match_score) is not int or not 0 <= self.minimum_match_score <= 100:
            raise ValueError("authorization score must be in [0, 100]")
        if type(self.daily_limit) is not int or self.daily_limit < 0 or type(self.total_limit) is not int or self.total_limit < 0:
            raise ValueError("application limits must be non-negative integers")
        if self.salary_floor is not None and (type(self.salary_floor) is not int or self.salary_floor < 0):
            raise ValueError("salary floor must be non-negative or unknown")
        if self.salary_ceiling is not None and (type(self.salary_ceiling) is not int or self.salary_ceiling < 0):
            raise ValueError("salary ceiling must be non-negative or unknown")
        if self.salary_floor is not None and self.salary_ceiling is not None and self.salary_floor > self.salary_ceiling:
            raise ValueError("salary range is contradictory")
        if self.valid_from.tzinfo is None or self.valid_until.tzinfo is None or self.valid_until <= self.valid_from:
            raise ValueError("authorization validity interval must be aware and ordered")
        if not self.allowed_actions <= {"discover", "evaluate", "prepare", "submit_simulated"}:
            raise ValueError("authorization contains an unsupported action")
        if self.synthetic is not True:
            raise ValueError("experimental authorization must be synthetic")


class ApplicationStatus(str, Enum):
    DISCOVERED = "discovered"
    REJECTED = "rejected"
    SELECTED = "selected"
    PREPARED = "prepared"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NEEDS_HUMAN = "needs_human"
    CANCELLED = "cancelled"


class SubmissionResult(str, Enum):
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class SubmissionStartResult(str, Enum):
    STARTED = "started"
    REVOKED = "revoked"
    EXPIRED = "expired"
    LIMIT_REACHED = "limit_reached"
    STALE_PROFILE_REVISION = "stale_profile_revision"
    NOT_PREPARED = "not_prepared"


@dataclass(frozen=True, slots=True)
class ApplicationRecord:
    candidate_ref: str
    intake_ref: str
    revision_ref: str
    platform_ref: str
    job_ref: str
    status: ApplicationStatus
    match_score: int
    evidence_ref: str | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        for field in ("candidate_ref", "intake_ref", "revision_ref", "platform_ref", "job_ref"):
            _fixture_id(getattr(self, field), field)
        if type(self.status) is not ApplicationStatus:
            raise ValueError("application status must use the closed state enum")
        if type(self.match_score) is not int or not 0 <= self.match_score <= 100:
            raise ValueError("match score must be in [0, 100]")
        if self.evidence_ref is not None:
            _fixture_id(self.evidence_ref, "evidence_ref")
        if self.reason_code is not None and (type(self.reason_code) is not str or not _REASON.fullmatch(self.reason_code)):
            raise ValueError("reason code must be a redacted stable identifier")


@dataclass(frozen=True, slots=True)
class SyntheticEvidence:
    evidence_ref: str
    candidate_ref: str
    platform_ref: str
    job_ref: str
    status: str
    wizard_steps: tuple[int, ...] = (1, 2, 3)
    synthetic: bool = True

    def __post_init__(self) -> None:
        for field in ("evidence_ref", "candidate_ref", "platform_ref", "job_ref"):
            _fixture_id(getattr(self, field), field)
        if type(self.status) is not str or not _REASON.fullmatch(self.status):
            raise ValueError("evidence status must be a stable synthetic code")
        if self.wizard_steps != (1, 2, 3):
            raise ValueError("synthetic application evidence requires all three wizard steps")
        if self.synthetic is not True:
            raise ValueError("evidence must be synthetic")


@dataclass(frozen=True, slots=True)
class ApplicationStoreSnapshot:
    """Portable synthetic checkpoint bytes; persistence destination is caller-owned."""

    payload: bytes
    synthetic: bool = True

    def __post_init__(self) -> None:
        if type(self.payload) is not bytes or len(self.payload) > 2_000_000:
            raise ValueError("synthetic checkpoint must be bytes no larger than 2 MB")
        if self.synthetic is not True:
            raise ValueError("only synthetic checkpoint data is supported")


class SyntheticApplicationStore:
    """In-memory state adapter retained across coordinator recreation in tests."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str], ApplicationRecord] = {}
        self._evidence: dict[str, SyntheticEvidence] = {}
        self._daily_counts: dict[tuple[str, date], int] = {}
        self._total_counts: dict[str, int] = {}
        self._reserved_keys: dict[tuple[str, str, str], str] = {}
        self._reservation_days: dict[tuple[str, str, str], date] = {}
        self._revoked: set[str] = set()
        self._inflight_owners: dict[tuple[str, str, str], int] = {}
        self._profiles: dict[tuple[str, str], SyntheticApplicant] = {}
        self._current_profiles: dict[str, str] = {}
        self._lock = RLock()

    @property
    def requires_registered_profiles(self) -> bool:
        """Whether this adapter accepts applications only for registered revisions."""
        return False

    def _validate_profile_binding(self, record: ApplicationRecord) -> None:
        current_revision = self._current_profiles.get(record.candidate_ref)
        if current_revision is None:
            if self.requires_registered_profiles:
                raise ValueError("durable application records require a registered candidate profile")
            return
        profile = self._profiles.get((record.candidate_ref, record.revision_ref))
        if profile is None or profile.intake_ref != record.intake_ref:
            raise ValueError("application record does not match a registered candidate intake and revision")

    def get(self, key: tuple[str, str, str]) -> ApplicationRecord | None:
        with self._lock:
            return self._records.get(key)

    def put_if_absent(self, key: tuple[str, str, str], record: ApplicationRecord) -> bool:
        if type(record) is not ApplicationRecord or key != (record.candidate_ref, record.platform_ref, record.job_ref):
            raise ValueError("record identity does not match its application key")
        if record.status not in {
            ApplicationStatus.REJECTED,
            ApplicationStatus.SELECTED,
            ApplicationStatus.PREPARED,
            ApplicationStatus.NEEDS_HUMAN,
        }:
            raise ValueError("application record has no permitted initial state")
        with self._lock:
            self._validate_profile_binding(record)
            if key in self._records:
                return False
            self._records[key] = record
            return True

    def replace(self, key: tuple[str, str, str], record: ApplicationRecord) -> None:
        if type(record) is not ApplicationRecord or key != (record.candidate_ref, record.platform_ref, record.job_ref):
            raise ValueError("record identity does not match its application key")
        with self._lock:
            current = self._records.get(key)
            if current is None:
                raise KeyError("application record must be initialized before transition")
            if (current.intake_ref, current.revision_ref) != (record.intake_ref, record.revision_ref):
                raise ValueError("application transition cannot rebind intake or profile revision")
            self._validate_profile_binding(record)
            if not self._can_transition(current.status, record.status):
                raise ValueError("application lifecycle transition is not permitted")
            self._records[key] = record
            if current.status is ApplicationStatus.SUBMITTING and record.status is not ApplicationStatus.SUBMITTING:
                self._inflight_owners.pop(key, None)

    def transition_if_status(
        self,
        key: tuple[str, str, str],
        expected: ApplicationStatus,
        record: ApplicationRecord,
    ) -> bool:
        if type(record) is not ApplicationRecord or key != (record.candidate_ref, record.platform_ref, record.job_ref):
            raise ValueError("record identity does not match its application key")
        with self._lock:
            current = self._records.get(key)
            if current is None or current.status is not expected:
                return False
            if (current.intake_ref, current.revision_ref) != (record.intake_ref, record.revision_ref):
                raise ValueError("application transition cannot rebind intake or profile revision")
            self._validate_profile_binding(record)
            if not self._can_transition(current.status, record.status):
                raise ValueError("application lifecycle transition is not permitted")
            self._records[key] = record
            if current.status is ApplicationStatus.SUBMITTING and record.status is not ApplicationStatus.SUBMITTING:
                self._inflight_owners.pop(key, None)
            return True

    def finalize_with_evidence(
        self,
        key: tuple[str, str, str],
        record: ApplicationRecord,
        evidence: SyntheticEvidence,
    ) -> bool:
        if type(record) is not ApplicationRecord or type(evidence) is not SyntheticEvidence:
            raise TypeError("finalization requires immutable application and synthetic evidence records")
        if (
            key != (record.candidate_ref, record.platform_ref, record.job_ref)
            or record.status is not ApplicationStatus.SUBMITTED
            or record.evidence_ref != evidence.evidence_ref
            or (record.candidate_ref, record.platform_ref, record.job_ref)
            != (evidence.candidate_ref, evidence.platform_ref, evidence.job_ref)
        ):
            raise ValueError("submitted record and evidence do not share the same identity")
        with self._lock:
            current = self._records.get(key)
            if current is None or current.status is not ApplicationStatus.SUBMITTING:
                return False
            if (current.intake_ref, current.revision_ref) != (record.intake_ref, record.revision_ref):
                raise ValueError("application finalization cannot rebind intake or profile revision")
            self._validate_profile_binding(record)
            if not self._can_transition(current.status, record.status):
                raise ValueError("application lifecycle transition is not permitted")
            existing = self._evidence.get(evidence.evidence_ref)
            if existing is not None and existing != evidence:
                raise ValueError("evidence idempotency reference cannot be rebound")
            self._evidence[evidence.evidence_ref] = evidence
            self._records[key] = record
            self._inflight_owners.pop(key, None)
            return True

    @staticmethod
    def _can_transition(current: ApplicationStatus, target: ApplicationStatus) -> bool:
        permitted = {
            ApplicationStatus.PREPARED: {
                ApplicationStatus.SUBMITTING,
                ApplicationStatus.REJECTED,
                ApplicationStatus.CANCELLED,
                ApplicationStatus.NEEDS_HUMAN,
            },
            ApplicationStatus.SUBMITTING: {
                ApplicationStatus.SUBMITTED,
                ApplicationStatus.OUTCOME_UNKNOWN,
                ApplicationStatus.REJECTED,
                ApplicationStatus.CANCELLED,
            },
        }
        return target in permitted.get(current, set())

    def reserve_submission(
        self,
        key: tuple[str, str, str],
        authorization_ref: str,
        when: datetime,
        daily_limit: int,
        total_limit: int,
    ) -> bool:
        _fixture_id(authorization_ref, "authorization_ref")
        if when.tzinfo is None or type(daily_limit) is not int or daily_limit < 0 or type(total_limit) is not int or total_limit < 0:
            raise ValueError("submission reservation parameters are invalid")
        with self._lock:
            if authorization_ref in self._revoked:
                return False
            current = self._records.get(key)
            if current is None or current.status is not ApplicationStatus.PREPARED:
                return False
            prior_reservation = self._reserved_keys.get(key)
            if prior_reservation is not None:
                return prior_reservation == authorization_ref
            daily_key = (authorization_ref, when.date())
            daily = self._daily_counts.get(daily_key, 0)
            total = self._total_counts.get(authorization_ref, 0)
            if daily >= daily_limit or total >= total_limit:
                return False
            self._daily_counts[daily_key] = daily + 1
            self._total_counts[authorization_ref] = total + 1
            self._reserved_keys[key] = authorization_ref
            self._reservation_days[key] = when.date()
            return True

    def begin_submission(
        self,
        key: tuple[str, str, str],
        authorization_ref: str,
        when: datetime,
        valid_from: datetime,
        valid_until: datetime,
        daily_limit: int,
        total_limit: int,
        record: ApplicationRecord,
    ) -> SubmissionStartResult:
        """Atomically authorize, reserve quota, and persist the in-flight state."""
        _fixture_id(authorization_ref, "authorization_ref")
        if any(value.tzinfo is None for value in (when, valid_from, valid_until)) or valid_until <= valid_from:
            raise ValueError("submission authorization interval must be timezone-aware and ordered")
        if type(daily_limit) is not int or daily_limit < 0 or type(total_limit) is not int or total_limit < 0:
            raise ValueError("submission limits must be non-negative integers")
        if (
            type(record) is not ApplicationRecord
            or key != (record.candidate_ref, record.platform_ref, record.job_ref)
            or record.status is not ApplicationStatus.SUBMITTING
        ):
            raise ValueError("submission start requires a matching SUBMITTING record")
        with self._lock:
            if authorization_ref in self._revoked:
                return SubmissionStartResult.REVOKED
            if when < valid_from or when >= valid_until:
                return SubmissionStartResult.EXPIRED
            current = self._records.get(key)
            if current is None or current.status is not ApplicationStatus.PREPARED:
                return SubmissionStartResult.NOT_PREPARED
            if (current.intake_ref, current.revision_ref) != (record.intake_ref, record.revision_ref):
                raise ValueError("submission start cannot rebind intake or profile revision")
            self._validate_profile_binding(record)
            if (
                record.candidate_ref in self._current_profiles
                and self._current_profiles[record.candidate_ref] != record.revision_ref
            ):
                return SubmissionStartResult.STALE_PROFILE_REVISION
            if not self._can_transition(current.status, record.status):
                raise ValueError("application lifecycle transition is not permitted")
            prior_reservation = self._reserved_keys.get(key)
            if prior_reservation is not None:
                if prior_reservation != authorization_ref or key not in self._reservation_days:
                    return SubmissionStartResult.NOT_PREPARED
            else:
                daily_key = (authorization_ref, when.date())
                if (
                    self._daily_counts.get(daily_key, 0) >= daily_limit
                    or self._total_counts.get(authorization_ref, 0) >= total_limit
                ):
                    return SubmissionStartResult.LIMIT_REACHED
                self._daily_counts[daily_key] = self._daily_counts.get(daily_key, 0) + 1
                self._total_counts[authorization_ref] = self._total_counts.get(authorization_ref, 0) + 1
                self._reserved_keys[key] = authorization_ref
                self._reservation_days[key] = when.date()
            self._records[key] = record
            self._inflight_owners[key] = os.getpid()
            return SubmissionStartResult.STARTED

    def submission_owner_is_alive(self, key: tuple[str, str, str]) -> bool:
        """In-memory adapter has no durable process-ownership contract."""
        return False

    def counts(self, authorization_ref: str, when: datetime) -> tuple[int, int]:
        with self._lock:
            return (
                self._daily_counts.get((authorization_ref, when.date()), 0),
                self._total_counts.get(authorization_ref, 0),
            )

    def revoke(self, authorization_ref: str) -> None:
        _fixture_id(authorization_ref, "authorization_ref")
        with self._lock:
            self._revoked.add(authorization_ref)

    def is_revoked(self, authorization_ref: str) -> bool:
        with self._lock:
            return authorization_ref in self._revoked

    def records(self) -> tuple[ApplicationRecord, ...]:
        with self._lock:
            return tuple(self._records.values())

    def evidence(self) -> tuple[SyntheticEvidence, ...]:
        with self._lock:
            return tuple(self._evidence.values())

    def register_profile(self, profile: SyntheticApplicant) -> None:
        if type(profile) is not SyntheticApplicant:
            raise TypeError("profile storage accepts only immutable synthetic profiles")
        with self._lock:
            if profile.candidate_ref in self._current_profiles:
                raise ValueError("candidate already has an initial profile")
            if any(
                record.candidate_ref == profile.candidate_ref
                and (record.intake_ref, record.revision_ref) != (profile.intake_ref, profile.revision_ref)
                for record in self._records.values()
            ):
                raise ValueError("initial profile cannot retroactively claim an unbound application record")
            key = (profile.candidate_ref, profile.revision_ref)
            if key in self._profiles:
                raise ValueError("profile revision is already registered")
            self._profiles[key] = profile
            self._current_profiles[profile.candidate_ref] = profile.revision_ref

    def associate_profile_revision(
        self,
        profile: SyntheticApplicant,
        *,
        expected_current_revision_ref: str,
    ) -> None:
        if type(profile) is not SyntheticApplicant:
            raise TypeError("profile storage accepts only immutable synthetic profiles")
        _fixture_id(expected_current_revision_ref, "expected_current_revision_ref")
        with self._lock:
            current = self._current_profiles.get(profile.candidate_ref)
            if current is None:
                raise KeyError("candidate has no registered synthetic identity")
            if current != expected_current_revision_ref:
                raise ValueError("profile association does not match the current revision")
            if profile.revision_ref == current:
                raise ValueError("new profile revision must have a distinct reference")
            key = (profile.candidate_ref, profile.revision_ref)
            if key in self._profiles:
                raise ValueError("profile revision cannot be rebound")
            self._profiles[key] = profile
            self._current_profiles[profile.candidate_ref] = profile.revision_ref

    def read_current_profile(self, candidate_ref: str) -> SyntheticApplicant | None:
        _fixture_id(candidate_ref, "candidate_ref")
        with self._lock:
            revision_ref = self._current_profiles.get(candidate_ref)
            return None if revision_ref is None else self._profiles[(candidate_ref, revision_ref)]

    def read_profile_revision(self, candidate_ref: str, revision_ref: str) -> SyntheticApplicant | None:
        _fixture_id(candidate_ref, "candidate_ref")
        _fixture_id(revision_ref, "revision_ref")
        with self._lock:
            return self._profiles.get((candidate_ref, revision_ref))

    def profile_revisions(self, candidate_ref: str) -> tuple[SyntheticApplicant, ...]:
        _fixture_id(candidate_ref, "candidate_ref")
        with self._lock:
            return tuple(profile for (owner, _), profile in self._profiles.items() if owner == candidate_ref)

    def snapshot(self) -> ApplicationStoreSnapshot:
        with self._lock:
            data = {
                "schema_version": 3,
                "profiles": [
                    {
                        "candidate_ref": profile.candidate_ref,
                        "intake_ref": profile.intake_ref,
                        "revision_ref": profile.revision_ref,
                        "skill_tags": sorted(profile.skill_tags),
                        "application_answer_refs": [list(item) for item in profile.application_answer_refs],
                        "resume_artifact_ref": profile.resume_artifact_ref,
                        "resume_size_bytes": profile.resume_size_bytes,
                    }
                    for profile in self._profiles.values()
                ],
                "current_profiles": [[candidate, revision] for candidate, revision in self._current_profiles.items()],
                "records": [
                    {
                        "candidate_ref": item.candidate_ref,
                        "intake_ref": item.intake_ref,
                        "revision_ref": item.revision_ref,
                        "platform_ref": item.platform_ref,
                        "job_ref": item.job_ref,
                        "status": item.status.value,
                        "match_score": item.match_score,
                        "evidence_ref": item.evidence_ref,
                        "reason_code": item.reason_code,
                    }
                    for item in self._records.values()
                ],
                "evidence": [
                    {
                        "evidence_ref": item.evidence_ref,
                        "candidate_ref": item.candidate_ref,
                        "platform_ref": item.platform_ref,
                        "job_ref": item.job_ref,
                        "status": item.status,
                        "wizard_steps": list(item.wizard_steps),
                    }
                    for item in self._evidence.values()
                ],
                "daily_counts": [[key, when.isoformat(), value] for (key, when), value in self._daily_counts.items()],
                "total_counts": [[key, value] for key, value in self._total_counts.items()],
                "reserved_keys": [[list(key), value] for key, value in self._reserved_keys.items()],
                "reservation_days": [[list(key), when.isoformat()] for key, when in self._reservation_days.items()],
                "revoked": sorted(self._revoked),
                "inflight_owners": [[list(key), pid] for key, pid in self._inflight_owners.items()],
            }
            payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
            return ApplicationStoreSnapshot(payload)

    @classmethod
    def restore(cls, snapshot: ApplicationStoreSnapshot) -> "SyntheticApplicationStore":
        if type(snapshot) is not ApplicationStoreSnapshot:
            raise TypeError("restore accepts only an explicit synthetic snapshot")
        try:
            data = json.loads(snapshot.payload.decode("utf-8"), object_pairs_hook=_json_object_no_duplicates)
            current_keys = {
                "schema_version", "profiles", "current_profiles", "records", "evidence", "daily_counts",
                "total_counts", "reserved_keys", "reservation_days", "revoked", "inflight_owners",
            }
            version_two_keys = current_keys - {"inflight_owners"}
            legacy_keys = {
                "schema_version", "records", "evidence", "daily_counts", "total_counts",
                "reserved_keys", "reservation_days", "revoked",
            }
            if type(data) is not dict or type(data.get("schema_version")) is not int:
                raise ValueError("snapshot schema is invalid")
            if data["schema_version"] == 1 and set(data) == legacy_keys:
                # Historical in-memory snapshots had no profile catalog. Preserve
                # their application records without inferring profile associations.
                data = {**data, "schema_version": 2, "profiles": [], "current_profiles": []}
            if data["schema_version"] == 2 and set(data) == version_two_keys:
                if type(data.get("records")) is not list:
                    raise ValueError("legacy snapshot records are invalid")
                migrated_records = []
                for item in data["records"]:
                    if type(item) is dict and item.get("status") == ApplicationStatus.SUBMITTING.value:
                        if item.get("evidence_ref") is not None:
                            raise ValueError("legacy in-flight record contains contradictory submission evidence")
                        item = {
                            **item,
                            "status": ApplicationStatus.OUTCOME_UNKNOWN.value,
                            "reason_code": "legacy_inflight_owner_unavailable",
                        }
                    migrated_records.append(item)
                data = {**data, "schema_version": 3, "inflight_owners": []}
                data["records"] = migrated_records
            elif data["schema_version"] == 2:
                raise ValueError("snapshot schema is invalid")
            if data["schema_version"] != 3 or set(data) != current_keys:
                raise ValueError("snapshot schema is invalid")
            store = cls()
            if any(type(data[name]) is not list for name in (
                "profiles", "current_profiles", "records", "evidence", "daily_counts", "total_counts",
                "reserved_keys", "reservation_days", "revoked", "inflight_owners"
            )):
                raise ValueError("snapshot collections are invalid")
            profile_fields = {
                "candidate_ref", "intake_ref", "revision_ref", "skill_tags", "application_answer_refs",
                "resume_artifact_ref", "resume_size_bytes",
            }
            for item in data["profiles"]:
                if type(item) is not dict or set(item) != profile_fields:
                    raise ValueError("snapshot profile schema is invalid")
                if type(item["skill_tags"]) is not list or type(item["application_answer_refs"]) is not list:
                    raise ValueError("snapshot profile collections are invalid")
                profile = SyntheticApplicant(
                    item["candidate_ref"], item["intake_ref"], item["revision_ref"],
                    frozenset(item["skill_tags"]),
                    tuple(tuple(answer) for answer in item["application_answer_refs"]),
                    item["resume_artifact_ref"], item["resume_size_bytes"],
                )
                profile_key = (profile.candidate_ref, profile.revision_ref)
                if profile_key in store._profiles:
                    raise ValueError("snapshot repeats a profile revision")
                store._profiles[profile_key] = profile
            for item in data["current_profiles"]:
                if type(item) is not list or len(item) != 2:
                    raise ValueError("snapshot current profile association is invalid")
                candidate_ref, revision_ref = item
                _fixture_id(candidate_ref, "candidate_ref")
                _fixture_id(revision_ref, "revision_ref")
                key = (candidate_ref, revision_ref)
                if candidate_ref in store._current_profiles or key not in store._profiles:
                    raise ValueError("snapshot current profile has an invalid reference")
                store._current_profiles[candidate_ref] = revision_ref
            if {candidate for candidate, _ in store._profiles} != set(store._current_profiles):
                raise ValueError("snapshot profile revisions lack a current candidate association")
            record_fields = {
                "candidate_ref", "intake_ref", "revision_ref", "platform_ref", "job_ref",
                "status", "match_score", "evidence_ref", "reason_code"
            }
            for item in data["records"]:
                if type(item) is not dict or set(item) != record_fields:
                    raise ValueError("snapshot record schema is invalid")
                record = ApplicationRecord(
                    item["candidate_ref"], item["intake_ref"], item["revision_ref"],
                    item["platform_ref"], item["job_ref"], ApplicationStatus(item["status"]),
                    item["match_score"], item["evidence_ref"], item["reason_code"]
                )
                for field in ("candidate_ref", "intake_ref", "revision_ref", "platform_ref", "job_ref"):
                    _fixture_id(getattr(record, field), field)
                if type(record.match_score) is not int or not 0 <= record.match_score <= 100:
                    raise ValueError("snapshot score is invalid")
                if record.status is ApplicationStatus.DISCOVERED:
                    raise ValueError("snapshot cannot persist a transient discovered state")
                if record.evidence_ref is not None:
                    _fixture_id(record.evidence_ref, "evidence_ref")
                if record.reason_code is not None and (type(record.reason_code) is not str or not _REASON.fullmatch(record.reason_code)):
                    raise ValueError("snapshot reason code is invalid")
                key = (record.candidate_ref, record.platform_ref, record.job_ref)
                if key in store._records:
                    raise ValueError("snapshot repeats application identity")
                store._records[key] = record
            evidence_fields = {"evidence_ref", "candidate_ref", "platform_ref", "job_ref", "status", "wizard_steps"}
            for item in data["evidence"]:
                if type(item) is not dict or set(item) != evidence_fields:
                    raise ValueError("snapshot evidence schema is invalid")
                evidence_data = dict(item)
                evidence_data["wizard_steps"] = tuple(evidence_data["wizard_steps"])
                evidence = SyntheticEvidence(**evidence_data)
                for field in ("evidence_ref", "candidate_ref", "platform_ref", "job_ref"):
                    _fixture_id(getattr(evidence, field), field)
                if type(evidence.status) is not str or evidence.synthetic is not True:
                    raise ValueError("snapshot evidence is invalid")
                if evidence.evidence_ref in store._evidence:
                    raise ValueError("snapshot repeats evidence identity")
                store._evidence[evidence.evidence_ref] = evidence
            for record in store._records.values():
                current_revision = store._current_profiles.get(record.candidate_ref)
                if current_revision is not None:
                    profile = store._profiles.get((record.candidate_ref, record.revision_ref))
                    if profile is None or profile.intake_ref != record.intake_ref:
                        raise ValueError("snapshot application record has no matching candidate revision")
                if record.status is ApplicationStatus.SUBMITTED:
                    evidence = store._evidence.get(record.evidence_ref or "")
                    if evidence is None or (
                        evidence.candidate_ref, evidence.platform_ref, evidence.job_ref
                    ) != (record.candidate_ref, record.platform_ref, record.job_ref):
                        raise ValueError("submitted record has no matching synthetic evidence")
            for item in data["daily_counts"]:
                if type(item) is not list or len(item) != 3:
                    raise ValueError("snapshot daily count entry is invalid")
                authorization_ref, date_text, count = item
                _fixture_id(authorization_ref, "authorization_ref")
                parsed_date = date.fromisoformat(date_text)
                if type(count) is not int or count < 0:
                    raise ValueError("snapshot daily count is invalid")
                count_key = (authorization_ref, parsed_date)
                if count_key in store._daily_counts:
                    raise ValueError("snapshot repeats a daily count key")
                store._daily_counts[count_key] = count
            for item in data["total_counts"]:
                if type(item) is not list or len(item) != 2:
                    raise ValueError("snapshot total count entry is invalid")
                authorization_ref, count = item
                _fixture_id(authorization_ref, "authorization_ref")
                if type(count) is not int or count < 0:
                    raise ValueError("snapshot total count is invalid")
                if authorization_ref in store._total_counts:
                    raise ValueError("snapshot repeats a total count key")
                store._total_counts[authorization_ref] = count
            for item in data["reserved_keys"]:
                if type(item) is not list or len(item) != 2 or type(item[0]) is not list or len(item[0]) != 3:
                    raise ValueError("snapshot reservation entry is invalid")
                key = tuple(item[0])
                authorization_ref = item[1]
                for name, value in zip(("candidate_ref", "platform_ref", "job_ref"), key):
                    _fixture_id(value, name)
                _fixture_id(authorization_ref, "authorization_ref")
                if key not in store._records or key in store._reserved_keys:
                    raise ValueError("snapshot reservation reference is invalid")
                if store._records[key].status not in {
                    ApplicationStatus.PREPARED,
                    ApplicationStatus.SUBMITTING,
                    ApplicationStatus.SUBMITTED,
                    ApplicationStatus.OUTCOME_UNKNOWN,
                    ApplicationStatus.CANCELLED,
                    ApplicationStatus.REJECTED,
                }:
                    raise ValueError("snapshot reservation is inconsistent with lifecycle state")
                store._reserved_keys[key] = authorization_ref
            for item in data["reservation_days"]:
                if type(item) is not list or len(item) != 2 or type(item[0]) is not list or len(item[0]) != 3:
                    raise ValueError("snapshot reservation day entry is invalid")
                key = tuple(item[0])
                when = date.fromisoformat(item[1])
                if key not in store._reserved_keys or key in store._reservation_days:
                    raise ValueError("snapshot reservation day has no unique reservation")
                store._reservation_days[key] = when
            if set(store._reservation_days) != set(store._reserved_keys):
                raise ValueError("snapshot reservations are missing their day binding")
            for item in data["inflight_owners"]:
                if type(item) is not list or len(item) != 2 or type(item[0]) is not list or len(item[0]) != 3:
                    raise ValueError("snapshot in-flight owner entry is invalid")
                key, pid = tuple(item[0]), item[1]
                for name, value in zip(("candidate_ref", "platform_ref", "job_ref"), key):
                    _fixture_id(value, name)
                if type(pid) is not int or pid <= 0 or key in store._inflight_owners:
                    raise ValueError("snapshot in-flight owner is invalid")
                if key not in store._records or store._records[key].status is not ApplicationStatus.SUBMITTING:
                    raise ValueError("snapshot in-flight owner is inconsistent with lifecycle state")
                store._inflight_owners[key] = pid
            for authorization_ref in data["revoked"]:
                _fixture_id(authorization_ref, "authorization_ref")
                if authorization_ref in store._revoked:
                    raise ValueError("snapshot repeats a revocation")
                store._revoked.add(authorization_ref)
            reservation_counts: dict[str, int] = {}
            reservation_daily_counts: dict[tuple[str, date], int] = {}
            for authorization_ref in store._reserved_keys.values():
                reservation_counts[authorization_ref] = reservation_counts.get(authorization_ref, 0) + 1
            for key, authorization_ref in store._reserved_keys.items():
                daily_key = (authorization_ref, store._reservation_days[key])
                reservation_daily_counts[daily_key] = reservation_daily_counts.get(daily_key, 0) + 1
            if any(store._total_counts.get(key, 0) < count for key, count in reservation_counts.items()):
                raise ValueError("snapshot submission counts understate reservations")
            if any(store._daily_counts.get(key, 0) < count for key, count in reservation_daily_counts.items()):
                raise ValueError("snapshot daily counts understate reservations")
            for key, record in store._records.items():
                if record.status in {ApplicationStatus.SUBMITTING, ApplicationStatus.SUBMITTED, ApplicationStatus.OUTCOME_UNKNOWN} and key not in store._reserved_keys:
                    raise ValueError("in-flight or completed record has no authorization reservation")
                if record.status is not ApplicationStatus.SUBMITTING and key in store._inflight_owners:
                    raise ValueError("snapshot has an in-flight owner for a non-submitting record")
                if record.status is ApplicationStatus.SUBMITTING and key not in store._inflight_owners:
                    raise ValueError("current snapshot has a SUBMITTING record without an owner")
            return store
        except (KeyError, TypeError, UnicodeError, json.JSONDecodeError, OverflowError) as exc:
            raise ValueError("synthetic application snapshot is malformed") from exc


class SyntheticJobProvider:
    """Fixture catalog provider. It has no URL field or network implementation."""

    def __init__(self, feeds: tuple[SyntheticFeed, ...]) -> None:
        if type(feeds) is not tuple or any(type(feed) is not SyntheticFeed for feed in feeds):
            raise ValueError("job provider accepts only immutable synthetic feeds")
        refs = [feed.platform_ref for feed in feeds]
        if len(refs) != len(set(refs)):
            raise ValueError("platform fixture identifiers must be unique")
        self._feeds = feeds

    def discover(self, platform_order: tuple[str, ...]) -> tuple[SyntheticJob, ...]:
        self.validate_platform_order(platform_order)
        by_platform = {feed.platform_ref: feed for feed in self._feeds}
        return tuple(job for platform in platform_order for job in by_platform[platform].jobs)

    def validate_platform_order(self, platform_order: tuple[str, ...]) -> None:
        if type(platform_order) is not tuple or len(platform_order) != len(set(platform_order)):
            raise ValueError("platform order must be a unique immutable tuple")
        by_platform = {feed.platform_ref: feed for feed in self._feeds}
        if any(platform not in by_platform for platform in platform_order):
            raise ValueError("requested platform is not in the synthetic feed catalog")

    def discover_one(self, platform_ref: str) -> tuple[SyntheticJob, ...]:
        _fixture_id(platform_ref, "platform_ref")
        return self.discover((platform_ref,))

    @property
    def feeds(self) -> tuple[SyntheticFeed, ...]:
        return self._feeds


class SyntheticSubmitProvider:
    """Idempotent simulated submitter; it cannot reach an external platform."""

    def __init__(
        self,
        outcomes: dict[str, SubmissionResult] | None = None,
        *,
        submit_entered: Event | None = None,
        continue_submit: Event | None = None,
        submit_wait_timeout: float = 1.0,
    ) -> None:
        if outcomes is not None and type(outcomes) is not dict:
            raise TypeError("submission outcomes must be a plain synthetic fixture dictionary")
        if submit_entered is not None and type(submit_entered) is not Event:
            raise TypeError("submit_entered must be a threading.Event fixture")
        if continue_submit is not None and type(continue_submit) is not Event:
            raise TypeError("continue_submit must be a threading.Event fixture")
        if type(submit_wait_timeout) not in (int, float) or not 0 < submit_wait_timeout <= 10:
            raise ValueError("synthetic submit wait timeout must be in (0, 10]")
        self._outcomes = dict(outcomes or {})
        self._submit_entered = submit_entered
        self._continue_submit = continue_submit
        self._submit_wait_timeout = float(submit_wait_timeout)
        for operation_ref, result in self._outcomes.items():
            _fixture_id(operation_ref, "submission operation")
            if type(result) is not SubmissionResult:
                raise ValueError("synthetic submission outcome must use the closed enum")
        self._seen: dict[str, tuple[tuple[str, str, str], SubmissionResult]] = {}

    def submit(self, operation_ref: str, application_key: tuple[str, str, str]) -> SubmissionResult:
        _fixture_id(operation_ref, "operation_ref")
        if self._submit_entered is not None:
            self._submit_entered.set()
        if self._continue_submit is not None and not self._continue_submit.wait(self._submit_wait_timeout):
            return SubmissionResult.UNKNOWN
        prior = self._seen.get(operation_ref)
        if prior is not None:
            if prior[0] != application_key:
                raise ValueError("submission idempotency key cannot be rebound")
            return prior[1]
        result = self._outcomes.get(operation_ref, SubmissionResult.CONFIRMED)
        if type(result) is not SubmissionResult:
            raise ValueError("synthetic submission outcome must use the closed enum")
        self._seen[operation_ref] = (application_key, result)
        return result


class MvpApplicationCoordinator:
    """Run a fully simulated selection/application pass under a bounded grant."""

    def __init__(
        self,
        store: SyntheticApplicationStore,
        jobs: SyntheticJobProvider,
        submitter: SyntheticSubmitProvider,
    ) -> None:
        if not isinstance(store, SyntheticApplicationStore) or type(jobs) is not SyntheticJobProvider or type(submitter) is not SyntheticSubmitProvider:
            raise TypeError("only fixed synthetic MVP adapters are supported")
        self._store = store
        self._jobs = jobs
        self._submitter = submitter
        self._cancelled = False

    def recover_inflight(self) -> tuple[ApplicationRecord, ...]:
        """Mark stale in-flight records UNKNOWN during exclusive startup recovery.

        Call before accepting new flows after a process restart. This method is
        intentionally not invoked from `run()`, because a concurrent active
        submit must never be mistaken for a process interruption.
        """
        recovered: list[ApplicationRecord] = []
        for current in self._store.records():
            if current.status is not ApplicationStatus.SUBMITTING:
                continue
            key = (current.candidate_ref, current.platform_ref, current.job_ref)
            owner_check = getattr(self._store, "submission_owner_is_alive", None)
            if owner_check is not None and owner_check(key):
                # Another coordinator/process may still be inside the provider
                # operation. Keep the durable record SUBMITTING; never turn a
                # live attempt into UNKNOWN while it can still produce evidence.
                continue
            unknown = ApplicationRecord(
                current.candidate_ref, current.intake_ref, current.revision_ref,
                current.platform_ref, current.job_ref, ApplicationStatus.OUTCOME_UNKNOWN,
                current.match_score, reason_code="interrupted_submit_requires_reconciliation"
            )
            if self._store.transition_if_status(key, ApplicationStatus.SUBMITTING, unknown):
                recovered.append(unknown)
        return tuple(recovered)

    def cancel(self) -> None:
        self._cancelled = True

    def run(
        self,
        applicant: SyntheticApplicant,
        auth_outcome: AuthOutcome,
        authorization: ApplicationAuthorization,
        match_policy: MatchPolicy,
        platform_order: tuple[str, ...],
        *,
        now: datetime,
        operation_prefix: str,
    ) -> tuple[ApplicationRecord, ...]:
        if type(applicant) is not SyntheticApplicant or type(auth_outcome) is not AuthOutcome:
            raise TypeError("run requires synthetic applicant and authentication outcome")
        if type(authorization) is not ApplicationAuthorization or type(match_policy) is not MatchPolicy:
            raise TypeError("run requires immutable authorization and match policy")
        if now.tzinfo is None:
            raise ValueError("run time must be timezone-aware")
        _fixture_id(operation_prefix, "operation_prefix")
        if (
            auth_outcome.synthetic is not True
            or auth_outcome.status not in {AuthStatus.AUTHENTICATED, AuthStatus.ALREADY_AUTHENTICATED}
            or (auth_outcome.candidate_ref, auth_outcome.intake_ref, auth_outcome.revision_ref)
            != (applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref)
        ):
            raise PermissionError("synthetic authentication is absent or bound to another candidate revision")
        registered_profile = self._store.read_current_profile(applicant.candidate_ref)
        if registered_profile is None and getattr(self._store, "requires_registered_profiles", False):
            raise PermissionError("durable application flow requires an explicitly registered candidate profile")
        if registered_profile is not None and registered_profile != applicant:
            raise PermissionError("application profile is not the explicitly registered current revision")
        if now < authorization.valid_from or now >= authorization.valid_until or self._store.is_revoked(authorization.authorization_ref):
            raise PermissionError("application authorization is absent, expired, or revoked")
        if "discover" not in authorization.allowed_actions or "evaluate" not in authorization.allowed_actions:
            raise PermissionError("authorization does not allow discovery and evaluation")
        if not set(platform_order) <= authorization.allowed_platforms:
            raise PermissionError("requested platform sequence exceeds authorization scope")

        jobs = self._jobs.discover(platform_order)
        results: list[ApplicationRecord] = []
        for index, job in enumerate(jobs):
            if self._cancelled:
                break
            key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
            existing = self._store.get(key)
            if existing is not None and existing.status is not ApplicationStatus.PREPARED:
                results.append(existing)
                continue
            if existing is not None and (
                existing.intake_ref != applicant.intake_ref
                or existing.revision_ref != applicant.revision_ref
            ):
                stale = ApplicationRecord(
                    existing.candidate_ref, existing.intake_ref, existing.revision_ref,
                    existing.platform_ref, existing.job_ref, ApplicationStatus.REJECTED,
                    existing.match_score, reason_code="candidate_revision_changed_before_submit"
                )
                self._store.replace(key, stale)
                results.append(stale)
                continue
            if self._store.is_revoked(authorization.authorization_ref) or now >= authorization.valid_until:
                rejected = ApplicationRecord(
                    applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
                    job.platform_ref, job.job_ref, ApplicationStatus.REJECTED,
                    self._score(applicant, job, match_policy),
                    reason_code="authorization_revoked_or_expired_before_submission",
                )
                if existing is None:
                    self._store.put_if_absent(key, rejected)
                else:
                    self._store.replace(key, rejected)
                results.append(rejected)
                continue
            score = self._score(applicant, job, match_policy)
            record = ApplicationRecord(
                applicant.candidate_ref,
                applicant.intake_ref,
                applicant.revision_ref,
                job.platform_ref,
                job.job_ref,
                ApplicationStatus.DISCOVERED,
                score,
            )
            if score < max(match_policy.minimum_score, authorization.minimum_match_score):
                record = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref, record.platform_ref,
                    record.job_ref, ApplicationStatus.REJECTED, score, reason_code="match_below_threshold"
                )
                if existing is None:
                    self._store.put_if_absent(key, record)
                else:
                    self._store.replace(key, record)
                results.append(record)
                continue
            if not self._authorized_job(job, authorization, match_policy):
                rejected = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.REJECTED,
                    score, reason_code="authorization_filter_mismatch"
                )
                if existing is None:
                    self._store.put_if_absent(key, rejected)
                else:
                    self._store.replace(key, rejected)
                results.append(rejected)
                continue
            if "prepare" not in authorization.allowed_actions or "submit_simulated" not in authorization.allowed_actions:
                selected = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.SELECTED,
                    score, reason_code="submission_not_authorized"
                )
                if existing is None:
                    self._store.put_if_absent(key, selected)
                else:
                    self._store.replace(key, ApplicationRecord(
                        selected.candidate_ref, selected.intake_ref, selected.revision_ref,
                        selected.platform_ref, selected.job_ref, ApplicationStatus.REJECTED,
                        score, reason_code="authorization_no_longer_allows_submit"
                    ))
                results.append(selected)
                continue

            answer_refs = {
                field: (value_ref, evidence_ref, evidence_state)
                for field, value_ref, evidence_ref, evidence_state in applicant.application_answer_refs
            }
            if any(
                field not in answer_refs or answer_refs[field][2] != "supported"
                for field in job.application_form_fields
            ):
                needs_human = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.NEEDS_HUMAN,
                    score, reason_code="required_application_answer_unavailable"
                )
                if existing is None:
                    self._store.put_if_absent(key, needs_human)
                else:
                    self._store.replace(key, needs_human)
                results.append(needs_human)
                continue
            if "resume" in job.application_form_fields and applicant.resume_artifact_ref is None:
                needs_human = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.NEEDS_HUMAN,
                    score, reason_code="synthetic_resume_artifact_unavailable"
                )
                if existing is None:
                    self._store.put_if_absent(key, needs_human)
                else:
                    self._store.replace(key, needs_human)
                results.append(needs_human)
                continue
            prepared = ApplicationRecord(
                record.candidate_ref, record.intake_ref, record.revision_ref,
                record.platform_ref, record.job_ref, ApplicationStatus.PREPARED, score
            )
            if existing is None and not self._store.put_if_absent(key, prepared):
                current = self._store.get(key)
                results.append(current)  # type: ignore[arg-type]
                continue
            if self._cancelled:
                cancelled = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.CANCELLED,
                    score, reason_code="cancelled_before_simulated_submit"
                )
                self._store.replace(key, cancelled)
                results.append(cancelled)
                continue
            operation_digest = hashlib.sha256(f"{operation_prefix}:{job.platform_ref}:{job.job_ref}".encode("utf-8")).hexdigest()[:16]
            operation_ref = f"fixture:submit:{operation_digest}"
            _fixture_id(operation_ref, "submission operation")
            submitting = ApplicationRecord(
                record.candidate_ref, record.intake_ref, record.revision_ref,
                record.platform_ref, record.job_ref, ApplicationStatus.SUBMITTING, score
            )
            start_result = self._store.begin_submission(
                key,
                authorization.authorization_ref,
                now,
                authorization.valid_from,
                authorization.valid_until,
                authorization.daily_limit,
                authorization.total_limit,
                submitting,
            )
            if start_result is not SubmissionStartResult.STARTED:
                if start_result in {
                    SubmissionStartResult.REVOKED,
                    SubmissionStartResult.EXPIRED,
                    SubmissionStartResult.LIMIT_REACHED,
                    SubmissionStartResult.STALE_PROFILE_REVISION,
                }:
                    reason_code = {
                        SubmissionStartResult.REVOKED: "authorization_revoked",
                        SubmissionStartResult.EXPIRED: "authorization_expired",
                        SubmissionStartResult.LIMIT_REACHED: "authorization_limit_reached",
                        SubmissionStartResult.STALE_PROFILE_REVISION: "stale_profile_revision",
                    }[start_result]
                    rejected = ApplicationRecord(
                        record.candidate_ref, record.intake_ref, record.revision_ref,
                        record.platform_ref, record.job_ref, ApplicationStatus.REJECTED,
                        score, reason_code=reason_code
                    )
                    self._store.transition_if_status(key, ApplicationStatus.PREPARED, rejected)
                    results.append(self._store.get(key) or rejected)
                    continue
                current = self._store.get(key)
                if current is None:
                    raise RuntimeError("application disappeared during serialized transition")
                results.append(current)
                continue
            if self._cancelled:
                stopped = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.CANCELLED,
                    score, reason_code="cancelled_after_submission_authorized"
                )
                self._store.replace(key, stopped)
                results.append(stopped)
                continue
            outcome = self._submitter.submit(operation_ref, key)
            if outcome is SubmissionResult.CONFIRMED:
                evidence_digest = hashlib.sha256(f"{operation_prefix}:{job.platform_ref}:{job.job_ref}".encode("utf-8")).hexdigest()[:16]
                evidence = SyntheticEvidence(
                    f"fixture:evidence:{evidence_digest}",
                    applicant.candidate_ref, job.platform_ref, job.job_ref, "submission_confirmed"
                )
                final = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.SUBMITTED,
                    score, evidence.evidence_ref
                )
                finalized = self._store.finalize_with_evidence(key, final, evidence)
            elif outcome is SubmissionResult.UNKNOWN:
                final = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.OUTCOME_UNKNOWN,
                    score, reason_code="manual_reconciliation_required"
                )
                finalized = self._store.transition_if_status(key, ApplicationStatus.SUBMITTING, final)
            else:
                final = ApplicationRecord(
                    record.candidate_ref, record.intake_ref, record.revision_ref,
                    record.platform_ref, record.job_ref, ApplicationStatus.REJECTED,
                    score, reason_code="synthetic_submission_rejected"
                )
                finalized = self._store.transition_if_status(key, ApplicationStatus.SUBMITTING, final)
            if finalized:
                results.append(final)
            else:
                current = self._store.get(key)
                if current is None:
                    raise RuntimeError("application disappeared during final transition")
                results.append(current)
        return tuple(results)

    def _score(self, applicant: SyntheticApplicant, job: SyntheticJob, policy: MatchPolicy) -> int:
        required = job.required_skills or policy.required_skills
        return score_skill_overlap(applicant.skill_tags, required)

    def _authorized_job(self, job: SyntheticJob, authorization: ApplicationAuthorization, policy: MatchPolicy) -> bool:
        if job.platform_ref not in authorization.allowed_platforms:
            return False
        if job.category_ref not in authorization.allowed_categories:
            return False
        if job.location_ref not in authorization.allowed_locations:
            return False
        if job.work_mode not in authorization.allowed_work_modes or job.work_mode not in policy.allowed_work_modes:
            return False
        if policy.allowed_locations and job.location_ref not in policy.allowed_locations:
            return False
        salary_floor = policy.salary_floor
        if salary_floor is not None and (job.salary_max is None or job.salary_max < salary_floor):
            return False
        if authorization.salary_floor is not None and (job.salary_max is None or job.salary_max < authorization.salary_floor):
            return False
        if authorization.salary_ceiling is not None and (job.salary_min is None or job.salary_min > authorization.salary_ceiling):
            return False
        return True


@dataclass(frozen=True, slots=True)
class SyntheticPlatformBatch:
    platform_ref: str
    discovered_count: int
    outcomes: tuple[ApplicationRecord, ...]
    synthetic: bool = True

    def __post_init__(self) -> None:
        _fixture_id(self.platform_ref, "platform_ref")
        if type(self.discovered_count) is not int or self.discovered_count < 0:
            raise ValueError("discovered_count must be a non-negative integer")
        if type(self.outcomes) is not tuple or any(type(item) is not ApplicationRecord for item in self.outcomes):
            raise ValueError("platform outcomes must be immutable application records")
        if len(self.outcomes) != self.discovered_count:
            raise ValueError("each discovered synthetic job must have one outcome")
        if any(item.platform_ref != self.platform_ref for item in self.outcomes):
            raise ValueError("platform batch contains an outcome for another platform")
        if self.synthetic is not True:
            raise ValueError("platform batch must be synthetic")


class SequentialSyntheticPipeline:
    """Advance through the caller's explicit platform order using local feeds."""

    def __init__(
        self,
        jobs: SyntheticJobProvider,
        store: SyntheticApplicationStore,
        submitter: SyntheticSubmitProvider,
    ) -> None:
        if type(jobs) is not SyntheticJobProvider or not isinstance(store, SyntheticApplicationStore) or type(submitter) is not SyntheticSubmitProvider:
            raise TypeError("pipeline accepts only local synthetic providers and stores")
        self._jobs = jobs
        self._store = store
        self._submitter = submitter

    def roadmap_platform_order(self) -> tuple[str, ...]:
        """Return the configured F11 feeds in the documented source priority."""
        available = {feed.platform_ref for feed in self._jobs.feeds}
        return tuple(platform for platform in F11_SYNTHETIC_PLATFORM_ORDER if platform in available)

    def run_roadmap_order(
        self,
        applicant: SyntheticApplicant,
        auth_outcome: AuthOutcome,
        authorization: ApplicationAuthorization,
        match_policy: MatchPolicy,
        *,
        now: datetime,
        operation_prefix: str,
    ) -> tuple[SyntheticPlatformBatch, ...]:
        """Process only available local feeds in the fixed F11 order."""
        return self.run(
            applicant, auth_outcome, authorization, match_policy,
            self.roadmap_platform_order(), now=now, operation_prefix=operation_prefix,
        )

    def run(
        self,
        applicant: SyntheticApplicant,
        auth_outcome: AuthOutcome,
        authorization: ApplicationAuthorization,
        match_policy: MatchPolicy,
        platform_order: tuple[str, ...],
        *,
        now: datetime,
        operation_prefix: str,
    ) -> tuple[SyntheticPlatformBatch, ...]:
        _fixture_id(operation_prefix, "operation_prefix")
        self._jobs.validate_platform_order(platform_order)
        if not set(platform_order) <= authorization.allowed_platforms:
            raise PermissionError("synthetic platform sequence exceeds the explicit authorization")
        batches: list[SyntheticPlatformBatch] = []
        for platform_ref in platform_order:
            feed_jobs = self._jobs.discover_one(platform_ref)
            digest = hashlib.sha256(f"{operation_prefix}:{platform_ref}".encode("utf-8")).hexdigest()[:16]
            run_ref = f"fixture:platform-run:{digest}"
            coordinator = MvpApplicationCoordinator(self._store, self._jobs, self._submitter)
            outcomes = coordinator.run(
                applicant,
                auth_outcome,
                authorization,
                match_policy,
                (platform_ref,),
                now=now,
                operation_prefix=run_ref,
            )
            batches.append(SyntheticPlatformBatch(platform_ref, len(feed_jobs), outcomes))
        return tuple(batches)
