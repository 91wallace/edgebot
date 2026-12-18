"""Local Chrome/profile smoke check; opens only about:blank and uses temp data."""

from pathlib import Path
import tempfile
import sys

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
for entry in (str(SRC), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from edgebot.chrome_session import ChromeSessionManager, find_chrome_executable


def main() -> int:
    chrome = find_chrome_executable()
    with tempfile.TemporaryDirectory(prefix="edgebot-chrome-session-integration-") as directory:
        profile = Path(directory) / "profile"
        for restart in (1, 2):
            manager = ChromeSessionManager(profile, chrome_executable=chrome)
            try:
                opened = manager.open()
                if opened["state"] != "running" or opened["cdp_address"] != "127.0.0.1":
                    raise RuntimeError("persistent Chrome did not expose the expected local session state")
            finally:
                closed = manager.close()
            if closed["state"] != "closed":
                raise RuntimeError("Chrome did not confirm clean shutdown")
            if restart == 1 and not profile.is_dir():
                raise RuntimeError("Chrome profile was not preserved after the first shutdown")
        print("Chrome persistent profile local integration PASS; two restarts; about:blank only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
