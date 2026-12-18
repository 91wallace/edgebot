"""Explainable matching and verified-claim draft tests; entirely synthetic."""

from datetime import datetime, timezone
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path

from experimental.m2.f3.chrome_cdp import DomCardSnapshot
from experimental.mvp.intelligent_matching import evaluate_opportunity, prepare_application_draft
from experimental.mvp.job_discovery import GupyJobProvider
from experimental.mvp.opportunity_store import OpportunityStore


class IntelligentMatchingTests(unittest.TestCase):
    def make_job(self, description="Required qualifications: Python, SQL\nNice to have: AWS\n5+ years experience",
                 location="Toronto", mode="On-site"):
        fields = (("title", "Data Engineer"), ("company", "Example Co"), ("location", location),
                  ("work_mode", mode), ("description", description), ("published_at", None), ("status", None))
        return GupyJobProvider().normalize_cards(
            (DomCardSnapshot("901", "https://www.gupy.io/jobs/901", fields),),
            captured_at=datetime.now(timezone.utc))[0]

    def test_required_desirable_experience_location_and_mode_are_explained(self):
        profile = SimpleNamespace(skill_ratings={"Python": 8, "SQL": 2}, experience_role="Data Engineer",
                                  experience_period="4 years", experience_description="4 years building data systems")
        result = evaluate_opportunity(self.make_job(), profile, location="São Paulo", work_modes=("remote",), minimum_score=60)
        states = {(item.category, item.requirement.casefold()): item.state for item in result.checks}
        self.assertEqual(states[("required", "python")], "met")
        self.assertEqual(states[("required", "sql")], "unmet")
        self.assertEqual(states[("desirable", "aws")], "unknown")
        self.assertEqual(states[("experience", "5+ anos")], "unmet")
        self.assertEqual(states[("location", "são paulo")], "unmet")
        self.assertEqual(states[("modality", "onsite")], "unmet")
        self.assertFalse(result.eligible)
        self.assertTrue(result.exclusions)

    def test_missing_profile_facts_are_unknown_not_claimed_as_unmet(self):
        profile = SimpleNamespace(skill_ratings={}, experience_role="", experience_period="", experience_description="")
        # Empty ratings are structurally valid evidence of no recorded skills.
        job = self.make_job(description="Required qualifications: Python", location="Worldwide", mode="Remote")
        result = evaluate_opportunity(job, profile, location="Brazil", work_modes=("remote",))
        self.assertEqual(next(c.state for c in result.checks if c.requirement.casefold() == "python"), "unknown")
        self.assertTrue(any(c.state == "unknown" for c in result.checks))
        self.assertFalse(result.eligible)
        self.assertIn("Requisito obrigatório sem comprovação no perfil", result.exclusions)

    def test_draft_contains_only_verified_claims_and_catalog_recovers(self):
        profile = SimpleNamespace(skill_ratings={"Python": 8}, experience_role="Data Engineer",
                                  experience_period="4 years", experience_description="Built ETL pipelines",
                                  education_degree="BSc", education_institution="Verified University",
                                  bio_summary_en="Validated summary", email_primary="private@example.com")
        job = self.make_job(description="Python")
        draft = prepare_application_draft(job, profile)
        self.assertIn("Built ETL pipelines", draft["cover_letter"])
        self.assertIn("Python (nível 8/10)", draft["resume_highlights"])
        self.assertNotIn("private@example.com", str(draft))
        self.assertIn("Não enviar automaticamente", draft["warning"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "edgebot-jobs.sqlite3"
            with OpportunityStore(path) as store:
                store.set_state("gupy:901", "favorite")
                store.save_draft("gupy:901", draft)
            with OpportunityStore(path) as recovered:
                self.assertEqual(recovered.states()["gupy:901"]["status"], "favorite")
                self.assertEqual(recovered.drafts()["gupy:901"]["cover_letter"], draft["cover_letter"])


if __name__ == "__main__":
    unittest.main()
