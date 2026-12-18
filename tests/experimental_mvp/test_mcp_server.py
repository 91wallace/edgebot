"""MCP workflow persistence and real stdio protocol smoke test."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone

from experimental.m2.f3.chrome_cdp import DomCardSnapshot
from experimental.mvp.human_tasks import HumanTaskStore
from experimental.mvp.job_discovery import DiscoveredJobStore, GupyJobProvider, CathoJobProvider, JobMatch
from experimental.mvp.opportunity_store import OpportunityStore
from experimental.mvp.profile_workspace import ProfileWorkspace


class MCPWorkflowTests(unittest.TestCase):
    def test_catho_public_job_normalization_and_catalog_deduplication(self):
        now = datetime.now(timezone.utc)
        fields = (("title", "Desenvolvedora Python"), ("company", "Empresa Catho"),
            ("location", "São Paulo, SP"), ("work_mode", "Home office remoto"),
            ("description", "Requisitos: Python e SQL"), ("published_at", None), ("status", None))
        provider = CathoJobProvider()
        cards = (DomCardSnapshot("78001", "https://www.catho.com.br/vagas/desenvolvedora-python/78001/", fields),)
        job = provider.normalize_cards(cards, captured_at=now)[0]
        self.assertEqual((job.source, job.stable_key, job.url),
            ("catho", "catho:78001", "https://www.catho.com.br/vagas/78001"))
        self.assertEqual(job.work_mode, "remote")
        with tempfile.TemporaryDirectory(prefix="edgebot-catho-catalog-") as folder:
            path = Path(folder) / "edgebot-jobs.sqlite3"
            match = JobMatch(job.stable_key, 0, False, "awaiting_validated_profile")
            with DiscoveredJobStore(path) as store:
                self.assertTrue(store.upsert(job, match))
                self.assertFalse(store.upsert(job, match))
            with OpportunityStore(path) as opp:
                opp.set_state(job.stable_key, "favorite")

    def test_ats_approval_is_bound_to_exact_document_profile_and_job(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-ats-review-") as folder:
            path = Path(folder) / "edgebot-jobs.sqlite3"
            key = "remotive:12345"
            profile_revision = "a" * 24
            job_digest = "b" * 64
            version_digest = "c" * 64
            with OpportunityStore(path) as store:
                pending = store.request_ats_review(key, document_digest=version_digest,
                    profile_revision=profile_revision, job_digest=job_digest)
                self.assertEqual(pending["status"], "pending_review")
                with self.assertRaises(RuntimeError):
                    store.decide_ats_review(key, document_digest="d" * 64, action="approve",
                                            expected_version=pending["version"])
                approved = store.decide_ats_review(key, document_digest=version_digest,
                    action="approve", expected_version=pending["version"])
                self.assertEqual(approved["status"], "approved")
                changed = store.request_ats_review(key, document_digest="e" * 64,
                    profile_revision=profile_revision, job_digest=job_digest)
                self.assertEqual(changed["status"], "pending_review")
                self.assertGreater(changed["version"], approved["version"])
                rejected = store.decide_ats_review(key, document_digest="e" * 64,
                    action="reject", expected_version=changed["version"])
                self.assertEqual(rejected["status"], "rejected")
                self.assertEqual(store.request_ats_review(key, document_digest="e" * 64,
                    profile_revision=profile_revision, job_digest=job_digest)["status"], "rejected")

    def test_only_one_persistent_discovery_can_run_across_store_instances(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-mcp-search-lock-") as folder:
            path = Path(folder) / "edgebot-jobs.sqlite3"
            first = HumanTaskStore(path)
            second = HumanTaskStore(path)
            try:
                first.start_operation("job_discovery", message="Busca Remotive",
                    checkpoint={"resume_action": "repeat-public-discovery", "config": {"sources": ["remotive"]}},
                    execution_id="search-one", source="remotive")
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    second.start_operation("job_discovery", message="Busca Ashby",
                        checkpoint={"resume_action": "repeat-public-discovery", "config": {"sources": ["ashby"]}},
                        execution_id="search-two", source="ashby")
            finally:
                first.close()
                second.close()

    def test_stdio_client_negotiates_and_lists_real_server_tools(self):
        async def exercise(catalog: Path):
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            python = Path(os.environ.get("EDGEBOT_TEST_PYTHON", sys.executable))
            params = StdioServerParameters(command=str(python), args=["-m", "experimental.mvp.mcp_server",
                "--catalog", str(catalog)], cwd=str(Path.cwd()))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    response = await session.list_tools()
                    names = {tool.name for tool in response.tools}
                    profile = await session.call_tool("edgebot_profile_get", {})
                    preferences = await session.call_tool("edgebot_search_preferences", {})
                    return names, profile, preferences

        with tempfile.TemporaryDirectory(prefix="edgebot-mcp-protocol-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            tools, profile, preferences = asyncio.run(exercise(catalog))
        self.assertIn("edgebot_profile_get", tools)
        self.assertIn("edgebot_search_start", tools)
        self.assertIn("edgebot_ats_review", tools)
        self.assertIn("edgebot_application_prepare", tools)
        self.assertIn("edgebot_application_inspect", tools)
        self.assertIn("edgebot_application_fill", tools)
        self.assertIn("edgebot_application_attach_resume", tools)
        self.assertIn("edgebot_application_advance", tools)
        self.assertIn("edgebot_application_visual_action", tools)
        self.assertIn("edgebot_application_review", tools)
        self.assertIn("edgebot_application_authorize_send", tools)
        self.assertIn("edgebot_application_submit", tools)
        self.assertIn("edgebot_application_status", tools)
        self.assertIn("edgebot_application_resume", tools)
        self.assertIn("edgebot_answer_confirm", tools)
        self.assertIn("edgebot_answers_list", tools)
        self.assertIn("edgebot_browser_discover", tools)
        self.assertIn("edgebot_browser_inspect", tools)
        self.assertIn("edgebot_company_research", tools)
        self.assertIn("edgebot_auth_remote_start", tools)
        self.assertIn("edgebot_auth_remote_status", tools)
        self.assertIn("edgebot_auth_remote_cancel", tools)
        preferences_payload = preferences.content[0].text if preferences.content else ""
        self.assertIn("catho_cdp", preferences_payload)
        self.assertFalse(profile.isError)
        self.assertFalse(preferences.isError)

    def test_mcp_ats_version_cannot_be_used_until_owner_checkpoint_approval(self):
        async def call(server, name, arguments):
            return await server._tool_manager.call_tool(name, arguments)

        with tempfile.TemporaryDirectory(prefix="edgebot-mcp-ats-flow-") as folder:
            root = Path(folder)
            catalog = root / "edgebot-jobs.sqlite3"
            workspace = ProfileWorkspace(root / "profile")
            fields = {"full_name": "Fixture Candidate", "bio_summary_pt": "Experiência confirmada em Python.",
                "skill_ratings": {"Python": 8}, "experience_role": "Analista de dados",
                "experience_period": "2022-2024", "experience_description": "Análise de dados com Python.",
                "education_degree": "Tecnologia", "education_institution": "Instituto de teste"}
            snapshot = workspace._make_snapshot(fields, {key: "confirmed" for key in fields}, None,
                "fixture", {}, revision_number=1)
            workspace._write({"schema": 1, "owner_id": str(uuid.uuid4()),
                "active_revision": snapshot["revision_id"], "revisions": [snapshot],
                "resume_files": {}, "preparations": [], "exports": [], "generated_documents": {}})
            job = GupyJobProvider().normalize_cards((DomCardSnapshot("901",
                "https://www.gupy.io/jobs/901", (("title", "Analista Python"), ("company", "Example Co"),
                ("location", "São Paulo"), ("work_mode", "Remote"),
                ("description", "Python role. Apply now."), ("published_at", None), ("status", None))),),
                captured_at=datetime.now(timezone.utc))[0]
            with DiscoveredJobStore(catalog) as jobs:
                jobs.upsert(job, JobMatch(job.stable_key, 0, False, "awaiting_validated_profile"))
            from experimental.mvp import mcp_server
            server = mcp_server.create_server(catalog, workspace)
            generated = asyncio.run(call(server, "edgebot_ats_prepare", {"stable_key": job.stable_key}))
            self.assertTrue(generated["ok"])
            raw_workspace = workspace.path.read_bytes()
            if os.name == "nt":
                self.assertTrue(raw_workspace.startswith(b"EDGEBOT-DPAPI-1\n"))
                self.assertNotIn(b"Fixture Candidate", raw_workspace)
            else:
                self.assertTrue(raw_workspace.startswith(b"EDGEBOT-USERONLY-1\n"))
                self.assertEqual(os.stat(workspace.path).st_mode & 0o777, 0o600)
            digest = generated["document_digest"]
            preparation = workspace.preparations(job.stable_key)[-1]
            artifact_digest = preparation["artifact_digests"]["resume_pdf"]
            self.assertTrue(workspace.generated_document(artifact_digest, "pdf").startswith(b"%PDF-"))
            blocked = asyncio.run(call(server, "edgebot_application_prepare",
                {"stable_key": job.stable_key, "document_digest": digest}))
            self.assertEqual(blocked["error"]["code"], "approval_required")
            requested = asyncio.run(call(server, "edgebot_ats_review_request",
                {"stable_key": job.stable_key, "document_digest": digest}))
            self.assertTrue(requested["ok"])
            from edgebot_web import _resume_approved_task
            approved = _resume_approved_task(catalog, requested["task_id"], workspace)
            self.assertEqual(approved["result"]["document_digest"], digest)
            prepared = asyncio.run(call(server, "edgebot_application_prepare",
                {"stable_key": job.stable_key, "document_digest": digest}))
            self.assertTrue(prepared["ok"])
            self.assertFalse(prepared["application"]["send_enabled"])
            self.assertTrue(prepared["application"]["run_id"])

    def test_confirmed_answer_store_and_owner_gated_send_authorization(self):
        from experimental.mvp.application_assist import ApplicationAssistStore
        from edgebot_web import _resume_approved_task
        with tempfile.TemporaryDirectory(prefix="edgebot-answer-bank-") as folder:
            path = Path(folder) / "edgebot-jobs.sqlite3"
            with ApplicationAssistStore(path) as store:
                answer = store.confirm_answer("Disponibilidade?", "work_mode", "Remoto",
                    "Confirmado pelo proprietário no perfil", ["remotive:12345", "remotive"], "a" * 24)
                run = store.create_run("remotive:12345", "b" * 64, "a" * 24,
                    {"phase": "ready_for_review", "filled_values": {"#name": {"value": "Ana"}}})
                run = store.checkpoint(run["run_id"], status="READY_FOR_REVIEW", page_url="https://jobs.example/apply",
                    checkpoint=run["checkpoint"])
                digest = store.review_digest(run, run["checkpoint"]["filled_values"])
                run = store.checkpoint(run["run_id"], status="READY_FOR_REVIEW", page_url=run["page_url"],
                    checkpoint={**run["checkpoint"], "review_digest": digest})
                self.assertEqual(store.answers("remotive")[0]["answer_id"], answer["answer_id"])
                with self.assertRaises(ValueError):
                    store.authorize(run["run_id"], "0" * 64)
            with HumanTaskStore(path) as tasks:
                approval = tasks.create("operation_approval", message="Authorize local fixture send",
                    checkpoint={"resume_action": "approve-application-send", "decision_scope": "application_send",
                        "run_id": run["run_id"], "review_digest": digest, "stable_key": run["stable_key"],
                        "document_digest": run["document_digest"]})
            authorized = _resume_approved_task(path, approval["task_id"], ProfileWorkspace(Path(folder) / "profile"))
            self.assertTrue(authorized["result"]["one_time"])
            with ApplicationAssistStore(path) as store:
                self.assertEqual(store.get_run(run["run_id"])["status"], "SEND_AUTHORIZED")


if __name__ == "__main__":
    unittest.main()
