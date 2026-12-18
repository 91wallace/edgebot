"""Optional user-owned Chrome profile with loopback-only DevTools access."""

from __future__ import annotations

import csv
import io
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
from typing import Callable

from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig
from experimental.m2.f3.chrome_factory import attach_local_chrome


class ChromeSessionError(RuntimeError):
    pass


def default_chrome_profile_path() -> Path:
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "Edgebot" / "ChromeProfile"
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return data_home / "edgebot" / "chrome-profile"


def find_chrome_executable() -> Path:
    candidates = []
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which("chrome") or shutil.which("google-chrome")
    if found:
        return Path(found)
    raise ChromeSessionError("Google Chrome was not found in its standard Windows location")


def _reject_reparse_components(path: Path) -> None:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for component in absolute.parts[1:]:
        current = current / component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_flag:
            raise ChromeSessionError("Chrome profile path contains a reparse point")


def _restrict_windows_acl(path: Path) -> None:
    identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                              text=True, timeout=5, check=False)
    rows = list(csv.reader(io.StringIO(identity.stdout))) if identity.returncode == 0 else []
    sid = rows[0][1].strip() if rows and len(rows[0]) > 1 else ""
    if not re.fullmatch(r"S-1-(?:\d+-)*\d+", sid):
        raise ChromeSessionError("Could not identify the current Windows user for profile permissions")
    result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
                             "/T", "/C"], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode != 0:
        raise ChromeSessionError("Windows could not restrict Chrome profile permissions to this user")


