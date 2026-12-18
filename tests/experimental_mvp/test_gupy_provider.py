"""Gupy provider fixture tests over the shared provider/catalog contracts."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from experimental.m2.f3.chrome_cdp import DomCardSnapshot
from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.job_discovery import (
    DiscoveredJobStore, GupyJobProvider, JobDiscoveryPipeline, JobProvider, evaluate_match,
)


ROOT = Path(__file__).resolve().parent
NOW = datetime(2026, 11, 11, tzinfo=timezone.utc)
POLICY = MatchPolicy(frozenset({"python", "sql"}), 50,
                     frozenset({"fixture:location:sp"}), frozenset({"remote"}))


def card(job_id="9001", **updates):
    fields = {
        "title": "Engenheiro Python", "company": "Empresa Sintética",
        "location": "São Paulo, Brazil", "work_mode": "Remoto",
        "description": "Python e SQL para produtos internos.",
        "published_at": "2026-11-10T12:00:00Z", "status": None,
    }
    fields.update(updates)
    return DomCardSnapshot(job_id, f"https://www.gupy.io/jobs/{job_id}-engenheiro-python",
                           tuple(fields.items()))


class GupyProviderTests(unittest.TestCase):
    def setUp(self):
        self.provider = GupyJobProvider()

    def test_fixture_shapes_cover_listing_detail_missing_fields(self):
        listing = (ROOT / "fixtures" / "gupy_listing.html").read_text(encoding="utf-8")
        detail = (ROOT / "fixtures" / "gupy_detail.html").read_text(encoding="utf-8")
        self.assertIn("data-testid=\"job-card\"", listing)
        self.assertIn("data-testid=\"job-detail\"", detail)
        jobs = self.provider.normalize_cards((card(), card("9002", title="Analista de Dados",
                                                             company=None, location=None,
                                                             work_mode=None, description=None,
                                                             published_at=None)), captured_at=NOW)
        self.assertEqual(len(jobs), 2)
        self.assertIsNone(jobs[1].company)
        self.assertEqual(jobs[1].confidence.company, "missing")

    def test_identity_normalization_deduplication_and_structure_drift(self):
        duplicate = self.provider.normalize_cards((card(), card()), captured_at=NOW)
        self.assertEqual(len(duplicate), 1)
        self.assertEqual(duplicate[0].stable_key, "gupy:9001")
        self.assertEqual(duplicate[0].url, "https://www.gupy.io/jobs/9001")
        conflict = self.provider.normalize_cards((card(), card(title="Changed structure")), captured_at=NOW)
        self.assertEqual(conflict, ())
        drift = DomCardSnapshot("9001", "https://www.gupy.io/jobs/9001", (("new_field", "x"),))
        with self.assertRaises(ValueError):
            self.provider.normalize_cards((drift,), captured_at=NOW)

    def test_pipeline_matching_catalog_dedupe_and_reopen(self):
        self.assertIsInstance(self.provider, JobProvider)
        with tempfile.TemporaryDirectory(prefix="edgebot-gupy-") as directory:
            path = Path(directory) / "edgebot-jobs.sqlite3"
            with DiscoveredJobStore(path) as store:
                pipeline = JobDiscoveryPipeline(self.provider, store)
                # Provider's pure normalizer supplies the same records the shared CDP reader returns.
                job = self.provider.normalize_cards((card(),), captured_at=NOW)[0]
                match = evaluate_match(job, frozenset({"Python", "SQL"}), POLICY,
                                       location_refs={"são paulo, brazil": "fixture:location:sp"})
                self.assertEqual(match.score, 100)
                self.assertTrue(match.eligible)
                self.assertTrue(store.upsert(job, match))
                self.assertFalse(store.upsert(job, match))
            with DiscoveredJobStore(path) as reopened:
                restored = reopened.get("gupy:9001")
                self.assertEqual(restored[0].title, "Engenheiro Python")
                self.assertTrue(restored[1].eligible)

    def test_only_public_gupy_origins_and_numeric_job_paths_are_canonical(self):
        for url in ("https://www.gupy.io/jobs/9001?access_token=secret",
                    "https://evil.example/jobs/9001", "https://www.gupy.io/jobs/not-a-job"):
            item = DomCardSnapshot("9001", url, card().fields)
            self.assertEqual(self.provider.normalize_cards((item,), captured_at=NOW), ())


if __name__ == "__main__":
    unittest.main(verbosity=2)
