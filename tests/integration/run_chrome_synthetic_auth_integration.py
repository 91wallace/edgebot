"""Real Chrome test for a synthetic cookie; no cookie values are read or logged."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import sys

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from edgebot.chrome_session import find_chrome_executable
import subprocess


COOKIE_VALUE = "synthetic-fixture-cookie-value"


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in {"/fixture/visit-login", "/fixture/visit-expire"}:
            mode = "expire" if self.path.endswith("expire") else "login"
            lifetime = "1" if mode == "expire" else "300"
            self.send_response(302)
            self.send_header("Set-Cookie", f"fixture_session={COOKIE_VALUE}; Path=/; HttpOnly; SameSite=Lax; Max-Age={lifetime}")
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if self.path == "/fixture/exit":
            self.send_response(302)
            self.send_header("Set-Cookie", "fixture_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
            self.send_header("Location", "/")
            self.end_headers()
            return
        authenticated = f"fixture_session={COOKIE_VALUE}" in self.headers.get("Cookie", "")
        title = "Fixture Authenticated" if authenticated else "Fixture Anonymous"
        body = f"<!doctype html><title>{title}</title><p>{title}</p>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def title(chrome, profile, url):
    args = [str(chrome), "--headless=new", f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking", "--disable-sync",
            "--disable-gpu", "--virtual-time-budget=1200", "--dump-dom", url]
    result = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
    if result.returncode != 0:
        raise RuntimeError("Chrome fixture navigation failed")
    if "fixture_session=" in result.stdout or COOKIE_VALUE in result.stdout:
        raise RuntimeError("Chrome output unexpectedly contained cookie data")
    if "fixture_session=" in result.stderr or COOKIE_VALUE in result.stderr:
        raise RuntimeError("Chrome diagnostics unexpectedly contained cookie data")
    if "Fixture Authenticated" in result.stdout:
        return "Fixture Authenticated"
    if "Fixture Anonymous" in result.stdout:
        return "Fixture Anonymous"
    raise RuntimeError("Chrome fixture page did not report an authentication state")


def main() -> int:
    chrome = find_chrome_executable()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with tempfile.TemporaryDirectory(prefix="edgebot-synthetic-cookie-") as folder:
            profile = Path(folder) / "profile"
            profile.mkdir()
            if title(chrome, profile, base + "/fixture/visit-login") != "Fixture Authenticated":
                raise RuntimeError("fixture login did not authenticate")
            if title(chrome, profile, base + "/") != "Fixture Authenticated":
                raise RuntimeError("synthetic cookie did not persist across Chrome restart")
            if title(chrome, profile, base + "/fixture/exit") != "Fixture Anonymous":
                raise RuntimeError("fixture logout did not clear authentication")
            if title(chrome, profile, base + "/fixture/visit-expire") != "Fixture Authenticated":
                raise RuntimeError("fixture expiry cookie was not set")
            time.sleep(2)
            if title(chrome, profile, base + "/") != "Fixture Anonymous":
                raise RuntimeError("fixture cookie did not expire")
        print("PASS: real Chrome synthetic login, cookie persistence across process restarts, logout and expiry; cookie values not read or logged.")
        return 0
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


if __name__ == "__main__":
    raise SystemExit(main())
