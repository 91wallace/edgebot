"""Loopback API and catalog-backed local UI checks."""

from datetime import datetime, timezone
from contextlib import closing
from http.client import HTTPConnection
import json
import io
import re
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from zipfile import ZipFile
from types import SimpleNamespace
from datetime import datetime, timezone
from unittest.mock import patch

from experimental.m2.f3.chrome_cdp import DomCardSnapshot
from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.job_discovery import DiscoveredJobStore, GupyJobProvider, evaluate_match
from experimental.mvp.job_discovery import JobDiscoveryPipeline
from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.opportunity_store import OpportunityStore
from experimental.mvp.profile_workspace import ProfileWorkspace, render_docx, render_pdf
from pypdf import PdfReader
from experimental.mvp.remotive_provider import RemotiveJobProvider, RemotiveUnavailableError, SearchCancelledError
import edgebot_web
from edgebot_web import make_handler, ThreadingHTTPServer


class WebUiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="edgebot-web-")
        self.catalog = Path(self.temp.name) / "edgebot-jobs.sqlite3"
        self.workspace = ProfileWorkspace(Path(self.temp.name) / "profile")
        self.profile = SimpleNamespace(skill_ratings={"Python": 8, "SQL": 6}, experience_role="Engenheiro Python",
                                       experience_period="5 years", experience_description="Python SQL APIs",
                                       education_degree="", education_institution="", bio_summary_en="", bio_summary_pt="")
        self.start_server()
        fields = (("title", "Engenheiro Python"), ("company", "Empresa Local"),
                  ("location", "São Paulo, Brazil"), ("work_mode", "Remoto"),
                  ("description", "Python SQL APIs"), ("published_at", "2026-11-10T12:00:00Z"),
                  ("status", None))
        job = GupyJobProvider().normalize_cards((DomCardSnapshot(
            "9001", "https://www.gupy.io/jobs/9001", fields),),
            captured_at=datetime.now(timezone.utc))[0]
        policy = MatchPolicy(frozenset({"python", "sql"}), 50,
                             frozenset({"fixture:location:sp"}), frozenset({"remote"}))
        match = evaluate_match(job, frozenset({"Python", "SQL"}), policy,
                               location_refs={"são paulo, brazil": "fixture:location:sp"})
        with DiscoveredJobStore(self.catalog) as store:
            store.upsert(job, match)
            store.record_run("gupy", datetime.now(timezone.utc).isoformat(), "completed", 1)

    def tearDown(self):
        self.stop_server()
        self.temp.cleanup()

    def stop_server(self):
        if getattr(self, "server", None) is None:
            return
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.server = None

    def start_server(self, search_service=None, use_workspace_profile=False, chrome_session_factory=None,
                     navigation_search_service=None, gui_fallback_factory=None, gui_compatibility=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.catalog, search_service=search_service,
                                                                      navigation_search_service=navigation_search_service,
                                                                      gui_fallback_factory=gui_fallback_factory,
                                                                      gui_compatibility=gui_compatibility,
                                                                      pairing_code="test-pairing-code",
                                                                      profile_loader=None if use_workspace_profile else lambda: self.profile,
                                                                      workspace_factory=lambda: self.workspace,
                                                                      chrome_session_factory=chrome_session_factory))
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.port = server.server_port
        auth_status, auth = self.request("GET", "/api/auth/status")
        if auth_status != 200:
            return
        if not auth["initialized"]:
            self.request("POST", "/api/auth/setup", {"pairing_code": "test-pairing-code", "password": "synthetic-test-password"})
        else:
            self.request("POST", "/api/auth/login", {"password": "synthetic-test-password"})

    def replace_server(self, search_service):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.start_server(search_service)

    def request(self, method, path, body=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        encoded = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if encoded is not None else {}
        headers["Host"] = f"127.0.0.1:{self.port}"
        if method != "GET" or not path.startswith("/api/auth/callback"):
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if getattr(self, "session_cookie", None):
            headers["Cookie"] = self.session_cookie
        if method in {"POST", "PUT"} and (not path.startswith("/api/auth/") or path == "/api/auth/revoke-all") and getattr(self, "csrf", None):
            headers["X-CSRF-Token"] = self.csrf
        if path.startswith("/api/auth/simulated/") and getattr(self, "csrf", None):
            headers["X-CSRF-Token"] = self.csrf
        if path.startswith("/api/auth/flows/") and path.endswith("/revoke") and getattr(self, "csrf", None):
            headers["X-CSRF-Token"] = self.csrf
        connection.request(method, path, encoded, headers)
        response = connection.getresponse()
        raw = response.read()
        set_cookie = response.getheader("Set-Cookie")
        content_type = response.getheader("Content-Type", "")
        connection.close()
        if set_cookie and "edgebot_session=" in set_cookie:
            self.session_cookie = set_cookie.split(";", 1)[0]
        payload = json.loads(raw) if content_type.startswith("application/json") else raw.decode("latin1")
        if isinstance(payload, dict) and payload.get("csrf"):
            self.csrf = payload["csrf"]
        return response.status, payload

    def test_owner_auth_screens_are_mobile_friendly_and_recovery_is_local(self):
        setup = edgebot_web._owner_login_html(setup=True)
        self.assertIn("Bem-vindo ao EdgeBot", setup)
        self.assertIn("Vamos proteger seu painel. Você só precisa fazer isso uma vez.", setup)
        self.assertIn("Código de segurança", setup)
        self.assertIn("Digite o código mostrado na janela do EdgeBot no computador. Ele vale por 15 minutos.", setup)
        self.assertIn("Use pelo menos 12 caracteres. Nos próximos acessos, você precisará apenas desta senha.", setup)
        self.assertIn("Confirme sua senha", setup)
        self.assertIn("Criar senha e entrar", setup)
        self.assertIn("type=\"button\" aria-label=\"Mostrar senha\"", setup)
        self.assertIn("min-height:100dvh", setup)
        self.assertIn("@media(max-width:360px)", setup)
        self.assertIn("As senhas não coincidem.", setup)
        login = edgebot_web._owner_login_html()
        self.assertIn("Entrar no EdgeBot", login)
        self.assertIn("Sua senha", login)
        self.assertIn(">Entrar</button>", login)
        self.assertNotIn("Código de segurança", login)
        self.assertNotIn("id=\"pairing\"", login)
        self.assertNotIn("id=\"confirm\"", login)

        missing_catalog = Path(self.temp.name) / "must-not-be-created.sqlite3"
        with self.assertRaisesRegex(ValueError, "catálogo existente"):
            edgebot_web._reset_owner_password_locally(missing_catalog, "a replacement owner password")
        self.assertFalse(missing_catalog.exists())

        with closing(sqlite3.connect(self.catalog)) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS recovery_fixture (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("INSERT OR REPLACE INTO recovery_fixture VALUES('keep', 'untouched')")
        old_cookie = self.session_cookie
        edgebot_web._reset_owner_password_locally(self.catalog, "a replacement owner password")
        self.assertEqual(self.request("GET", "/api/auth/status")[1]["authenticated"], False)
        with closing(sqlite3.connect(self.catalog)) as db:
            self.assertEqual(db.execute("SELECT value FROM recovery_fixture WHERE id='keep'").fetchone()[0], "untouched")
        self.assertEqual(self.request("POST", "/api/auth/login", {"password": "a replacement owner password"})[0], 200)
        self.assertNotEqual(self.session_cookie, old_cookie)

    def test_catalog_list_filters_details_history_and_ui(self):
        status, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(len(jobs["jobs"]), 1)
        self.assertEqual(jobs["jobs"][0]["score"], 100)
        self.assertEqual(self.request("GET", "/api/jobs?source=linkedin")[1]["jobs"], [])
        self.assertEqual(self.request("GET", "/api/jobs?q=empresa")[1]["jobs"][0]["source"], "gupy")
        detail_status, detail = self.request("GET", "/api/jobs/gupy:9001")
        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["description"], "Python SQL APIs")
        self.assertEqual(len(self.request("GET", "/api/history")[1]["items"]), 1)
        self.assertEqual(jobs["jobs"][0]["opportunity"]["status"], "new")
        self.assertIn("Iniciar busca", self.request("GET", "/")[1])

    def test_explainable_matching_status_and_verified_draft_survive_reopen(self):
        config = {"role": "Engenheiro Python", "keywords": ["Python", "SQL"], "sources": ["gupy"],
                  "location": "São Paulo", "work_modes": ["remote"], "minimum_score": 40}
        self.request("PUT", "/api/config", config)
        status, matched = self.request("POST", "/api/matching/recalculate")
        self.assertEqual(status, 200, matched)
        self.assertEqual(matched["evaluated"], 1)
        job = self.request("GET", "/api/jobs")[1]["jobs"][0]
        self.assertTrue(job["assessment"]["checks"])
        self.assertIsInstance(job["assessment"]["score"], int)
        self.assertIn("summary", job["assessment"])
        state_status, state = self.request("POST", "/api/opportunities/gupy%3A9001/state", {"status": "favorite"})
        self.assertEqual(state_status, 200)
        self.assertEqual(state["status"], "favorite")
        draft_status, draft = self.request("POST", "/api/opportunities/gupy%3A9001/prepare")
        self.assertEqual(draft_status, 200)
        self.assertEqual(draft["state"], "preparing")
        self.assertIn("não enviar", draft["warning"].casefold())
        with OpportunityStore(self.catalog) as recovered:
            self.assertEqual(recovered.states()["gupy:9001"]["status"], "preparing")
            self.assertEqual(recovered.drafts()["gupy:9001"]["url"], "https://www.gupy.io/jobs/9001")
        detail = self.request("GET", "/api/jobs/gupy:9001")[1]
        self.assertEqual(detail["opportunity"]["status"], "preparing")
        self.assertIn("resume_highlights", detail["draft"])

    def test_configuration_validation_and_same_catalog_persistence(self):
        config = {"role": "Desenvolvedor", "keywords": ["Python", "SQL"],
                  "sources": ["gupy"], "location": "Remoto",
                  "work_modes": ["remote"], "minimum_score": 75, "ashby_board": ""}
        self.assertEqual(self.request("PUT", "/api/config", config)[0], 200)
        self.assertEqual(self.request("GET", "/api/config")[1], config)
        invalid = {**config, "sources": ["unknown"]}
        self.assertEqual(self.request("PUT", "/api/config", invalid)[0], 400)
        with DiscoveredJobStore(self.catalog) as store:
            self.assertEqual(store.get_config("web-ui"), config)

    def test_profile_import_confirmation_exports_and_recovery(self):
        self.assertEqual(self.request("POST", "/api/profile/export", {"kind": "resume", "format": "pdf"})[0], 409)
        synthetic = render_pdf([("title", "PESSOA FICTÍCIA"), ("body", "Experiência de teste com Python.")])
        boundary = "----edgebot-fixture"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"resume\"; filename=\"synthetic.pdf\"\r\n"
                "Content-Type: application/pdf\r\n\r\n").encode() + synthetic + f"\r\n--{boundary}--\r\n".encode()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("POST", "/api/profile/import", body,
                     {"Content-Type": f"multipart/form-data; boundary={boundary}", "Cookie": self.session_cookie, "X-CSRF-Token": self.csrf})
        response = conn.getresponse()
        imported = json.loads(response.read())
        conn.close()
        self.assertEqual(response.status, 200, imported)
        self.assertEqual(imported["state"], "incomplete")
        self.assertTrue(all(state != "confirmed" for state in imported["field_states"].values()))
        values = {"full_name": "Pessoa Fictícia", "bio_summary_pt": "Profissional de teste com experiência confirmada.",
                  "skill_ratings": {"Python": 8}, "experience_role": "Engenheira de software",
                  "experience_description": "Desenvolvimento de sistemas de teste.", "experience_period": "2020 a 2024"}
        status, profile = self.request("POST", "/api/profile/save", {"values": values,
                                                "confirmed_fields": list(values), "unknown_fields": ["email_primary"]})
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile["state"], "ready")
        self.assertEqual(len(profile["history"]), 2)
        self.assertEqual(self.request("POST", "/api/profile/preview", {"kind": "resume"})[0], 200)
        self.assertFalse(hasattr(self.workspace.profile_for_matching(), "email_primary"))
        status, pdf = self.request("POST", "/api/profile/export", {"kind": "resume", "format": "pdf"})
        self.assertEqual(status, 200)
        self.assertTrue(pdf.startswith("%PDF-"))
        self.assertIn("Profissional de teste", PdfReader(io.BytesIO(pdf.encode("latin1"))).pages[0].extract_text())
        status, docx = self.request("POST", "/api/profile/export", {"kind": "resume", "format": "docx"})
        self.assertEqual(status, 200)
        self.assertTrue(docx.startswith("PK"))
        with ZipFile(io.BytesIO(docx.encode("latin1"))) as archive:
            self.assertIn("word/styles.xml", archive.namelist())
            self.assertIn("COMPETÊNCIAS TÉCNICAS", archive.read("word/document.xml").decode())
        reopened = ProfileWorkspace(self.workspace.root)
        self.assertEqual(reopened.public_profile()["revision_id"], profile["revision_id"])
        raw = reopened.path.read_bytes()
        self.assertNotIn("Pessoa Fictícia".encode(), raw)
        self.assertEqual(len(reopened.exports()), 2)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.start_server(use_workspace_profile=True)
        status, prepared = self.request("POST", "/api/opportunities/gupy%3A9001/prepare")
        self.assertEqual(status, 200, prepared)
        self.assertEqual(prepared["profile_revision"], profile["revision_id"])
        status, targeted_pdf = self.request("POST", "/api/opportunities/gupy%3A9001/export",
                                            {"kind": "resume", "format": "pdf"})
        self.assertEqual(status, 200)
        self.assertTrue(targeted_pdf.startswith("%PDF-"))
        status, letter = self.request("POST", "/api/opportunities/gupy%3A9001/export",
                                      {"kind": "letter", "format": "docx"})
        self.assertEqual(status, 200)
        self.assertTrue(letter.startswith("PK"))
        with self.assertRaises(ValueError):
            render_pdf([])
        with self.assertRaises(ValueError):
            render_docx([])

    def test_noop_profile_edit_keeps_distinct_revision_identity(self):
        self.workspace.import_resume("synthetic.pdf", render_pdf([("body", "synthetic resume")]))
        values = {"bio_summary_pt": "Resumo profissional sintético confirmado."}
        first = self.workspace.update_profile(values, ["bio_summary_pt"])
        second = self.workspace.update_profile(values, ["bio_summary_pt"])
        self.assertNotEqual(first["revision_id"], second["revision_id"])
        self.assertEqual([entry["revision_number"] for entry in second["history"]], [1, 2, 3])

    def test_search_reports_sources_unavailable_without_external_navigation(self):
        with DiscoveredJobStore(self.catalog) as store:
            current = store.get_config("web-ui")
            store.set_config("web-ui", {**(current or {}), "sources": ["linkedin"]})
        status, response = self.request("POST", "/api/search", {})
        self.assertEqual(status, 409)
        self.assertIn("LinkedIn/Gupy ainda não", response["error"])

    def test_chrome_session_api_is_loopback_and_does_not_expose_profile_data(self):
        class Session:
            state = "closed"

            def status(self):
                return {"state": self.state, "persistent_profile": True,
                        "cdp_address": "127.0.0.1" if self.state == "running" else None}

            def open(self):
                self.state = "running"
                return self.status()

            def close(self):
                self.state = "closed"
                return self.status()

        self.stop_server()
        session = Session()
        self.start_server(chrome_session_factory=lambda: session)
        self.assertEqual(self.request("GET", "/api/chrome/session")[1]["state"], "closed")
        opened_status, opened = self.request("POST", "/api/chrome/session/open")
        self.assertEqual(opened_status, 200)
        self.assertEqual(opened["cdp_address"], "127.0.0.1")
        self.assertNotIn("cookie", json.dumps(opened).casefold())
        closed_status, closed = self.request("POST", "/api/chrome/session/close")
        self.assertEqual(closed_status, 200)
        self.assertEqual(closed["state"], "closed")

    def test_owner_auth_blocks_anonymous_csrf_logout_and_revoke_all(self):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        connection.request("GET", "/api/jobs", headers={"Host": f"127.0.0.1:{self.port}"})
        response = connection.getresponse(); response.read(); connection.close()
        self.assertEqual(response.status, 401)
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        body = json.dumps({"request_type": "mfa", "synthetic": True}).encode()
        connection.request("POST", "/api/human/tasks", body,
                           {"Host": f"127.0.0.1:{self.port}", "Cookie": self.session_cookie,
                            "Content-Type": "application/json", "X-CSRF-Token": "wrong"})
        response = connection.getresponse(); response.read(); connection.close()
        self.assertEqual(response.status, 403)
        for _ in range(4):
            self.request("POST", "/api/auth/logout")
            status, _ = self.request("POST", "/api/auth/login", {"password": "wrong synthetic password"})
            self.assertEqual(status, 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {"password": "wrong synthetic password"})[0], 401)
        status, _ = self.request("POST", "/api/auth/login", {"password": "wrong synthetic password"})
        self.assertEqual(status, 429)
        db = sqlite3.connect(self.catalog)
        try:
            db.execute("DELETE FROM local_auth_attempts")
            db.commit()
        finally:
            db.close()
        self.request("POST", "/api/auth/login", {"password": "synthetic-test-password"})
        status, _ = self.request("POST", "/api/auth/revoke-all", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/jobs")[0], 401)

    def test_human_intervention_api_persists_and_rejects_cross_origin_or_secrets(self):
        status, task = self.request("POST", "/api/human/tasks", {"request_type": "mfa"})
        self.assertEqual(status, 201)
        self.assertEqual(task["state"], "WAITING_FOR_HUMAN")
        self.assertNotIn("password", json.dumps(task).casefold())
        self.assertNotIn("cookie", json.dumps(task).casefold())
        self.assertEqual(self.request("POST", f"/api/human/tasks/{task['task_id']}/approve", {})[0], 400)
        self.assertEqual(self.request("GET", "/api/human/tasks")[1]["items"][0]["task_id"], task["task_id"])
        login_status, login_task = self.request("POST", "/api/human/tasks", {"request_type": "login"})
        self.assertEqual(login_status, 201)
        self.assertEqual(self.request("POST", f"/api/human/tasks/{login_task['task_id']}/approve", {})[0], 400)
        persisted_login = next(item for item in self.request("GET", "/api/human/tasks")[1]["items"]
                               if item["task_id"] == login_task["task_id"])
        self.assertEqual(persisted_login["state"], "WAITING_FOR_HUMAN")
        status, error = self.request("POST", "/api/human/tasks", {"request_type": "login", "password": "secret"})
        self.assertEqual(status, 400)

    def test_real_chrome_executor_routes_local_failure_to_gui_and_verifies_result(self):
        from http.server import BaseHTTPRequestHandler
        from experimental.mvp.chrome_session import ChromeSessionManager, find_chrome_executable
        from experimental.mvp.gui_interaction import GuiAction, execute_authorized_gui_fallback
        from experimental.mvp.gui_interaction import GuiCancelled
        from experimental.mvp.human_tasks import HumanTaskStore
        from experimental.mvp.task_executor import RouteFailure

        try:
            executable = find_chrome_executable()
        except Exception as exc:
            self.skipTest(f"Google Chrome is not installed: {type(exc).__name__}")

        class LocalApp(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'''<!doctype html><meta charset="utf-8"><title>Local EdgeBot GUI fixture</title>
<label for="query">Fixture query</label><input id="query" style="position:absolute;left:40px;top:80px;width:240px;height:40px">
<button id="run" type="button" style="position:absolute;left:40px;top:150px;width:180px;height:42px" onclick="document.querySelector('#result').textContent=document.querySelector('#query').value+' verified'">Run local task</button>
<output id="result" style="position:absolute;left:40px;top:220px"></output>'''
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        app_server = ThreadingHTTPServer(("127.0.0.1", 0), LocalApp)
        app_thread = threading.Thread(target=app_server.serve_forever, daemon=True)
        app_thread.start()
        origin = f"http://127.0.0.1:{app_server.server_port}"
        manager = ChromeSessionManager(root=Path(self.temp.name) / "ChromeFixture",
                                       chrome_executable=executable)
        self.stop_server()
        try:
            manager.open()
            gui, tab = manager.open_gui_tab(origin + "/fixture")

            def api_failure(*_args):
                raise RouteFailure("temporarily_unavailable", retryable=True)

            def navigation_failure(*_args):
                raise RouteFailure("navigation_failed", retryable=True)

            def gui_fallback(catalog, operation, _config, reason, on_session):
                with HumanTaskStore(catalog) as tasks:
                    result = execute_authorized_gui_fallback(store=tasks,
                        parent_task_id=operation["task_id"], adapter=gui,
                        fallback_reason=reason,
                        allowed_actions=frozenset({"capture", "click", "type_text"}),
                        actions=(GuiAction("click", x=100, y=100),
                                 GuiAction("type_text", text="local fixture"),
                                 GuiAction("click", x=100, y=170)),
                        max_actions=10, timeout_seconds=30, on_session=on_session)
                return {**result, "found_count": 1, "new_count": 1}

            self.start_server(search_service=api_failure, navigation_search_service=navigation_failure,
                              gui_fallback_factory=gui_fallback,
                              gui_compatibility=lambda _operation, _config: True,
                              chrome_session_factory=lambda: manager)
            status, config = self.request("GET", "/api/config")
            self.assertEqual(status, 200)
            self.request("PUT", "/api/config", {**config, "role": "fixture", "location": "local",
                "sources": ["remotive"], "work_modes": ["remote"], "keywords": []})
            started, operation = self.request("POST", "/api/search", {})
            self.assertEqual(started, 202)
            deadline = time.monotonic() + 30
            run_status = {}
            while time.monotonic() < deadline:
                _, run_status = self.request("GET", "/api/status")
                if run_status.get("state") != "running":
                    break
                time.sleep(.1)
            self.assertEqual(run_status.get("state"), "completed", run_status)
            self.assertEqual(run_status.get("route"), "gui_fallback")
            self.assertEqual(run_status.get("reason"), "navigation_failed")
            with HumanTaskStore(self.catalog) as tasks:
                gui_task = next(item for item in tasks.list()
                                if item["request_type"] == "gui_interaction")
                self.assertEqual(gui_task["state"], "COMPLETED")
                self.assertEqual(gui_task["checkpoint"]["fallback_reason"], "navigation_failed")
                self.assertEqual([e["event"] for e in tasks.audit(gui_task["task_id"])].count(
                    "gui_action_verified"), 3)
            remote = gui.chrome._page.command("Runtime.evaluate", {
                "expression": "document.querySelector('#result').textContent", "returnByValue": True,
            }, 5, threading.Event())
            self.assertEqual(remote["result"]["value"], "local fixture verified")
            operation_list = self.request("GET", "/api/operations")[1]["items"]
            mobile_record = next(item for item in operation_list if item["task_id"] == gui_task["task_id"])
            self.assertEqual(mobile_record["fallback_reason"], "navigation_failed")
            self.assertEqual(len(mobile_record["audit"]), 8)

            cancel_parent_id = uuid.uuid4().hex
            with HumanTaskStore(self.catalog) as tasks:
                cancel_parent = tasks.start_operation("application_preparation",
                    message="Local cancellation fixture", checkpoint={"owner_approved": True},
                    execution_id=cancel_parent_id, source="local_fixture")
                cancelled_signal = threading.Event()
                cancelled_signal.set()
                with self.assertRaises(GuiCancelled):
                    execute_authorized_gui_fallback(store=tasks, parent_task_id=cancel_parent["task_id"],
                        adapter=gui, fallback_reason="navigation_failed",
                        allowed_actions=frozenset({"capture", "click"}),
                        actions=(GuiAction("click", x=100, y=170),), cancel_event=cancelled_signal)
                cancelled_child = next(item for item in tasks.list()
                    if item["request_type"] == "gui_interaction"
                    and item["checkpoint"].get("parent_task_id") == cancel_parent["task_id"])
                self.assertEqual(cancelled_child["state"], "CANCELLED")
                tasks.transition(cancel_parent["task_id"], "CANCELLED")
            self.assertEqual(gui.chrome.visual_viewport()[0] > 0, True)
            manager.close_gui_tab(tab.target_id)
        finally:
            try:
                manager.close()
            finally:
                app_server.shutdown()
                app_server.server_close()
                app_thread.join(timeout=2)

    def test_mobile_panel_approves_or_denies_one_sensitive_gui_action(self):
        from experimental.mvp.gui_interaction import GuiAction, execute_authorized_gui_fallback
        from experimental.mvp.human_tasks import HumanTaskStore
        from tests.experimental_mvp.test_gui_interaction import FixtureAdapter

        def start_sensitive_sequence(canary):
            execution_id = uuid.uuid4().hex
            with HumanTaskStore(self.catalog) as tasks:
                parent = tasks.start_operation("application_preparation",
                    message="Local fixture operation", checkpoint={"owner_approved": True,
                    "allow_sensitive_input": True}, execution_id=execution_id, source="local_fixture")
            adapter = FixtureAdapter()
            adapter.sensitive = True
            outcome = {"parent_id": parent["task_id"]}
            def worker():
                try:
                    with HumanTaskStore(self.catalog) as tasks:
                        outcome["result"] = execute_authorized_gui_fallback(store=tasks,
                            parent_task_id=parent["task_id"], adapter=adapter,
                            fallback_reason="navigation_failed",
                            allowed_actions=frozenset({"capture", "type_text"}),
                            actions=(GuiAction("type_text", text=canary),), timeout_seconds=5,
                            allow_sensitive_input=True)
                except Exception as exc:
                    outcome["error"] = type(exc).__name__
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            deadline = time.monotonic() + 3
            request = None
            while time.monotonic() < deadline:
                items = self.request("GET", "/api/human/tasks")[1]["items"]
                request = next((item for item in items if item["request_type"] == "unexpected_question"
                    and item["state"] == "WAITING_FOR_HUMAN"
                    and item["checkpoint"].get("decision_scope") == "one_gui_action"
                    ), None)
                if request:
                    break
                time.sleep(.05)
            self.assertIsNotNone(request, "mobile action approval did not appear")
            self.assertIn("Autorizar esta ação", edgebot_web._HTML)
            self.assertIn("Negar", edgebot_web._HTML)
            self.assertNotIn(canary, json.dumps(request))
            return thread, adapter, outcome, request

        approved_canary = "fixture-only-sensitive-value"
        thread, adapter, outcome, request = start_sensitive_sequence(approved_canary)
        status, approved = self.request("POST", f"/api/human/tasks/{request['task_id']}/approve", {})
        self.assertEqual(status, 200)
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(adapter.values, [approved_canary])
        self.assertNotIn(approved_canary.encode(), self.catalog.read_bytes())
        with HumanTaskStore(self.catalog) as tasks:
            audit = tasks.audit(outcome["result"]["task_id"])
            self.assertTrue(any(item["event"] == "gui_sensitive_action_approved" for item in audit))
            tasks.finish_operation(outcome["parent_id"], result={"fixture_approved": True})

        denied_canary = "fixture-only-denied-value"
        thread, adapter, outcome, request = start_sensitive_sequence(denied_canary)
        status, denied = self.request("POST", f"/api/human/tasks/{request['task_id']}/cancel", {
            "revision": request["revision"]})
        self.assertEqual(status, 200)
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(adapter.values, [])
        self.assertIn("error", outcome)
        self.assertNotIn(denied_canary.encode(), self.catalog.read_bytes())
        with HumanTaskStore(self.catalog) as tasks:
            tasks.finish_operation(outcome["parent_id"], result={"fixture_denied": True},
                                   error_type="intervention_required")

    def test_gui_cancel_route_and_restart_reconciliation_never_replay(self):
        from experimental.mvp.gui_interaction import HumanTaskGuiCheckpoint, VisualSnapshot
        from experimental.mvp.human_tasks import HumanTaskStore

        parent_ids = []
        gui_ids = []
        with HumanTaskStore(self.catalog) as tasks:
            parent = tasks.start_operation("job_discovery", message="authorized fixture parent",
                checkpoint={"owner_approved": True}, execution_id=uuid.uuid4().hex, source="fixture")
            parent_ids.append(parent["task_id"])
            allowed = frozenset({"capture", "click"})
            target = "fixture:recovery"
            gui = HumanTaskGuiCheckpoint.start(tasks, execution_id=uuid.uuid4().hex,
                target_id=target, allowed_actions=allowed, parent_task_id=parent["task_id"],
                fallback_reason="navigation_failed")
            gui_ids.append(gui["task_id"])
            snapshot_data = b"\x89PNG\r\n\x1a\nrecovery-fixture"
            import hashlib
            snap = VisualSnapshot(target, "now", snapshot_data,
                hashlib.sha256(snapshot_data).hexdigest(), 10, 10)
            checkpoint = HumanTaskGuiCheckpoint(tasks,
                __import__("experimental.mvp.gui_interaction", fromlist=["GuiScope"]).GuiScope(
                    gui["task_id"], gui["execution_id"], target, allowed, ("http://127.0.0.1:8123",)))
            checkpoint.action_started(0, "click", snap)

        class CancelRecorder:
            called = False
            def cancel(self):
                self.called = True

        cancel_recorder = CancelRecorder()
        with edgebot_web._GUI_SESSION_LOCK:
            edgebot_web._GUI_SESSIONS[gui_ids[0]] = cancel_recorder
        try:
            status, result = self.request("POST", f"/api/operations/{gui_ids[0]}/cancel", {})
            self.assertEqual(status, 202)
            self.assertTrue(cancel_recorder.called)
        finally:
            with edgebot_web._GUI_SESSION_LOCK:
                edgebot_web._GUI_SESSIONS.pop(gui_ids[0], None)

        status, recovery = self.request("POST", f"/api/operations/{gui_ids[0]}/recover", {})
        self.assertEqual(status, 200, recovery)
        self.assertEqual(recovery["state_class"], "ambiguous")
        self.assertFalse(recovery["replay_performed"])
        tasks = self.request("GET", "/api/human/tasks")[1]["items"]
        reconciliation = next(item for item in tasks
            if item["checkpoint"].get("decision_scope") == "gui_reconcile_unknown")
        self.assertEqual(reconciliation["checkpoint"]["operation_ref"], gui_ids[0])

        with HumanTaskStore(self.catalog) as tasks:
            parent = tasks.start_operation("job_discovery", message="verified-prefix fixture parent",
                checkpoint={"owner_approved": True}, execution_id=uuid.uuid4().hex, source="fixture")
            gui = HumanTaskGuiCheckpoint.start(tasks, execution_id=uuid.uuid4().hex,
                target_id="fixture:verified", allowed_actions=frozenset({"capture", "click"}),
                parent_task_id=parent["task_id"], fallback_reason="navigation_failed")
            snap = VisualSnapshot("fixture:verified", "now", snapshot_data,
                hashlib.sha256(snapshot_data).hexdigest(), 10, 10)
            scope_cls = __import__("experimental.mvp.gui_interaction", fromlist=["GuiScope"]).GuiScope
            checkpoint = HumanTaskGuiCheckpoint(tasks, scope_cls(gui["task_id"], gui["execution_id"],
                "fixture:verified", frozenset({"capture", "click"}), ("http://127.0.0.1:8123",)))
            checkpoint.action_verified(0, "click", snap)
            safe_gui_id = gui["task_id"]
        status, safe = self.request("POST", f"/api/operations/{safe_gui_id}/recover", {})
        self.assertEqual(status, 200, safe)
        self.assertEqual(safe["state_class"], "verified_prefix")
        self.assertFalse(safe["replay_performed"])

    def test_oauth_callback_verifies_result_and_resumes_after_restart(self):
        status, task = self.request("POST", "/api/human/tasks", {"request_type": "login"})
        self.assertEqual(status, 201)
        status, flow = self.request("POST", f"/api/human/tasks/{task['task_id']}/authorization", {"flow_type": "oauth"})
        self.assertEqual(status, 201)
        self.assertEqual(flow["status"], "PENDING")
        page_status, flow_page = self.request("GET", flow["authorization_url"])
        self.assertEqual(page_status, 200)
        match = re.search(r'const ctx=\{"flow_id":\s*"[0-9a-f]+",\s*"_state":\s*"([^"]+)"\}', flow_page)
        self.assertIsNotNone(match, flow_page)
        synthetic_state = match.group(1)
        self.assertNotIn(synthetic_state, str(self.request("GET", "/api/human/tasks")[1]))
        status, decision = self.request("POST", "/api/auth/simulated/oauth-decision",
                                        {"flow_id": flow["flow_id"], "_state": synthetic_state, "approved": True})
        self.assertEqual(status, 200)
        status, result = self.request("GET", decision["callback_url"])
        self.assertEqual(status, 200, result)
        self.assertEqual(result["task"]["state"], "COMPLETED")
        self.assertTrue(result["task"]["result"]["authorization_verified"])
        self.assertEqual(result["task"]["result"]["issuer"], "urn:edgebot:synthetic-provider")
        self.assertEqual(self.request("GET", decision["callback_url"])[0], 403)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request("GET", "/api/human/tasks")[1]["items"][0]["state"], "COMPLETED")

    def test_device_flow_denial_approval_revocation_and_invalid_callback(self):
        _, task = self.request("POST", "/api/human/tasks", {"request_type": "mfa"})
        _, flow = self.request("POST", f"/api/human/tasks/{task['task_id']}/authorization", {"flow_type": "oauth"})
        self.assertEqual(self.request("GET", f"/api/auth/callback?flow_id={flow['flow_id']}&state=wrong&code=wrong")[0], 403)
        _, provider_page = self.request("GET", flow["authorization_url"])
        wrong_state = re.search(r'"_state":\s*"([^"]+)"', provider_page).group(1)
        self.assertEqual(self.request("POST", "/api/auth/simulated/oauth-decision",
                                     {"flow_id": flow["flow_id"], "_state": wrong_state, "approved": False})[0], 200)
        self.assertEqual(self.request("GET", f"/api/auth/flows/{flow['flow_id']}")[1]["task"]["state"], "WAITING_FOR_HUMAN")

        _, expiring_task = self.request("POST", "/api/human/tasks", {"request_type": "login"})
        _, expiring_flow = self.request("POST", f"/api/human/tasks/{expiring_task['task_id']}/authorization", {"flow_type": "device"})
        db = sqlite3.connect(self.catalog)
        try:
            db.execute("UPDATE authorization_flows SET expires=0 WHERE flow_id=?", (expiring_flow["flow_id"],))
            db.commit()
        finally:
            db.close()
        expired_status, expired_payload = self.request("GET", f"/api/auth/flows/{expiring_flow['flow_id']}")
        self.assertEqual(expired_status, 200)
        self.assertEqual(expired_payload["flow"]["status"], "EXPIRED")
        self.assertEqual(expired_payload["task"]["state"], "WAITING_FOR_HUMAN")

        _, approved_task = self.request("POST", "/api/human/tasks", {"request_type": "operation_approval"})
        self.assertEqual(self.request("POST", f"/api/human/tasks/{approved_task['task_id']}/approve", {})[1]["state"], "COMPLETED")

        _, device_task = self.request("POST", "/api/human/tasks", {"request_type": "login"})
        _, device = self.request("POST", f"/api/human/tasks/{device_task['task_id']}/authorization", {"flow_type": "device"})
        self.assertEqual(self.request("GET", device["verification_uri"])[0], 200)
        self.assertEqual(self.request("POST", "/api/auth/simulated/device-decision",
                                     {"flow_id": device["flow_id"], "user_code": "wrong", "approved": True})[0], 403)
        status, decision = self.request("POST", "/api/auth/simulated/device-decision",
                                        {"flow_id": device["flow_id"], "user_code": device["user_code"], "approved": True})
        self.assertEqual(status, 200)
        self.assertEqual(decision["task"]["state"], "COMPLETED")

        _, revoke_task = self.request("POST", "/api/human/tasks", {"request_type": "login"})
        _, revoke_flow = self.request("POST", f"/api/human/tasks/{revoke_task['task_id']}/authorization", {"flow_type": "device"})
        self.assertEqual(self.request("POST", f"/api/auth/flows/{revoke_flow['flow_id']}/revoke", {})[1]["status"], "REVOKED")

    def test_resuming_checkpoint_recovers_after_server_restart(self):
        status, task = self.request("POST", "/api/human/tasks", {"request_type": "operation_approval"})
        self.assertEqual(status, 201)
        from experimental.mvp.human_tasks import HumanTaskStore
        with HumanTaskStore(self.catalog) as tasks:
            current = tasks.get(task["task_id"])
            checkpoint = {**current["checkpoint"], "resume_action": "human-approved"}
            tasks.db.execute("UPDATE human_tasks SET request_type='operation_approval' WHERE task_id=?", (task["task_id"],))
            tasks.db.execute("UPDATE human_tasks SET checkpoint_json=? WHERE task_id=?",
                             (json.dumps(checkpoint), task["task_id"]))
            resumed = tasks.transition(task["task_id"], "RESUMING", expected_revision=current["revision"])
        self.assertEqual(resumed["state"], "RESUMING")
        self.stop_server()
        self.start_server()
        items = self.request("GET", "/api/human/tasks")[1]["items"]
        recovered = next(item for item in items if item["task_id"] == task["task_id"])
        self.assertEqual(recovered["state"], "COMPLETED")
        self.assertTrue(recovered["result"]["resumed"])

    def test_human_task_api_rejects_foreign_origin(self):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        connection.request("POST", "/api/human/tasks", json.dumps({"request_type": "login"}),
                           {"Content-Type": "application/json", "Origin": "https://outside.invalid"})
        response = connection.getresponse()
        response.read()
        connection.close()
        self.assertEqual(response.status, 403)

    def test_ashby_public_board_selection_runs_pipeline_without_network_and_saves_catalog(self):
        from tests.experimental_mvp.test_ashby_provider import Connection, Response, record
        from experimental.mvp.ashby_provider import AshbyJobProvider

        self.stop_server()
        self.start_server()
        config = {"role": "Senior Python Engineer", "keywords": ["Python", "SQL"],
                  "sources": ["ashby"], "location": "Remote - Brazil", "work_modes": ["remote"],
                  "minimum_score": 0, "ashby_board": "example-co"}
        self.assertEqual(self.request("PUT", "/api/config", config)[0], 200)
        provider = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: Connection(
            *a, response=Response({"jobs": [record()]}), **k))
        with patch("edgebot_web.AshbyJobProvider", return_value=provider):
            status, started = self.request("POST", "/api/search")
            self.assertEqual(status, 202, started)
            self.assertEqual(started["source"], "ashby")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                run = self.request("GET", "/api/status")[1]
                if run["state"] != "running":
                    break
                time.sleep(.02)
        self.assertEqual(run["state"], "completed", run)
        self.assertEqual((run["found_count"], run["new_count"]), (1, 1))
        job = self.request("GET", "/api/jobs?source=ashby")[1]["jobs"][0]
        self.assertEqual(job["stable_key"], "ashby:123e4567-e89b-42d3-a456-426614174000")
        self.assertEqual(self.request("GET", f"/api/jobs/{job['stable_key']}")[0], 200)

    def test_corrupt_catalog_returns_local_recovery_message(self):
        self.stop_server()
        self.catalog.write_bytes(b"synthetic corrupt SQLite fixture")
        self.start_server()
        status, response = self.request("GET", "/api/jobs")
        self.assertEqual(status, 500)
        self.assertIn("Catálogo ou perfil indisponível", response["error"])
        self.assertNotIn("Traceback", response["error"])
        with self.assertRaises(sqlite3.DatabaseError):
            OpportunityStore(self.catalog)

    def test_server_shutdown_cancels_and_joins_active_search_worker(self):
        class FakeServer:
            server_port = 8765

            def __init__(self, *_args):
                self.closed = False

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                self.closed = True

        edgebot_web._CANCEL_EVENT.clear()
        worker_finished = threading.Event()
        worker = threading.Thread(target=lambda: (edgebot_web._CANCEL_EVENT.wait(2), worker_finished.set()), daemon=True)
        worker.start()
        with edgebot_web._RUN_LOCK:
            edgebot_web._RUN_STATUS["state"] = "running"
            edgebot_web._RUN_THREAD = worker
        try:
            with patch.object(edgebot_web, "ThreadingHTTPServer", FakeServer), patch.object(
                    edgebot_web, "make_handler", return_value=object()):
                edgebot_web.serve()
            self.assertTrue(edgebot_web._CANCEL_EVENT.is_set())
            self.assertTrue(worker_finished.is_set())
            self.assertFalse(worker.is_alive())
        finally:
            edgebot_web._CANCEL_EVENT.clear()
            with edgebot_web._RUN_LOCK:
                edgebot_web._RUN_STATUS["state"] = "idle"
                edgebot_web._RUN_THREAD = None

    def test_startup_rejects_out_of_range_port_before_binding(self):
        with self.assertRaisesRegex(ValueError, "porta deve estar entre"):
            edgebot_web.serve(port=70_000, catalog_path=self.catalog)

    def test_async_search_persists_provider_results_and_reports_counts(self):
        remote_item = {
            "id": 8831, "url": "https://remotive.com/remote-jobs/product/python-engineer-8831",
            "title": "Python Engineer", "company_name": "Remote Co",
            "candidate_required_location": "Worldwide", "publication_date": "2026-11-10T12:00:00",
            "description": "Python SQL APIs",
        }

        def service(path, config, cancel_event):
            provider = RemotiveJobProvider(
                fetcher=lambda *_: json.dumps({"jobs": [remote_item]}).encode(),
                role=config["role"], keywords=tuple(config["keywords"]), cancel_event=cancel_event,
            )
            target = config["location"].casefold()
            policy = MatchPolicy(frozenset({"python", "sql"}), config["minimum_score"],
                                 frozenset({target}), frozenset({"remote"}))
            with DiscoveredJobStore(path) as store:
                result = JobDiscoveryPipeline(provider, store).run(
                    None, frozenset({"python", "sql"}), policy,
                    location_refs={"worldwide": target},
                )
                return {"source": "remotive", "found_count": len(result.discovered),
                        "new_count": result.inserted, "updated_at": datetime.now(timezone.utc).isoformat()}

        self.replace_server(service)
        config = {"role": "Engineer", "keywords": ["Python", "SQL"], "sources": ["remotive"],
                  "location": "Brazil", "work_modes": ["remote"], "minimum_score": 50}
        self.assertEqual(self.request("PUT", "/api/config", config)[0], 200)
        self.assertEqual(self.request("POST", "/api/search")[0], 202)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.request("GET", "/api/status")[1]
            if status["state"] != "running":
                break
            time.sleep(.02)
        self.assertEqual(status["state"], "completed")
        self.assertEqual((status["found_count"], status["new_count"]), (1, 1))
        job = self.request("GET", "/api/jobs?source=remotive")[1]["jobs"][0]
        self.assertEqual(job["stable_key"], "remotive:8831")
        self.assertEqual(job["score"], 100)
        history = self.request("GET", "/api/history")[1]["items"]
        self.assertEqual(history[0]["provider"], "remotive")
        self.assertEqual(history[0]["found_count"], 1)
        operations = self.request("GET", "/api/operations")[1]["items"]
        self.assertEqual(operations[0]["request_type"], "job_discovery")
        self.assertEqual(operations[0]["state"], "COMPLETED")
        self.assertNotIn("checkpoint", operations[0])
        self.assertEqual(self.request("GET", "/api/jobs/remotive:8831")[0], 200)

    def test_async_search_rejects_concurrent_run_and_cancels(self):
        def slow_service(_path, _config, cancel_event):
            if cancel_event.wait(2):
                raise SearchCancelledError("cancelled")
            return {"source": "remotive", "found_count": 0, "new_count": 0,
                    "updated_at": datetime.now(timezone.utc).isoformat()}

        self.replace_server(slow_service)
        config = {"role": "Engineer", "keywords": [], "sources": ["remotive"],
                  "location": "Brazil", "work_modes": ["remote"], "minimum_score": 0}
        self.request("PUT", "/api/config", config)
        self.assertEqual(self.request("POST", "/api/search")[0], 202)
        self.assertEqual(self.request("POST", "/api/search")[0], 409)
        self.assertEqual(self.request("POST", "/api/search/cancel")[0], 202)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = self.request("GET", "/api/status")[1]
            if status["state"] != "running":
                break
            time.sleep(.02)
        self.assertEqual(status["state"], "cancelled")

    def test_public_provider_transient_failure_stays_human_without_approved_ui_planner(self):
        def unavailable_service(_path, _config, _cancel_event):
            raise RemotiveUnavailableError("sanitized upstream failure")

        # Production make_handler has no Remotive/Ashby UI planner registered.
        # A retryable API error therefore creates a human checkpoint and must
        # not open Chrome or fabricate a GUI route.
        self.stop_server()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
            self.catalog, search_service=unavailable_service,
            gui_fallback_factory=None, gui_compatibility=None,
            pairing_code="test-pairing-code", profile_loader=lambda: self.profile,
            workspace_factory=lambda: self.workspace,
        ))
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.port = server.server_port
        auth_status, auth = self.request("GET", "/api/auth/status")
        self.assertEqual(auth_status, 200)
        if not auth["initialized"]:
            self.request("POST", "/api/auth/setup", {"pairing_code": "test-pairing-code", "password": "synthetic-test-password"})
        else:
            self.request("POST", "/api/auth/login", {"password": "synthetic-test-password"})

        config = {"role": "Engineer", "keywords": ["Python"], "sources": ["remotive"],
                  "location": "Brazil", "work_modes": ["remote"], "minimum_score": 50}
        self.assertEqual(self.request("PUT", "/api/config", config)[0], 200)
        self.assertEqual(self.request("POST", "/api/search")[0], 202)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.request("GET", "/api/status")[1]
            if status["state"] != "running":
                break
            time.sleep(.02)
        self.assertEqual(status["state"], "waiting_for_human")
        operations = self.request("GET", "/api/operations")[1]["items"]
        self.assertFalse(any(item["request_type"] == "gui_fallback" for item in operations))
        interventions = self.request("GET", "/api/human/tasks")[1]["items"]
        self.assertTrue(any(item["request_type"] == "unexpected_question" for item in interventions))

    def test_complete_synthetic_personal_mvp_flow_survives_restart(self):
        self.stop_server()
        base = Path(self.temp.name) / "personal-mvp"
        base.mkdir()
        self.catalog = base / "edgebot-jobs.sqlite3"
        self.workspace = ProfileWorkspace(base / "profile")
        fixture_job = {
            "id": 94172, "url": "https://remotive.com/remote-jobs/product/python-engineer-94172",
            "title": "Python Engineer", "company_name": "Synthetic Remote Co",
            "candidate_required_location": "Worldwide", "publication_date": "2026-11-12T12:00:00",
            "description": "Build Python and SQL services for remote teams.",
        }

        def synthetic_search(catalog, config, cancel_event):
            provider = RemotiveJobProvider(
                fetcher=lambda *_: json.dumps({"jobs": [fixture_job, fixture_job]}).encode(),
                role=config["role"], keywords=tuple(config["keywords"]), cancel_event=cancel_event,
            )
            terms = frozenset(x.casefold() for x in (config["role"], *config["keywords"]) if x)
            location = config["location"].casefold()
            policy = MatchPolicy(terms, config["minimum_score"], frozenset({location}), frozenset({"remote"}))
            with DiscoveredJobStore(catalog) as store:
                result = JobDiscoveryPipeline(provider, store).run(
                    None, terms, policy, location_refs={"worldwide": location},
                )
            return {"source": "remotive", "found_count": len(result.discovered),
                    "new_count": result.inserted, "updated_at": datetime.now(timezone.utc).isoformat()}

        self.start_server(synthetic_search, use_workspace_profile=True)
        pdf = render_pdf([("title", "PESSOA FICTÍCIA"), ("body", "Experiência sintética em Python e SQL.")])
        boundary = "----edgebot-e2e"
        multipart = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"resume\"; filename=\"synthetic.pdf\"\r\n"
                     "Content-Type: application/pdf\r\n\r\n").encode() + pdf + f"\r\n--{boundary}--\r\n".encode()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        conn.request("POST", "/api/profile/import", multipart,
                     {"Content-Type": f"multipart/form-data; boundary={boundary}", "Cookie": self.session_cookie, "X-CSRF-Token": self.csrf})
        response = conn.getresponse()
        self.assertEqual(response.status, 200, response.read())
        response.read()
        conn.close()
        fields = {"full_name": "Pessoa Fictícia", "bio_summary_pt": "Profissional de teste com foco em software.",
                  "skill_ratings": {"Python": 8, "SQL": 7}, "experience_role": "Engenheira de software",
                  "experience_period": "2020 a 2024", "experience_description": "Desenvolvimento de APIs em Python e SQL."}
        status, profile = self.request("POST", "/api/profile/save", {
            "values": fields, "confirmed_fields": list(fields), "unknown_fields": ["email_primary"]})
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile["state"], "ready")
        config = {"role": "Python Engineer", "keywords": ["Python", "SQL"], "sources": ["remotive"],
                  "location": "Brazil", "work_modes": ["remote"], "minimum_score": 40, "ashby_board": ""}
        self.assertEqual(self.request("PUT", "/api/config", config)[0], 200)

        def complete_search():
            self.assertEqual(self.request("POST", "/api/search")[0], 202)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                current = self.request("GET", "/api/status")[1]
                if current["state"] != "running":
                    return current
                time.sleep(.02)
            self.fail("synthetic search did not complete")

        first = complete_search()
        self.assertEqual((first["found_count"], first["new_count"]), (1, 1))
        duplicate = complete_search()
        self.assertEqual((duplicate["found_count"], duplicate["new_count"]), (1, 0))
        self.assertIn("deduplicadas", duplicate["message"])
        self.assertEqual(self.request("POST", "/api/matching/recalculate")[0], 200)
        job = self.request("GET", "/api/jobs?source=remotive")[1]["jobs"][0]
        self.assertIsInstance(job["assessment"]["score"], int)
        with DiscoveredJobStore(self.catalog) as store:
            digest = store.get("remotive:94172")[0].evidence.content_sha256
        from experimental.mvp.human_tasks import HumanTaskStore
        with HumanTaskStore(self.catalog) as tasks:
            interrupted = tasks.start_operation("application_preparation", message="simulated interrupted draft",
                checkpoint={"resume_action": "repeat-local-preparation", "stable_key": "remotive:94172",
                            "job_digest": digest}, execution_id=f"synthetic-recovery-{profile['revision_id']}",
                source="remotive", job_id="remotive:94172", profile_revision=profile["revision_id"])
        recovered = edgebot_web._recover_operation(self.catalog, self.workspace, interrupted["task_id"])
        self.assertEqual(recovered["state"], "COMPLETED")
        operation_list_status, operation_list = self.request("GET", "/api/operations")
        self.assertEqual(operation_list_status, 200)
        self.assertIn(interrupted["task_id"], {item["task_id"] for item in operation_list["items"]})
        replay_status, replay = self.request("POST", f"/api/operations/{interrupted['task_id']}/recover")
        self.assertEqual((replay_status, replay["state"]), (200, "COMPLETED"))
        prepared_status, prepared = self.request("POST", "/api/opportunities/remotive%3A94172/prepare")
        self.assertEqual(prepared_status, 200, prepared)
        self.assertEqual(prepared["profile_revision"], profile["revision_id"])
        self.assertIn("Experiência informada", prepared["verified_claims"][0])
        self.assertEqual(len(self.workspace.preparations("remotive:94172")), 1)
        status, requested = self.request("POST", "/api/opportunities/remotive%3A94172/review", {"action": "request"})
        self.assertEqual(status, 200, requested)
        self.assertEqual(requested["status"], "review_required")
        status, approved = self.request("POST", "/api/opportunities/remotive%3A94172/review",
                                        {"action": "approve", "version": requested["version"]})
        self.assertEqual(status, 200, approved)
        self.assertEqual(approved["status"], "approved")
        status, duplicate_request = self.request("POST", "/api/opportunities/remotive%3A94172/review", {"action": "request"})
        self.assertEqual(status, 200)
        self.assertEqual(duplicate_request["version"], approved["version"])
        self.assertEqual(duplicate_request["status"], "approved")
        self.assertEqual(self.request("GET", "/api/jobs?source=remotive")[1]["jobs"][0]["review"]["status"], "approved")
        status, revoked = self.request("POST", "/api/opportunities/remotive%3A94172/review",
                                       {"action": "revoke", "version": approved["version"]})
        self.assertEqual(status, 200, revoked)
        self.assertEqual(revoked["status"], "revoked")
        for kind, file_format, magic in (("resume", "pdf", "%PDF-"), ("letter", "docx", "PK")):
            result_status, content = self.request("POST", "/api/opportunities/remotive%3A94172/export",
                                                  {"kind": kind, "format": file_format})
            self.assertEqual(result_status, 200)
            self.assertTrue(content.startswith(magic))

        self.stop_server()
        recovered_profile = ProfileWorkspace(self.workspace.root)
        with DiscoveredJobStore(self.catalog) as store:
            recovered_config = store.get_config("web-ui")
            recovered_jobs = store.list_jobs()
            recovered_runs = store.list_runs()
        with OpportunityStore(self.catalog) as opportunities:
            recovered_state = opportunities.states()["remotive:94172"]["status"]
            recovered_review = opportunities.reviews()["remotive:94172"]
        self.assertEqual(recovered_profile.public_profile()["revision_id"], profile["revision_id"])
        self.assertEqual(recovered_config, config)
        self.assertEqual(len(recovered_jobs), 1)
        self.assertEqual(len(recovered_runs), 2)
        self.assertEqual(recovered_state, "preparing")
        self.assertEqual(recovered_review["status"], "revoked")
        self.assertEqual(len(recovered_profile.preparations()), 1)
        self.assertEqual(len(recovered_profile.exports()), 2)

        self.start_server(use_workspace_profile=True)
        self.assertEqual(self.request("GET", "/api/config")[1], config)
        self.assertEqual(self.request("GET", "/api/profile")[1]["revision_id"], profile["revision_id"])
        self.assertEqual(self.request("GET", "/api/jobs?source=remotive")[1]["jobs"][0]["opportunity"]["status"], "preparing")
        self.assertEqual(len(self.request("GET", "/api/history")[1]["items"]), 2)
        self.assertEqual(len(self.request("GET", "/api/preparations")[1]["items"]), 1)

    def test_rejects_non_loopback_host_and_real_cli_starts(self):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
        connection.request("GET", "/api/jobs", headers={"Host": "attacker.invalid"})
        response = connection.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        connection.close()
        for rejected_host in ("0.0.0.0", "192.0.2.20", "example.com"):
            with self.assertRaises(ValueError):
                edgebot_web.serve(rejected_host, 8765, Path(self.temp.name) / "rejected.sqlite3")
        with self.assertRaises(ValueError):
            edgebot_web.serve("100.64.0.1", 8765, Path(self.temp.name) / "tailscale-not-started.sqlite3")
        # A Tailscale CGNAT prefix alone is insufficient: the exact address
        # must be assigned to a local interface (Windows adapter fallback).
        with patch.object(edgebot_web, "_local_interface_addresses", return_value=[("100.64.10.10", 32)]):
            with patch.object(edgebot_web, "ThreadingHTTPServer") as server_class:
                server_class.return_value.server_port = 8765
                server_class.return_value.serve_forever.side_effect = KeyboardInterrupt
                server_class.return_value.server_close = lambda: None
                with patch.object(edgebot_web, "ChromeSessionManager", return_value=SimpleNamespace(close=lambda: None)):
                    edgebot_web.serve("100.64.10.10", 8765, Path(self.temp.name) / "windows-tailscale.sqlite3")
        with patch.object(edgebot_web, "_local_interface_addresses", return_value=[("100.64.10.11", 24)]):
            with self.assertRaisesRegex(ValueError, "not configured"):
                edgebot_web.serve("100.64.10.10", 8765, Path(self.temp.name) / "not-exactly-local.sqlite3")
        if edgebot_web.os.name == "nt":
            with patch.dict("sys.modules", {"psutil": None}):
                self.assertIn(("127.0.0.1", 8), edgebot_web._local_interface_addresses())
        class BindCapture:
            def __init__(self, address, _handler):
                self.address = address
                self.server_port = address[1]
            def server_close(self):
                pass
            def serve_forever(self):
                raise KeyboardInterrupt
        with patch.object(edgebot_web, "_local_interface_addresses", return_value=[("100.64.0.1", 32)]):
            with patch.object(edgebot_web, "ThreadingHTTPServer", BindCapture):
                with patch.object(edgebot_web, "ChromeSessionManager", return_value=SimpleNamespace(close=lambda: None)):
                    edgebot_web.serve("100.64.0.1", 8765, Path(self.temp.name) / "tailscale-not-started.sqlite3")

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cli_catalog = Path(self.temp.name) / "cli" / "edgebot-jobs.sqlite3"
        occupied = socket.socket()
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        conflict = subprocess.run([
            sys.executable, str(Path(__file__).resolve().parents[2] / "edgebot_web.py"),
            "--host", "127.0.0.1", "--port", str(occupied.getsockname()[1]), "--catalog", str(cli_catalog),
        ], capture_output=True, text=True, timeout=5)
        occupied.close()
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("outra instância está aberta", conflict.stderr)
        self.assertNotIn("Traceback", conflict.stderr)
        process = subprocess.Popen([
            sys.executable, str(Path(__file__).resolve().parents[2] / "edgebot_web.py"),
            "--host", "127.0.0.1", "--port", str(port), "--catalog", str(cli_catalog),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail("EdgeBot UI process exited before becoming available")
                try:
                    cli = HTTPConnection("127.0.0.1", port, timeout=1)
                    cli.request("GET", "/")
                    page = cli.getresponse()
                    body = page.read().decode()
                    cli.close()
                    if page.status == 200 and "EdgeBot" in body:
                        break
                except OSError:
                    time.sleep(.1)
            else:
                self.fail("EdgeBot UI did not start on loopback")
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        self.assertIsNotNone(process.poll(), "EdgeBot CLI process remained active")


if __name__ == "__main__":
    unittest.main(verbosity=2)
