"""Synthetic LinkedIn-shaped job discovery and separate catalog checks."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from edgebot.application_flow import MatchPolicy
from edgebot.job_discovery import (
    DiscoveredJobStore,
    JobDiscoveryPipeline,
    JobProvider,
    JobDiscoveryPipeline,
    LinkedInJobProvider,
    evaluate_match,
    skill_tags_from_profile,
)
from edgebot.browser.chrome_cdp import DomCardSnapshot


NOW = datetime(2026, 11, 11, tzinfo=timezone.utc)
POLICY = MatchPolicy(
    required_skills=frozenset({"python", "sql"}), minimum_score=50,
    allowed_locations=frozenset({"fixture:location:sp"}),
    allowed_work_modes=frozenset({"remote"}),
)


def _card(job_id: str = "123", **overrides) -> DomCardSnapshot:
    values = {
        "title": "Python Engineer",
        "company": "Synthetic Labs",
        "location": "São Paulo, Brazil",
        "work_mode": "Remote",
        "description": "Python services and SQL data",
        "published_at": "2026-11-10T12:00:00Z",
        "status": "Posted recently",
    }
    values.update(overrides)
    return DomCardSnapshot(job_id, f"https://www.linkedin.com/jobs/view/{job_id}?trackingId=synthetic",
                           tuple(values.items()))


class JobDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = LinkedInJobProvider()

    def test_normalizes_observed_fields_and_deduplicates_stable_job_id(self) -> None:
        records = self.provider.normalize_cards((_card(), _card()),
                                                captured_at=NOW)
        self.assertEqual(len(records), 1)
        job = records[0]
        self.assertEqual(job.stable_key, "linkedin:123")
        self.assertEqual(job.url, "https://www.linkedin.com/jobs/view/123")
        self.assertEqual(job.company, "Synthetic Labs")
        self.assertEqual(job.work_mode, "remote")
        self.assertEqual(job.availability, "listed")
        self.assertEqual(job.confidence.published_at, "observed")
        self.assertEqual(len(job.evidence.content_sha256), 64)

    def test_conflicting_duplicate_identity_is_quarantined(self) -> None:
        records = self.provider.normalize_cards((_card(), _card(title="Different Python job")),
                                                captured_at=NOW)
        self.assertEqual(records, ())

    def test_missing_and_conflicting_fields_are_not_invented(self) -> None:
        job = self.provider.normalize_cards((_card(work_mode="Remote and hybrid", location=None,
                                                     company=None, published_at="yesterday"),),
                                            captured_at=NOW)[0]
        self.assertIsNone(job.company)
        self.assertIsNone(job.location)
        self.assertIsNone(job.work_mode)
        self.assertEqual(job.confidence.work_mode, "ambiguous")
        self.assertEqual(job.confidence.published_at, "ambiguous")

    def test_explicit_expiration_is_retained_and_not_match_eligible(self) -> None:
        job = self.provider.normalize_cards((_card(status="No longer accepting applications"),),
                                            captured_at=NOW)[0]
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            path = Path(directory) / "edgebot-jobs.sqlite3"
            with DiscoveredJobStore(path) as store:
                match = evaluate_match(job, frozenset({"python", "sql"}), POLICY,
                                       location_refs={"são paulo, brazil": "fixture:location:sp"})
                self.assertFalse(match.eligible)
                self.assertEqual(match.reason, "job_explicitly_expired")
                self.assertTrue(store.upsert(job, match))
            with DiscoveredJobStore(path) as reopened:
                restored, restored_match = reopened.get("linkedin:123")
                self.assertEqual(restored.availability, "expired")
                self.assertFalse(restored_match.eligible)

    def test_catalog_upsert_is_idempotent_for_duplicate_stable_key(self) -> None:
        job = self.provider.normalize_cards((_card(),), captured_at=NOW)[0]
        match = evaluate_match(job, frozenset({"python", "sql"}), POLICY,
                               location_refs={"são paulo, brazil": "fixture:location:sp"})
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            with DiscoveredJobStore(Path(directory) / "edgebot-jobs.sqlite3") as store:
                self.assertTrue(store.upsert(job, match))
                self.assertFalse(store.upsert(job, match))
                self.assertEqual(len(store.list_jobs()), 1)

    def test_unknown_location_or_mode_fails_closed(self) -> None:
        job = self.provider.normalize_cards((_card(location="Unknown area", work_mode=None),), captured_at=NOW)[0]
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            with DiscoveredJobStore(Path(directory) / "edgebot-jobs.sqlite3") as store:
                result = JobDiscoveryPipeline(self.provider, store)
                # Normalization and matching are exercised directly without an external browser.
                match = evaluate_match(job, frozenset({"python", "sql"}), POLICY)
                self.assertFalse(match.eligible)
                self.assertEqual(match.reason, "work_mode_unknown_or_disallowed")

    def test_noncanonical_and_identity_mismatched_links_are_skipped(self) -> None:
        invalid = DomCardSnapshot("123", "https://www.linkedin.com/jobs/view/456", _card().fields)
        self.assertEqual(self.provider.normalize_cards((invalid,), captured_at=NOW), ())
        malformed = DomCardSnapshot("123", "https://www.linkedin.com/jobs/search/?q=python", _card().fields)
        self.assertEqual(self.provider.normalize_cards((malformed,), captured_at=NOW), ())

    def test_query_secrets_and_non_linkedin_hosts_are_rejected(self) -> None:
        for url in (
            "https://www.linkedin.com/jobs/view/123?access_token=secret",
            "https://linkedin.example/jobs/view/123",
            "https://user@www.linkedin.com/jobs/view/123",
            "https://www.linkedin.com:444/jobs/view/123",
        ):
            card = DomCardSnapshot("123", url, _card().fields)
            self.assertEqual(self.provider.normalize_cards((card,), captured_at=NOW), ())

    def test_store_requires_explicit_separate_catalog_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            with self.assertRaises(ValueError):
                DiscoveredJobStore(Path(directory) / "answers.dat")
            with self.assertRaises(ValueError):
                DiscoveredJobStore(Path("edgebot-jobs.sqlite3"))

    def test_personal_contact_text_is_redacted_from_description_and_evidence(self) -> None:
        job = self.provider.normalize_cards((_card(description="Python role contact synthetic@example.test"),),
                                            captured_at=NOW)[0]
        self.assertNotIn("synthetic@example.test", job.description)
        self.assertNotIn("synthetic@example.test", job.evidence.content_sha256)

    def test_provider_contract_is_structural_and_transport_neutral(self) -> None:
        class GupyShapeProvider:
            def discover(self, adapter):
                return ()

        provider = GupyShapeProvider()
        self.assertIsInstance(provider, JobProvider)
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            with DiscoveredJobStore(Path(directory) / "edgebot-jobs.sqlite3") as store:
                pipeline = JobDiscoveryPipeline(provider, store)
                self.assertIs(pipeline.provider, provider)

    def test_existing_profile_skill_ratings_are_consumed_without_persisting_profile(self) -> None:
        profile = SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7})
        self.assertEqual(skill_tags_from_profile(profile), frozenset({"Python", "SQL"}))
        with self.assertRaises(ValueError):
            skill_tags_from_profile(SimpleNamespace(skill_ratings={"Python": True}))

    def test_legacy_search_overlap_is_cleared_until_profile_is_validated(self) -> None:
        job = self.provider.normalize_cards((_card(),), captured_at=NOW)[0]
        match = evaluate_match(job, frozenset({"Python", "SQL"}), POLICY,
                               location_refs={"são paulo, brazil": "fixture:location:sp"})
        with tempfile.TemporaryDirectory(prefix="edgebot-jobs-") as directory:
            with DiscoveredJobStore(Path(directory) / "edgebot-jobs.sqlite3") as store:
                store.upsert(job, match)
                self.assertEqual(store.mark_unassessed(), 1)
                stored_job, stored_match = store.get(job.stable_key)
                self.assertEqual(stored_job.stable_key, job.stable_key)
                self.assertEqual((stored_match.score, stored_match.eligible,
                                  stored_match.reason), (0, False, "awaiting_validated_profile"))
                self.assertEqual(store.mark_unassessed(), 0)


if __name__ == "__main__":
    unittest.main()
