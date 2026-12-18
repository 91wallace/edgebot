"""Chrome/CDP integration against local Gupy-shaped HTML fixtures only."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone

from experimental.m2.f3.chrome_cdp import (
    ChromeCdpAdapter, ChromeCdpConfig, CdpConfigurationError, CdpDisconnectedError, DomCardSnapshot,
)
from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.job_discovery import DiscoveredJobStore, GupyJobProvider, JobDiscoveryPipeline


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).parent / "fixtures"
CHROME_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        routes = {
            "/jobs": (FIXTURES / "gupy_listing.html").read_bytes(),
            "/jobs/9001": (FIXTURES / "gupy_detail.html").read_bytes(),
        }
        payload = routes.get(self.path)
        if payload is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class _Server(ThreadingHTTPServer):
    def handle_error(self, *_args):
        pass


class GupyChromeIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(any(path.is_file() for path in CHROME_CANDIDATES), "Chrome executable is unavailable")
    def test_listing_detail_matching_and_catalog_reopen(self):
        chrome_path = next(path for path in CHROME_CANDIDATES if path.is_file())
        server = _Server(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cdp_port = sock.getsockname()[1]
        profile = Path(tempfile.mkdtemp(prefix="edgebot-gupy-cdp-")).resolve()
        adapter = ChromeCdpAdapter(ChromeCdpConfig(cdp_port, timeout_seconds=2.0))
        chrome = None
        try:
            chrome = subprocess.Popen([
                str(chrome_path), "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--disable-extensions",
                "--disable-default-apps", "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={profile / 'profile'}", "about:blank",
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if chrome.poll() is not None:
                    self.fail("temporary Chrome exited during startup")
                try:
                    adapter.initialize()
                    break
                except CdpDisconnectedError:
                    time.sleep(.1)
            else:
                self.fail("temporary Chrome CDP did not start")

            origin = f"http://127.0.0.1:{server.server_port}"
            adapter.open_tab(origin + "/jobs")
            provider = GupyJobProvider(allow_local_fixture=True)
            policy = MatchPolicy(frozenset({"python", "sql"}), 50,
                                 frozenset({"fixture:location:sp"}), frozenset({"remote"}))
            profile_data = SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7})
            location_refs = {"são paulo, brazil": "fixture:location:sp"}
            catalog = profile / "edgebot-jobs.sqlite3"
            with DiscoveredJobStore(catalog) as store:
                pipeline = JobDiscoveryPipeline(provider, store)
                listing = pipeline.run_profile(adapter, profile_data, policy, location_refs=location_refs)
                self.assertEqual([job.stable_key for job in listing.discovered], ["gupy:9001", "gupy:9002"])
                self.assertEqual(listing.matches[0].score, 100)
                self.assertTrue(listing.matches[0].eligible)
                self.assertIsNone(listing.discovered[1].company)
                repeated = pipeline.run_profile(adapter, profile_data, policy, location_refs=location_refs)
                self.assertEqual(repeated.inserted, 0)
                adapter.navigate(origin + "/jobs/9001")
                details = pipeline.run_profile(adapter, profile_data, policy, location_refs=location_refs)
                self.assertEqual(details.discovered[0].stable_key, "gupy:9001")
                self.assertEqual(details.discovered[0].description, "Python e SQL para produtos internos.")
                self.assertEqual(len(store.list_jobs()), 2)
            with DiscoveredJobStore(catalog) as reopened:
                restored = reopened.get("gupy:9001")
                self.assertIsNotNone(restored)
                self.assertEqual(restored[0].company, "Empresa Sintética")
                self.assertEqual(restored[1].score, 100)
            invalid_urls = provider.normalize_cards((
                DomCardSnapshot("9001", "https://attacker.invalid/jobs/9001", (("title", "Vaga falsa"),)),
                DomCardSnapshot("9001", "https://www.gupy.io/jobs/not-a-job", (("title", "Vaga falsa"),)),
            ), captured_at=datetime.now(timezone.utc))
            self.assertEqual(invalid_urls, ())
            with self.assertRaises(CdpConfigurationError):
                adapter.navigate("https://not-allowed.invalid/jobs")
        finally:
            adapter.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            if chrome is not None and chrome.poll() is None:
                chrome.terminate()
                try:
                    chrome.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    subprocess.run(["taskkill", "/PID", str(chrome.pid), "/T", "/F"],
                                   check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
