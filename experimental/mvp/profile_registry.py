"""Explicit profile-revision facade over the synthetic application store."""

from __future__ import annotations

from .application_flow import SyntheticApplicant, SyntheticApplicationStore


class SyntheticProfileRegistry:
    """Maintain profile revisions by candidate identity, never by file/contact.

    Revision association requires the expected current revision. Answers are
    part of the newly supplied immutable profile and are never carried forward.
    Supplying a durable synthetic store makes these associations part of its
    atomic snapshot; the default creates only an in-memory store.
    """

    def __init__(self, store: SyntheticApplicationStore | None = None) -> None:
        if store is None:
            store = SyntheticApplicationStore()
        if not isinstance(store, SyntheticApplicationStore):
            raise TypeError("profile registry requires a synthetic application store")
        self._store = store

    def register_initial(self, profile: SyntheticApplicant) -> None:
        self._store.register_profile(profile)

    def associate_revision(
        self,
        profile: SyntheticApplicant,
        *,
        expected_current_revision_ref: str,
    ) -> None:
        self._store.associate_profile_revision(
            profile,
            expected_current_revision_ref=expected_current_revision_ref,
        )

    def read_current(self, candidate_ref: str) -> SyntheticApplicant | None:
        return self._store.read_current_profile(candidate_ref)

    def read_revision(self, candidate_ref: str, revision_ref: str) -> SyntheticApplicant | None:
        return self._store.read_profile_revision(candidate_ref, revision_ref)

    def revisions(self, candidate_ref: str) -> tuple[SyntheticApplicant, ...]:
        return self._store.profile_revisions(candidate_ref)
