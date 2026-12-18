"""One-shot integration check against local HTML in an isolated temp profile."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import shutil
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from edgebot.browser.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig, CdpDisconnectedError
from edgebot.application_flow import MatchPolicy
from edgebot.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline, LinkedInJobProvider


CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
HTML = """<!doctype html>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'none'; img-src 'none'; form-action 'none'; frame-src 'none'">
<title>Synthetic CDP Fixture</title>
<label for="query">Synthetic query</label><input id="query" name="q" type="text">
<button id="safe" type="button" data-edgebot-safe-action="true">Before click</button>
<section><div class="base-card" data-job-id="123">
<a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/123?trackingId=synthetic"></a>
<h3 class="base-search-card__title">Python Software Engineer</h3>
<h4 class="base-search-card__subtitle">Synthetic Company</h4>
<span class="job-search-card__location">São Paulo, Brazil</span>
<span class="job-card-container__metadata-item">Remote</span>
<div class="base-search-card__metadata">Python SQL data services</div>
<time datetime="2026-11-10T09:00:00Z">Posted recently</time>
</div></section>
<script>
document.querySelector('#query').addEventListener('input', () => {
  document.querySelector('#safe').textContent = 'Input received';
});
document.querySelector('#safe').addEventListener('click', () => {
  document.querySelector('#safe').textContent = 'Synthetic action complete';
});
</script>""".encode("utf-8")
DETAIL_HTML = """<!doctype html>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; connect-src 'none'; img-src 'none'; form-action 'none'; frame-src 'none'">
<title>Synthetic Job Detail</title>
<article>
<a href="https://www.linkedin.com/jobs/view/456">Synthetic job link</a>
<h1>Python Data Engineer</h1>
<a class="topcard__org-name-link">Synthetic Detail Company</a>
<span class="topcard__flavor--bullet">Campinas, Brazil</span>
<span class="workplace-type">Remote</span>
<div class="show-more-less-html__markup">Python SQL data platform role</div>
<time datetime="2026-11-09T10:00:00Z">Posted recently</time>
</article>""".encode("utf-8")


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/fixture", "/job-view/456"):
            self.send_error(404)
            return
        payload = HTML if self.path == "/fixture" else DETAIL_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        return


class _FixtureServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Chrome may close speculative localhost sockets; don't print request
        # contents or noisy stack traces from this synthetic server.
        return


def main() -> int:
    if not CHROME.is_file():
        print("BLOCKED: expected Chrome executable is unavailable")
        return 2
    profile_root = Path(tempfile.mkdtemp(prefix="edgebot-cdp-")).resolve()
    server = _FixtureServer(("127.0.0.1", 0), _FixtureHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        cdp_port = port_socket.getsockname()[1]
    chrome = None
    adapter = ChromeCdpAdapter(ChromeCdpConfig(cdp_port, timeout_seconds=2.0))
    outcome = "FAIL"
    try:
        args = [
            str(CHROME), "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--disable-extensions",
            "--disable-default-apps", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={profile_root / 'profile'}", "about:blank",
        ]
        chrome = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + 20
        initialized = False
        last_error = None
        while time.monotonic() < deadline:
            if chrome.poll() is not None:
                raise RuntimeError("temporary Chrome exited during startup")
            try:
                adapter.initialize()
                initialized = True
                break
            except CdpDisconnectedError as exc:
                last_error = exc
                time.sleep(0.1)
        if not initialized:
            raise RuntimeError("temporary Chrome CDP did not start") from last_error
        page_url = f"http://127.0.0.1:{server.server_port}/fixture"
        tab = adapter.open_tab(page_url)
        before = adapter.inspect_page()
        assert before.title == "Synthetic CDP Fixture"
        assert any(element.element_id == "query" for element in before.elements)
        adapter.fill_text("#query", "SYNTHETIC query only")
        adapter.click("#safe")
        after = adapter.inspect_page()
        button = next(element for element in after.elements if element.element_id == "safe")
        assert button.label == "Synthetic action complete"
        adapter.reconnect()
        assert adapter.inspect_page().title == "Synthetic CDP Fixture"
        policy = MatchPolicy(frozenset({"python", "sql"}), 50,
                             frozenset({"fixture:location:sp"}), frozenset({"remote"}))
        catalog_path = profile_root / "edgebot-jobs.sqlite3"
        with DiscoveredJobStore(catalog_path) as store:
            pipeline = JobDiscoveryPipeline(LinkedInJobProvider(allow_local_fixture=True), store)
            result = pipeline.run_profile(
                adapter, SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7}), policy,
                location_refs={"são paulo, brazil": "fixture:location:sp"},
            )
            assert len(result.discovered) == 1
            assert result.discovered[0].stable_key == "linkedin:123"
            assert result.matches[0].eligible and result.matches[0].score == 100
            assert result.inserted == 1
            detail_url = f"http://127.0.0.1:{server.server_port}/job-view/456"
            adapter.navigate(detail_url)
            details = pipeline.run_profile(
                adapter, SimpleNamespace(skill_ratings={"Python": 8, "SQL": 7}), policy,
                location_refs={"campinas, brazil": "fixture:location:sp"},
            )
            assert len(details.discovered) == 1
            assert details.discovered[0].stable_key == "linkedin:456"
            assert details.discovered[0].description == "Python SQL data platform role"
            assert details.inserted == 1
        with DiscoveredJobStore(catalog_path) as reopened:
            persisted = reopened.get("linkedin:123")
            assert persisted is not None and persisted[1].score == 100
            detail_persisted = reopened.get("linkedin:456")
            assert detail_persisted is not None
            assert detail_persisted[0].company == "Synthetic Detail Company"
        evidence = adapter.capture_evidence()
        assert evidence.origin.startswith("http://127.0.0.1:")
        assert adapter.close_tab(tab.target_id)
        outcome = "PASS"
        print("PASS: local Chrome CDP listing/detail discovery, normalization, matching, catalog reopen, control, cleanup")
        print(f"Chrome PID: {chrome.pid}; temporary profile created and removed: {profile_root.name}")
        return 0
    finally:
        adapter.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        if chrome is not None and chrome.poll() is None:
            chrome.terminate()
            try:
                chrome.wait(timeout=4)
            except subprocess.TimeoutExpired:
                # Kill only the process tree rooted at the Chrome instance this
                # script created; never target a pre-existing browser process.
                subprocess.run(["taskkill", "/PID", str(chrome.pid), "/T", "/F"],
                               check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    chrome.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
        shutil.rmtree(profile_root, ignore_errors=True)
        if outcome != "PASS":
            print("Integration did not pass; temporary resources were cleaned.")


if __name__ == "__main__":
    raise SystemExit(main())