class ChromeSessionManager:
    """Launch/recover one dedicated Chrome profile; never reads cookie data."""

    def __init__(self, root: str | Path | None = None, *, chrome_executable: str | Path | None = None,
                 adapter_factory: Callable[[ChromeCdpConfig], ChromeCdpAdapter] = attach_local_chrome,
                 process_factory: Callable[..., subprocess.Popen] = subprocess.Popen,
                 cdp_config_factory: Callable[[int], ChromeCdpConfig] | None = None):
        self.root = Path(root) if root is not None else default_chrome_profile_path()
        self.chrome_executable = Path(chrome_executable) if chrome_executable else None
        self.adapter_factory = adapter_factory
        self.process_factory = process_factory
        self.cdp_config_factory = cdp_config_factory or (lambda port: ChromeCdpConfig(port, timeout_seconds=2.0))
        self._process: subprocess.Popen | None = None
        self._adapter: ChromeCdpAdapter | None = None
        self._port: int | None = None
        self._lock = threading.RLock()

    @property
    def _active_port_file(self) -> Path:
        return self.root / "DevToolsActivePort"

    def status(self) -> dict:
        with self._lock:
            if self._process is not None and self._process.poll() is not None:
                self._process = None
                if self._adapter is not None:
                    self._adapter.close()
                    self._adapter = None
                self._port = None
            if self._adapter is not None:
                try:
                    self._adapter.initialize()
                except Exception:
                    self._adapter.close()
                    self._adapter = None
                    self._process = None
                    self._port = None
                    return {"state": "failed", "persistent_profile": True,
                            "cdp_address": "127.0.0.1", "message": "Chrome session disconnected"}
            return {"state": "running" if self._adapter is not None else "closed",
                    "persistent_profile": True, "cdp_address": "127.0.0.1" if self._adapter else None}

    @property
    def adapter(self) -> ChromeCdpAdapter | None:
        """Current local CDP client; never returns its endpoint or credentials."""
        return self._adapter

    def active_cdp_port(self, *, attach: bool = True) -> int:
        """Return the active loopback CDP port for local-only controllers."""
        with self._lock:
            if self._port is not None and self._port_is_open(self._port):
                return self._port
            if attach and self._active_port_file.exists():
                self.attach_existing()
                if self._port is not None and self._port_is_open(self._port):
                    return self._port
            raise ChromeSessionError("The EdgeBot Chrome session is not running; open it first")

    def attach_existing(self) -> dict:
        """Attach to the existing EdgeBot profile without launching another Chrome."""
        with self._lock:
            if self._adapter is not None:
                return self.status()
            if not self._active_port_file.exists():
                raise ChromeSessionError("The EdgeBot Chrome session is not running; open it first")
            port = self._read_active_port()
            if not self._port_is_open(port):
                raise ChromeSessionError("The saved EdgeBot Chrome session is not reachable")
            self._attach_existing()
            return self.status()

    def open_gui_tab(self, url: str):
        """Open an explicitly requested, policy-allowed tab on the existing Chrome adapter."""
        from experimental.mvp.gui_interaction import CdpGuiAdapter

        with self._lock:
            if self._adapter is None:
                raise ChromeSessionError("Open the EdgeBot Chrome session before using GUI fallback")
            try:
                tab = self._adapter.open_tab(url)
                self._adapter.select_tab(tab.target_id)
                return CdpGuiAdapter(self._adapter), tab
            except Exception as exc:
                raise ChromeSessionError("Chrome could not open the task-scoped GUI tab") from exc

    def close_gui_tab(self, target_id: str) -> None:
        """Close only a target created by the existing adapter for this task."""
        with self._lock:
            if self._adapter is None:
                return
            try:
                self._adapter.close_tab(target_id)
            except Exception as exc:
                raise ChromeSessionError("Chrome could not close the task GUI tab") from exc

    def open(self) -> dict:
        with self._lock:
            if self._adapter is not None:
                if self._process is None or self._process.poll() is None:
                    return self.status()
                self._adapter.close()
                self._adapter = None
                self._process = None
                self._port = None
            self._prepare_profile()
            if self._active_port_file.exists():
                port = self._read_active_port()
                if self._port_is_open(port):
                    self._attach_existing()
                    return self.status()
                # Chrome leaves this generated endpoint file on some clean
                # Windows exits. It is safe to remove only after proving the
                # recorded loopback port is no longer listening.
                self._remove_stale_endpoint(port)
            executable = self.chrome_executable or find_chrome_executable()
            if not executable.is_file():
                raise ChromeSessionError("Configured Google Chrome executable does not exist")
            args = [str(executable), f"--user-data-dir={self.root}",
                    "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                    "--enable-automation", "--no-first-run", "--no-default-browser-check", "about:blank"]
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
            self._process = self.process_factory(args, stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                 creationflags=flags)
            try:
                self._wait_for_chrome()
            except Exception:
                if self._process is not None and self._process.poll() is None:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait(timeout=3)
                self._process = None
                raise
            return self.status()

    def close(self) -> dict:
        with self._lock:
            if self._adapter is None and self._active_port_file.exists():
                self._prepare_profile()
                port = self._read_active_port()
                if self._port_is_open(port):
                    self._attach_existing()
                else:
                    self._remove_stale_endpoint(port)
            if self._adapter is not None:
                adapter, self._adapter = self._adapter, None
                try:
                    adapter.shutdown_browser()
                except Exception as exc:
                    self._adapter = adapter
                    raise ChromeSessionError("Chrome did not confirm a clean shutdown; its profile was left intact") from exc
            process = self._process
            if process is not None:
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired as exc:
                    raise ChromeSessionError("Chrome is closing; retry after its profile finishes saving") from exc
            if self._port is not None:
                deadline = time.monotonic() + 10
                while self._port_is_open(self._port) and time.monotonic() < deadline:
                    time.sleep(.1)
                if self._port_is_open(self._port):
                    raise ChromeSessionError("Chrome is still closing; its persistent profile was not removed")
                self._remove_stale_endpoint(self._port)
            self._process = None
            self._port = None
            return self.status()

    def _prepare_profile(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _reject_reparse_components(self.root)
        if not self.root.is_dir():
            raise ChromeSessionError("Chrome profile path is not a directory")
        if os.name == "nt":
            _restrict_windows_acl(self.root)
        else:
            self.root.chmod(0o700)

    def _read_active_port(self) -> int:
        try:
            _reject_reparse_components(self._active_port_file)
            lines = self._active_port_file.read_text(encoding="ascii").splitlines()
            port = int(lines[0])
        except (OSError, ValueError, IndexError, UnicodeError) as exc:
            raise ChromeSessionError("Existing Chrome profile has an invalid DevTools endpoint") from exc
        if not 1 <= port <= 65535 or len(lines) < 2 or not re.fullmatch(r"/devtools/browser/[A-Za-z0-9._-]{1,160}", lines[1]):
            raise ChromeSessionError("Existing Chrome profile has an invalid DevTools endpoint")
        return port

    @staticmethod
    def _port_is_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.2):
                return True
        except OSError:
            return False

    def _remove_stale_endpoint(self, expected_port: int) -> None:
        """Remove only Chrome's runtime endpoint metadata after its port closes."""
        if self._port_is_open(expected_port):
            raise ChromeSessionError("Chrome DevTools is still active; its profile was left intact")
        try:
            _reject_reparse_components(self._active_port_file)
            if self._active_port_file.exists():
                self._active_port_file.unlink()
        except OSError as exc:
            raise ChromeSessionError("Could not clear stale Chrome endpoint metadata") from exc

    def _attach_existing(self) -> None:
        port = self._read_active_port()
        adapter = self.adapter_factory(self.cdp_config_factory(port))
        try:
            adapter.initialize()
            if not adapter.browser_uses_profile(self.root):
                raise ChromeSessionError("DevTools endpoint does not belong to the EdgeBot Chrome profile")
        except Exception:
            adapter.close()
            raise ChromeSessionError("Existing EdgeBot Chrome session could not be verified; close it manually and retry") from None
        self._adapter, self._port = adapter, port

    def _wait_for_chrome(self) -> None:
        deadline = time.monotonic() + 20
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise ChromeSessionError("Chrome exited before its loopback DevTools endpoint was ready")
            if self._active_port_file.exists():
                try:
                    self._attach_existing()
                    return
                except ChromeSessionError as exc:
                    last_error = exc
            time.sleep(.1)
        raise ChromeSessionError("Chrome DevTools did not become ready on loopback") from last_error
