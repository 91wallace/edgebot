"""Synthetic-only profile revision tests; not currently authorized to run."""

from dataclasses import replace
import unittest

from experimental.mvp.application_flow import ApplicationRecord, ApplicationStatus, SyntheticApplicationStore
from experimental.mvp.fixtures import sample_application_stack
from experimental.mvp.profile_registry import SyntheticProfileRegistry


class SyntheticProfileRegistryTests(unittest.TestCase):
    def setUp(self):
        self.profile = sample_application_stack()[0]
        self.registry = SyntheticProfileRegistry()

    def test_initial_profile_is_available_by_explicit_candidate_identity(self):
        self.registry.register_initial(self.profile)
        self.assertEqual(self.registry.read_current(self.profile.candidate_ref), self.profile)
        self.assertEqual(
            self.registry.read_revision(self.profile.candidate_ref, self.profile.revision_ref),
            self.profile,
        )

    def test_revision_requires_expected_current_revision_and_keeps_candidate_identity(self):
        self.registry.register_initial(self.profile)
        revised = replace(
            self.profile,
            revision_ref="fixture:revision:alpha-v2",
            skill_tags=frozenset({"react", "typescript"}),
            application_answer_refs=(),
        )
        self.registry.associate_revision(
            revised,
            expected_current_revision_ref=self.profile.revision_ref,
        )
        self.assertEqual(self.registry.read_current(self.profile.candidate_ref), revised)
        self.assertEqual(self.registry.read_revision(self.profile.candidate_ref, self.profile.revision_ref), self.profile)
        self.assertEqual(revised.application_answer_refs, ())

    def test_cross_candidate_and_stale_revision_associations_are_rejected(self):
        self.registry.register_initial(self.profile)
        other = replace(
            self.profile,
            candidate_ref="fixture:candidate:beta",
            revision_ref="fixture:revision:beta-v1",
        )
        with self.assertRaises(KeyError):
            self.registry.associate_revision(other, expected_current_revision_ref=self.profile.revision_ref)
        revised = replace(self.profile, revision_ref="fixture:revision:alpha-v2")
        with self.assertRaises(ValueError):
            self.registry.associate_revision(revised, expected_current_revision_ref="fixture:revision:stale")
        self.assertEqual(self.registry.read_current(self.profile.candidate_ref), self.profile)

    def test_duplicate_initial_profile_and_revision_rebinding_are_rejected(self):
        self.registry.register_initial(self.profile)
        with self.assertRaises(ValueError):
            self.registry.register_initial(self.profile)
        revised = replace(self.profile, revision_ref="fixture:revision:alpha-v2")
        self.registry.associate_revision(revised, expected_current_revision_ref=self.profile.revision_ref)
        with self.assertRaises(ValueError):
            self.registry.associate_revision(
                replace(revised, skill_tags=frozenset({"forged"})),
                expected_current_revision_ref=revised.revision_ref,
            )

        # A profile cannot retroactively legitimize an older unbound record
        # with a different intake or revision.
        legacy_store = SyntheticApplicationStore()
        legacy_record = ApplicationRecord(
            self.profile.candidate_ref,
            "fixture:intake:legacy",
            "fixture:revision:legacy",
            "fixture:platform:legacy",
            "fixture:job:legacy",
            ApplicationStatus.PREPARED,
            50,
        )
        legacy_store.put_if_absent(
            (legacy_record.candidate_ref, legacy_record.platform_ref, legacy_record.job_ref),
            legacy_record,
        )
        with self.assertRaises(ValueError):
            SyntheticProfileRegistry(legacy_store).register_initial(self.profile)

    def test_unknown_candidate_returns_no_profile(self):
        self.assertIsNone(self.registry.read_current("fixture:candidate:unknown"))
        self.assertEqual(self.registry.revisions("fixture:candidate:unknown"), ())


if __name__ == "__main__":
    unittest.main()
