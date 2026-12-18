"""Synthetic checks for persistent Chrome profile ownership and lifecycle."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig, CdpState
from experimental.mvp.chrome_session import ChromeSessionError, ChromeSessionManager


class _FakeProcess:
    def __init__(self, args, **_kwargs):
        self.args = args
        self.returncode = None
        root = Path(next(value.split("=", 1)[1] for value in args if value.startswith("--user-data-dir=")))
        (root / "DevToolsActivePort").write_text("45678\n/devtools/browser/synthetic\n", encoding="ascii")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9


class _FakeAdapter:
    def __init__(self, config: ChromeCdpConfig, profile: Path, *, belongs=True):
        self.config = config
        self.profile = profile
        self.belongs = belongs
        self.closed = False

    def initialize(self):
        return ()

    def browser_uses_profile(self, profile):
        return self.belongs and Path(profile) == self.profile and self.config.port == 45678

    def shutdown_browser(self):
        (self.profile / "DevToolsActivePort").unlink(missing_ok=True)
        self.close()

    def close(self):
        self.closed = True


class ChromeSessionManagerTests(unittest.TestCase):
    def test_cdp_shutdown_and_profile_check_keep_arguments_private(self):
        class Channel:
            def __init__(self, args):
                self.args = args
                self.methods = []
                self.closed = False

            def command(self, method, _params, _timeout, _cancelled):
                self.methods.append(method)
                if method == "Browser.getBrowserCommandLine":
                    return {"arguments": self.args}
                return {}

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory(prefix="edgebot-cdp-profile-") as folder:
            adapter = ChromeCdpAdapter(ChromeCdpConfig(45555))
            channel = Channel(["chrome", f"--user-data-dir={folder}"])
            adapter._browser = channel
            adapter._state = CdpState.CONNECTED
            self.assertTrue(adapter.browser_uses_profile(folder))
            self.assertFalse(adapter.browser_uses_profile(Path(folder) / "other"))
            adapter.shutdown_browser()
            self.assertEqual(channel.methods[-1], "Browser.close")
            self.assertTrue(channel.closed)
            self.assertEqual(adapter.state, CdpState.CLOSED)

    def test_managed_chrome_uses_persistent_profile_and_loopback_then_closes_cleanly(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-chrome-profile-") as folder:
            root = Path(folder) / "dedicated-profile"
            processes = []
            adapters = []

            def adapter_factory(config):
                adapter = _FakeAdapter(config, root)
                adapters.append(adapter)
                return adapter

            def process_factory(args, **kwargs):
                process = _FakeProcess(args, **kwargs)
                processes.append(process)
                return process

            manager = ChromeSessionManager(root, chrome_executable=Path(folder) / "chrome.exe",
                                           adapter_factory=adapter_factory, process_factory=process_factory)
            Path(folder, "chrome.exe").write_bytes(b"synthetic executable placeholder")
            acl = patch("experimental.mvp.chrome_session._restrict_windows_acl")
            port_probe = patch.object(manager, "_port_is_open", side_effect=[False, False])
            with acl as restrict, port_probe:
                with patch("experimental.mvp.chrome_session.os.name", "nt"):
                    state = manager.open()
                restrict.assert_called_once_with(root)
            self.assertEqual(state["state"], "running")
            self.assertNotIn("authenticated", state,
                             "CDP/profile availability is not proof of platform authentication")
            args = processes[0].args
            self.assertIn("--remote-debugging-address=127.0.0.1", args)
            self.assertIn(f"--user-data-dir={root}", args)
            self.assertIn("--remote-debugging-port=0", args)
            self.assertFalse(any("cookie" in value.casefold() for value in args))
            self.assertEqual(manager.status()["cdp_address"], "127.0.0.1")
            self.assertNotIn("authenticated", manager.status())
            self.assertEqual(manager.close()["state"], "closed")
            self.assertTrue(root.is_dir(), "session data must survive clean Chrome shutdown")
            self.assertTrue(adapters[0].closed)

    def test_restart_recovers_only_the_chrome_instance_owned_by_profile(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-chrome-reopen-") as folder:
            root = Path(folder) / "profile"
            root.mkdir()
            (root / "DevToolsActivePort").write_text("45678\n/devtools/browser/synthetic\n", encoding="ascii")
            manager = ChromeSessionManager(root, adapter_factory=lambda config: _FakeAdapter(config, root))
            with patch("experimental.mvp.chrome_session._restrict_windows_acl"), \
                    patch.object(manager, "_port_is_open", side_effect=[True, False, False, False]):
                self.assertEqual(manager.open()["state"], "running")
                self.assertEqual(manager.close()["state"], "closed")

    def test_refuses_to_attach_to_another_chrome_profile(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-chrome-mismatch-") as folder:
            root = Path(folder) / "profile"
            root.mkdir()
            (root / "DevToolsActivePort").write_text("45678\n/devtools/browser/synthetic\n", encoding="ascii")
            manager = ChromeSessionManager(root, adapter_factory=lambda config: _FakeAdapter(config, root, belongs=False))
            with patch("experimental.mvp.chrome_session._restrict_windows_acl"), \
                    patch.object(manager, "_port_is_open", return_value=True):
                with self.assertRaises(ChromeSessionError):
                    manager.open()
            self.assertTrue((root / "DevToolsActivePort").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
