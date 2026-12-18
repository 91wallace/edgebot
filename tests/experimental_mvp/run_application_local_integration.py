"""End-to-end assisted application flow against a local page in real Chrome."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time
import urllib.request
from urllib.error import URLError
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experimental.m2.f3.chrome_cdp import DomCardSnapshot, ChromeCdpConfig
from experimental.mvp.application_assist import ApplicationAssistStore
from experimental.mvp.chrome_session import ChromeSessionManager, find_chrome_executable
from experimental.mvp.human_tasks import HumanTaskStore
from experimental.mvp.job_discovery import DiscoveredJobStore, LinkedInJobProvider, JobMatch
from experimental.mvp.opportunity_store import OpportunityStore
from experimental.mvp.profile_workspace import ProfileWorkspace


class ApplicationFixture(BaseHTTPRequestHandler):
    authenticated = False
    submissions = 0
    uploaded = False

    def log_message(self, *_args):
        return

    def _send(self, body: bytes, status: int = 200, content_type="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/job-view/124" and not type(self).authenticated:
            self._send(b"""<html><head><style>body{margin:0;font:20px sans-serif}input:first-child{position:fixed;left:20px;top:20px;width:260px;height:42px}input:nth-child(2){position:fixed;left:20px;top:80px;width:260px;height:42px}button{position:fixed;left:20px;top:140px;height:45px}</style></head><body><form method=post action=/login>
                <input id=user name=user placeholder=User><input id=password type=password name=password placeholder=Password>
                <button id=sign-in>Sign in</button></form></body></html>""")
            return
        if self.path.startswith("/job-view/"):
            self._send(b"""<!doctype html><html><body><h1>Example local opportunity</h1>
            <form id=stage-one enctype=multipart/form-data>
              <label>Name<input id=name name=name required></label>
              <label>Email<input id=email name=email type=email required></label>
              <label>Work mode<select id=mode name=mode required><option value=''>Choose</option><option value=remote>Remote</option></select></label>
              <label>Consent<input id=consent name=consent type=checkbox required></label>
              <label>Resume<input id=resume name=resume type=file required></label>
              <button id=continue type=button onclick="document.querySelector('#stage-one').hidden=true;document.querySelector('#stage-two').hidden=false">Continue</button>
            </form>
            <form id=stage-two hidden onsubmit="event.preventDefault();document.body.innerHTML='<h1>Application received</h1><p>Application submitted successfully</p>';fetch('/submit',{method:'POST'})">
              <label>Why this role?<textarea id=motivation name=motivation required></textarea></label>
              <div id=custom role=combobox contenteditable=true aria-required=true tabindex=0 style="position:fixed;left:350px;top:300px;width:260px;height:50px;border:2px solid #345;background:white"></div>
              <button id=submit type=submit>Submit application</button>
            </form></body></html>""")
            return
        self._send(b"<html><body>Fixture</body></html>")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = self.rfile.read(min(length, 2_000_000))
        if self.path == "/login":
            if b"fixture-user" in data and b"fixture-pass" in data:
                type(self).authenticated = True
                self.send_response(303)
                self.send_header("Location", "/job-view/124")
                self.end_headers()
            else:
                self._send(b"invalid", 401)
            return
        if self.path == "/submit":
            type(self).submissions += 1
            self._send(b"ok", content_type="text/plain")
            return
        if self.path.startswith("/upload"):
            type(self).uploaded = b"application/pdf" in data or b"%PDF" in data
            self._send(b"uploaded", content_type="text/plain")
            return
        self._send(b"not found", 404)


def _seed_job(catalog: Path, url: str, source_id: str, title: str):
    provider = LinkedInJobProvider(allow_local_fixture=True)
    job = provider.normalize_cards((DomCardSnapshot(source_id, url, (
        ("title", title), ("company", "Fixture Company"), ("location", "Brasil"),
        ("work_mode", "Remote"), ("description", "Python role; application test"),
        ("published_at", None), ("status", None))),), captured_at=datetime.now(timezone.utc))[0]
    with DiscoveredJobStore(catalog) as jobs:
        jobs.upsert(job, JobMatch(job.stable_key, 90, True, "match_threshold_met"))
    return job


def _seed_approved_resume(catalog: Path, workspace: ProfileWorkspace, job, profile_revision: str):
    document_digest = hashlib.sha256((job.stable_key + "approved-document").encode()).hexdigest()
    content = b"%PDF-1.4\n% EdgeBot synthetic approved resume\n%%EOF"
    artifact_digest = hashlib.sha256(content).hexdigest()
    workspace.save_generated_document(artifact_digest, "pdf", content)
    workspace.save_preparation({"stable_key": job.stable_key, "profile_revision": profile_revision,
        "job_digest": job.evidence.content_sha256, "ats_document_digest": document_digest,
        "artifact_digests": {"resume_pdf": artifact_digest}, "missing_information": []})
    with OpportunityStore(catalog) as opportunities:
        pending = opportunities.request_ats_review(job.stable_key, document_digest=document_digest,
            profile_revision=profile_revision, job_digest=job.evidence.content_sha256)
        opportunities.decide_ats_review(job.stable_key, document_digest=document_digest,
            action="approve", expected_version=pending["version"])
    return document_digest


def main() -> int:
    chrome = find_chrome_executable()
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), ApplicationFixture)
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    root_url = f"http://127.0.0.1:{fixture.server_port}"
    ApplicationFixture.authenticated = False
    ApplicationFixture.submissions = 0
    ApplicationFixture.uploaded = False
    with tempfile.TemporaryDirectory(prefix="edgebot-application-e2e-") as folder:
        root = Path(folder)
        os.environ["LOCALAPPDATA"] = str(root / "local-appdata")
        os.environ["EDGEBOT_CDP_PORT"] = "9222"
        manager = ChromeSessionManager(chrome_executable=chrome,
            cdp_config_factory=lambda port: ChromeCdpConfig(port, timeout_seconds=5,
                allow_auth_routes=True, allow_existing_origin_tabs=True, allow_session_headers=True))
        try:
            manager.open()
            port = manager.adapter.config.port
            os.environ["EDGEBOT_CDP_PORT"] = str(port)
            workspace = ProfileWorkspace(root / "workspace")
            fields = {"full_name": "Fixture Candidate", "email_primary": "candidate@example.test",
                "skill_ratings": {"Python": 8}, "experience_role": "Analyst",
                "experience_period": "2022-2024", "experience_description": "Confirmed Python experience."}
            snapshot = workspace._make_snapshot(fields, {key: "confirmed" for key in fields}, None,
                "fixture", {}, revision_number=1)
            workspace._write({"schema": 1, "owner_id": str(uuid.uuid4()),
                "active_revision": snapshot["revision_id"], "revisions": [snapshot],
                "resume_files": {}, "preparations": [], "exports": [], "generated_documents": {}})
            catalog = root / "edgebot-jobs.sqlite3"
            first = _seed_job(catalog, root_url + "/job-view/123", "123", "Local Python Analyst")
            second = _seed_job(catalog, root_url + "/job-view/124", "124", "Local authenticated Python Analyst")
            digest1 = _seed_approved_resume(catalog, workspace, first, snapshot["revision_id"])
            digest2 = _seed_approved_resume(catalog, workspace, second, snapshot["revision_id"])
            from experimental.mvp import mcp_server
            server = mcp_server.create_server(catalog, workspace)

            async def call(name, args):
                return await server._tool_manager.call_tool(name, args)

            prepared = asyncio.run(call("edgebot_application_prepare", {"stable_key": first.stable_key, "document_digest": digest1}))
            assert prepared["ok"], prepared
            run_id = prepared["application"]["run_id"]
            inspected = asyncio.run(call("edgebot_application_inspect", {"run_id": run_id, "port": port}))
            assert inspected["ok"] and not inspected["login_required"], inspected
            fields_by_id = {field["selector"]: field for form in inspected["forms"] for field in form["fields"]}
            assert {"#name", "#email", "#mode", "#consent", "#resume", "#continue"} <= set(fields_by_id), fields_by_id
            answer_req = asyncio.run(call("edgebot_answer_confirm", {"question": "Why this role?", "category": "motivation",
                "answer": "My confirmed Python experience matches the role.", "evidence": "Owner-confirmed profile and application test.",
                "contexts": [first.stable_key], "profile_revision": snapshot["revision_id"]}))
            assert answer_req["ok"]
            from edgebot_web import _resume_approved_task
            _resume_approved_task(catalog, answer_req["task_id"], workspace)
            mode_req = asyncio.run(call("edgebot_answer_confirm", {"question": "Preferred work mode?", "category": "work_mode",
                "answer": "remote", "evidence": "Owner-confirmed test response.", "contexts": [first.stable_key],
                "profile_revision": snapshot["revision_id"]}))
            _resume_approved_task(catalog, mode_req["task_id"], workspace)
            answers = asyncio.run(call("edgebot_answers_list", {"context": first.stable_key}))
            answer = next(item for item in answers["answers"] if item["question"] == "Why this role?")
            mode_answer = next(item for item in answers["answers"] if item["question"] == "Preferred work mode?")
            filled = asyncio.run(call("edgebot_application_fill", {"run_id": run_id, "port": port, "actions": [
                {"selector": "#name", "source": "profile", "profile_field": "full_name"},
                {"selector": "#email", "source": "profile", "profile_field": "email_primary"},
                {"selector": "#mode", "source": "answer", "answer_id": mode_answer["answer_id"]},
                {"selector": "#consent", "source": "answer", "answer_id": answer["answer_id"], "checked": True}] }))
            assert filled["ok"] and len(filled["filled_fields"]) == 4, filled
            attached = asyncio.run(call("edgebot_application_attach_resume", {"run_id": run_id, "selector": "#resume", "port": port}))
            assert attached["ok"], attached
            advanced = asyncio.run(call("edgebot_application_advance", {"run_id": run_id, "selector": "#continue", "port": port}))
            assert advanced["ok"] and advanced["forms"], advanced
            filled_second = asyncio.run(call("edgebot_application_fill", {"run_id": run_id, "port": port, "actions": [
                {"selector": "#motivation", "source": "answer", "answer_id": answer["answer_id"]}]}))
            assert filled_second["ok"] and filled_second["filled_fields"] == ["#motivation"], filled_second
            custom_pending = asyncio.run(call("edgebot_application_fill", {"run_id": run_id, "port": port, "actions": [
                {"selector": "#custom", "source": "answer", "answer_id": answer["answer_id"]}]}))
            assert custom_pending["ok"] and custom_pending["missing_fields"], custom_pending
            visual = asyncio.run(call("edgebot_application_visual_action", {"run_id": run_id, "port": port,
                "fallback_reason": "unsupported_operation", "actions": [
                    {"kind": "click", "x": 480, "y": 325},
                    {"kind": "type_answer", "field_selector": "#custom", "answer_id": answer["answer_id"]}]}))
            assert visual["ok"] and visual["actions_verified"] == 2, visual
            review = asyncio.run(call("edgebot_application_review", {"run_id": run_id, "port": port}))
            assert review["ok"] and review["ready_for_review"] and all(item["filled"] for item in review["required_fields"]), review
            requested = asyncio.run(call("edgebot_application_authorize_send", {"run_id": run_id, "review_digest": review["review_digest"]}))
            assert requested["ok"] and requested["status"] == "WAITING_FOR_OWNER_APPROVAL", requested
            _resume_approved_task(catalog, requested["task_id"], workspace)
            submitted = asyncio.run(call("edgebot_application_submit", {"run_id": run_id, "submit_selector": "#submit", "port": port}))
            assert submitted["ok"] and submitted["status"] == "SUBMITTED", submitted
            assert ApplicationFixture.submissions == 1

            # Login is detected from the same second fixture job and starts AUTH-REMOTE automatically.
            prepared_login = asyncio.run(call("edgebot_application_prepare", {"stable_key": second.stable_key, "document_digest": digest2}))
            assert prepared_login["ok"]
            login_run = prepared_login["application"]["run_id"]
            waiting = asyncio.run(call("edgebot_application_inspect", {"run_id": login_run, "port": port,
                "auth_bind_address": "127.0.0.1"}))
            assert waiting["ok"] and waiting["login_required"] and waiting["auth_remote"]["ok"], waiting
            auth_task = waiting["auth_remote"]["task_id"]
            bridge = mcp_server._REMOTE_AUTH[auth_task][0]
            page = urllib.request.urlopen(bridge.url, timeout=3).read().decode()
            assert "EdgeBot" in page
            urllib.request.urlopen(bridge.url.rstrip("/") + "/screen", timeout=3).read()
            cdp = mcp_server._REMOTE_AUTH[auth_task][1].adapter
            width, height = cdp.visual_viewport()
            bridge._perform({"kind": "tap", "x": 120 / width, "y": 35 / height})
            bridge._perform({"kind": "type", "text": "fixture-user"})
            bridge._perform({"kind": "key", "keys": ["TAB"]})
            bridge._perform({"kind": "type", "text": "fixture-pass"})
            rect = __import__("experimental.m2.f3.chrome_cdp", fromlist=["_remote_value"])._remote_value(cdp._page.command(
                "Runtime.evaluate", {"expression": "(()=>{let r=document.querySelector('#sign-in').getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2}})()", "returnByValue": True}, 5, threading.Event()))
            bridge._perform({"kind": "tap", "x": rect["x"] / width, "y": rect["y"] / height})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with ApplicationAssistStore(catalog) as store:
                    resumed = store.get_run(login_run)
                if resumed["status"] == "AUTHENTICATED_RESUME_REQUIRED":
                    break
                time.sleep(.1)
            assert resumed["status"] == "AUTHENTICATED_RESUME_REQUIRED", {"run": resumed,
                "bridge_closed": bridge.closed, "fixture_authenticated": ApplicationFixture.authenticated,
                "bridge_url": cdp.inspect_page().url}
            assert bridge.closed, "temporary auth bridge did not close"
            recovered = asyncio.run(call("edgebot_application_resume", {"run_id": login_run, "port": port}))
            assert recovered["ok"] and recovered["replay_performed"] is False, recovered
            try:
                urllib.request.urlopen(bridge.url, timeout=1)
                raise AssertionError("temporary remote auth listener remained open")
            except (URLError, OSError):
                pass

            # Simulated interruption inside a click is inspected but never replayed.
            with ApplicationAssistStore(catalog) as store:
                run = store.get_run(login_run)
                store.checkpoint(login_run, status="ADVANCING", page_url=run["page_url"],
                    checkpoint={**run["checkpoint"], "phase": "step_action_in_progress", "pending_selector": "#continue"})
            recovery = asyncio.run(call("edgebot_application_resume", {"run_id": login_run, "port": port}))
            assert recovery["ok"] and recovery["manual_review_required"] and not recovery["replay_performed"], recovery
            print("Assisted application localhost integration PASS: inspect, confirmed answers, HTML fill, GUI-FALLBACK field repair, approved attachment, multi-step flow, owner-gated simulated send, auth pause/resume, and interruption reconciliation.")
        finally:
            manager.close()
            fixture.shutdown()
            fixture.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
