"""Durable synthetic application storage confined to an owned temp workspace.

This adapter is experimental, stores fixture references only, and is not an M1
store. Cross-process coordination uses an exclusive lock directory. A stale
lock is reclaimed only when its recorded owner process is confirmed absent;
unknown lock state times out closed.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from threading import RLock, get_ident
import uuid

from .application_flow import (
    ApplicationRecord,
    ApplicationStatus,
    ApplicationStoreSnapshot,
    SubmissionStartResult,
    SyntheticApplicationStore,
    SyntheticEvidence,
    _fixture_id,
)


_WORKSPACE_PREFIX = "edgebot-mvp-synthetic-"
_STATE_NAME = "application-store.json"
_LOCK_NAME = ".application-store.lock"
_MARKER_NAME = ".edgebot-synthetic-workspace.json"


class SyntheticCommitOutcomeUnknown(OSError):
    """Atomic replacement happened, but directory durability could not be confirmed."""


def _json_no_duplicates(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("synthetic metadata contains a duplicate JSON key")
        value[key] = item
    return value


def _canonical_temp_root() -> Path:
    raw = Path(tempfile.gettempdir()).absolute()
    resolved = raw.resolve(strict=True)
    if os.path.normcase(os.fspath(raw)) != os.path.normcase(os.fspath(resolved)):
        raise OSError("temporary root is ambiguous or redirected")
    if os.fspath(resolved).startswith(("\\\\", "//")):
        raise OSError("UNC temporary roots are not permitted")
    return resolved


def _validate_temp_parent(value: Path, temp_root: Path) -> Path:
    raw = Path(value)
    if not raw.is_absolute() or any(part in {".", ".."} for part in raw.parts):
        raise OSError("synthetic workspace parent must be absolute and traversal-free")
    absolute = Path(os.path.abspath(os.fspath(raw)))
    _reject_reparse_components(absolute)
    resolved = absolute.resolve(strict=True)
    if os.path.normcase(os.fspath(absolute)) != os.path.normcase(os.fspath(resolved)):
        raise OSError("synthetic workspace parent is ambiguous or redirected")
    try:
        common = os.path.commonpath((os.fspath(resolved), os.fspath(temp_root)))
    except ValueError as error:
        raise OSError("synthetic workspace parent is on an unauthorized volume") from error
    if os.path.normcase(common) != os.path.normcase(os.fspath(temp_root)):
        raise OSError("synthetic workspace parent must remain under the OS temporary root")
    if not resolved.is_dir():
        raise OSError("synthetic workspace parent must be an existing directory")
    return resolved


def _reject_reparse_components(path: Path) -> None:
    absolute = path.absolute()
    current = Path(absolute.anchor)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for component in absolute.parts[1:]:
        current = current / component
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_flag:
            raise OSError("synthetic storage path contains a reparse point")


def _read_limited_regular_file(path: Path, limit: int) -> bytes:
    _reject_reparse_components(path)
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size < 0 or info.st_size > limit:
        raise ValueError("synthetic metadata file is not a bounded regular file")
    with path.open("rb") as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("synthetic metadata file exceeds its size limit")
    return payload


def _pid_is_alive(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


class SyntheticStorageWorkspace:
    """An owned, uniquely named directory beneath the OS temporary root."""

    def __init__(self, storage_id: str, root: Path) -> None:
        if type(storage_id) is not str or str(uuid.UUID(storage_id)) != storage_id:
            raise ValueError("storage_id must be a canonical UUID")
        raw_root = Path(root)
        if not raw_root.is_absolute() or any(part in {".", ".."} for part in raw_root.parts):
            raise OSError("synthetic workspace root must be absolute and traversal-free")
        absolute = Path(os.path.abspath(os.fspath(raw_root)))
        _reject_reparse_components(absolute)
        resolved = absolute.resolve(strict=True)
        if os.path.normcase(os.fspath(absolute)) != os.path.normcase(os.fspath(resolved)):
            raise OSError("synthetic workspace root is ambiguous or redirected")
        temp_root = _canonical_temp_root()
        try:
            common = os.path.commonpath((os.fspath(resolved), os.fspath(temp_root)))
        except ValueError as error:
            raise OSError("synthetic workspace root is on an unauthorized volume") from error
        if (
            os.path.normcase(common) != os.path.normcase(os.fspath(temp_root))
            or resolved.parent == resolved
            or resolved.name != f"{_WORKSPACE_PREFIX}{storage_id}"
            or not resolved.is_dir()
        ):
            raise OSError("synthetic workspace root must be an owned child of the temporary root")
        marker_path = resolved / _MARKER_NAME
        marker = json.loads(
            _read_limited_regular_file(marker_path, 256).decode("utf-8"),
            object_pairs_hook=_json_no_duplicates,
        )
        if marker != {"format": 1, "storage_id": storage_id, "synthetic_only": True}:
            raise ValueError("synthetic workspace marker is invalid")
        self._storage_id = storage_id
        self._root = resolved

    @classmethod
    def create(cls, *, temporary_parent: Path | None = None) -> "SyntheticStorageWorkspace":
        storage_id = str(uuid.uuid4())
        temp_root = _canonical_temp_root()
        parent = temp_root if temporary_parent is None else Path(temporary_parent).absolute()
        if temporary_parent is not None:
            parent = _validate_temp_parent(Path(temporary_parent), temp_root)
        root = parent / f"{_WORKSPACE_PREFIX}{storage_id}"
        root.mkdir(mode=0o700)
        _reject_reparse_components(root)
        marker = {"format": 1, "storage_id": storage_id, "synthetic_only": True}
        marker_path = root / _MARKER_NAME
        with marker_path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(marker, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        return cls(storage_id, root.resolve(strict=True))

    @classmethod
    def open_existing(
        cls,
        storage_id: str,
        *,
        temporary_parent: Path | None = None,
    ) -> "SyntheticStorageWorkspace":
        if type(storage_id) is not str or str(uuid.UUID(storage_id)) != storage_id:
            raise ValueError("storage_id must be a canonical UUID")
        temp_root = _canonical_temp_root()
        parent = temp_root if temporary_parent is None else _validate_temp_parent(Path(temporary_parent), temp_root)
        root = parent / f"{_WORKSPACE_PREFIX}{storage_id}"
        _reject_reparse_components(root)
        resolved = root.resolve(strict=True)
        if resolved.parent != parent or resolved.name != f"{_WORKSPACE_PREFIX}{storage_id}":
            raise OSError("synthetic workspace is outside its exact temporary root")
        marker_path = resolved / _MARKER_NAME
        _reject_reparse_components(marker_path)
        marker = json.loads(
            _read_limited_regular_file(marker_path, 256).decode("utf-8"),
            object_pairs_hook=_json_no_duplicates,
        )
        if marker != {"format": 1, "storage_id": storage_id, "synthetic_only": True}:
            raise ValueError("synthetic workspace marker is invalid")
        return cls(storage_id, resolved)

    @property
    def storage_id(self) -> str:
        return self._storage_id

    @property
    def root(self) -> Path:
        return self._root


class DurableSyntheticApplicationStore(SyntheticApplicationStore):
    """Snapshot-backed store restricted to a `SyntheticStorageWorkspace`.

    Each mutation reloads the latest committed snapshot under an inter-process
    lock, applies one operation, and atomically replaces the state file. Reads
    also reload under that lock so concurrent processes do not use stale state.
    """

    def __init__(self, workspace: SyntheticStorageWorkspace, *, lock_timeout_seconds: float = 3.0) -> None:
        if type(workspace) is not SyntheticStorageWorkspace:
            raise TypeError("durable store requires an owned synthetic temporary workspace")
        if type(lock_timeout_seconds) not in (int, float) or lock_timeout_seconds <= 0 or lock_timeout_seconds > 60:
            raise ValueError("lock timeout must be in (0, 60] seconds")
        super().__init__()
        self._workspace = workspace
        self._lock_timeout_seconds = float(lock_timeout_seconds)
        self._state_path = workspace.root / _STATE_NAME
        self._process_lock = RLock()
        self._lock_owner: int | None = None
        self._lock_depth = 0
        with self._exclusive_file_lock():
            if os.path.lexists(self._state_path):
                _reject_reparse_components(self._state_path)
                self._reload_locked()
            else:
                self._persist_locked()

    @property
    def requires_registered_profiles(self) -> bool:
        return True

    @classmethod
    def create(cls, *, lock_timeout_seconds: float = 3.0) -> "DurableSyntheticApplicationStore":
        return cls(SyntheticStorageWorkspace.create(), lock_timeout_seconds=lock_timeout_seconds)

    @classmethod
    def reopen(
        cls,
        storage_id: str,
        *,
        temporary_parent: Path | None = None,
        lock_timeout_seconds: float = 3.0,
    ) -> "DurableSyntheticApplicationStore":
        workspace = SyntheticStorageWorkspace.open_existing(storage_id, temporary_parent=temporary_parent)
        return cls(workspace, lock_timeout_seconds=lock_timeout_seconds)

    @property
    def storage_id(self) -> str:
        return self._workspace.storage_id

    @contextmanager
    def _exclusive_file_lock(self):
        with self._process_lock:
            owner_thread = get_ident()
            if self._lock_owner == owner_thread:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            lock_dir = self._workspace.root / _LOCK_NAME
            deadline = time.monotonic() + self._lock_timeout_seconds
            owner_token = str(uuid.uuid4())
            while True:
                try:
                    lock_dir.mkdir(mode=0o700)
                    break
                except FileExistsError:
                    self._reclaim_dead_lock(lock_dir)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("synthetic store lock timed out; no state was changed")
                    time.sleep(0.02)
            owner_path = lock_dir / "owner.json"
            self._lock_owner = owner_thread
            self._lock_depth = 1
            try:
                with owner_path.open("x", encoding="utf-8", newline="\n") as stream:
                    json.dump({"pid": os.getpid(), "token": owner_token}, stream, sort_keys=True, separators=(",", ":"))
                    stream.flush()
                    os.fsync(stream.fileno())
                yield
            finally:
                self._lock_owner = None
                self._lock_depth = 0
                try:
                    if owner_path.exists():
                        _reject_reparse_components(owner_path)
                        owner = json.loads(
                            _read_limited_regular_file(owner_path, 512).decode("utf-8"),
                            object_pairs_hook=_json_no_duplicates,
                        )
                        if owner == {"pid": os.getpid(), "token": owner_token}:
                            owner_path.unlink()
                            lock_dir.rmdir()
                except OSError:
                    # Leave uncertain lock state in place; later callers fail closed.
                    pass

    def _reclaim_dead_lock(self, lock_dir: Path) -> None:
        try:
            _reject_reparse_components(lock_dir)
            owner_path = lock_dir / "owner.json"
            _reject_reparse_components(owner_path)
            owner = json.loads(
                _read_limited_regular_file(owner_path, 512).decode("utf-8"),
                object_pairs_hook=_json_no_duplicates,
            )
            if type(owner) is not dict or set(owner) != {"pid", "token"}:
                return
            pid, token = owner["pid"], owner["token"]
            if type(pid) is not int or pid <= 0 or type(token) is not str or str(uuid.UUID(token)) != token:
                return
            if _pid_is_alive(pid):
                return
            quarantined = self._workspace.root / f".stale-lock-{uuid.uuid4()}"
            os.replace(lock_dir, quarantined)
            stale_owner = quarantined / "owner.json"
            _reject_reparse_components(stale_owner)
            stale_owner.unlink()
            quarantined.rmdir()
        except (OSError, ValueError, json.JSONDecodeError):
            # Malformed/ambiguous ownership is not proof of staleness.
            return

    def _install_snapshot(self, snapshot: ApplicationStoreSnapshot) -> None:
        restored = SyntheticApplicationStore.restore(snapshot)
        with self._lock:
            self._records = restored._records
            self._evidence = restored._evidence
            self._daily_counts = restored._daily_counts
            self._total_counts = restored._total_counts
            self._reserved_keys = restored._reserved_keys
            self._reservation_days = restored._reservation_days
            self._revoked = restored._revoked
            self._inflight_owners = restored._inflight_owners
            self._profiles = restored._profiles
            self._current_profiles = restored._current_profiles

    def _reload_locked(self) -> None:
        payload = _read_limited_regular_file(self._state_path, 2_000_000)
        snapshot = ApplicationStoreSnapshot(payload)
        restored = SyntheticApplicationStore.restore(snapshot)
        for record in restored.records():
            profile = restored.read_profile_revision(record.candidate_ref, record.revision_ref)
            if profile is None or profile.intake_ref != record.intake_ref:
                raise ValueError("durable snapshot contains an application without a verified profile revision")
        self._install_snapshot(snapshot)

    def _persist_locked(self) -> None:
        snapshot = SyntheticApplicationStore.snapshot(self)
        root = self._workspace.root
        _reject_reparse_components(root)
        if os.path.lexists(self._state_path):
            _reject_reparse_components(self._state_path)
            info = os.lstat(self._state_path)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("synthetic state target is not a regular file")
        fd, temp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=root)
        temp_path = Path(temp_name)
        replaced = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(snapshot.payload)
                stream.flush()
                os.fsync(stream.fileno())
            _reject_reparse_components(temp_path)
            os.replace(temp_path, self._state_path)
            replaced = True
            if os.name != "nt":
                directory_fd = os.open(root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except BaseException as error:
            if replaced:
                raise SyntheticCommitOutcomeUnknown(
                    "atomic replacement is visible but directory durability is uncertain; "
                    f"reopen storage_id={self.storage_id} and reconcile"
                ) from error
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass
            raise

    def _read(self, method_name: str, *args, **kwargs):
        with self._exclusive_file_lock():
            self._reload_locked()
            return getattr(super(), method_name)(*args, **kwargs)

    def _mutate(self, method_name: str, *args, **kwargs):
        with self._exclusive_file_lock():
            self._reload_locked()
            before = SyntheticApplicationStore.snapshot(self)
            try:
                result = getattr(super(), method_name)(*args, **kwargs)
                changed = result is None or result is True or result is SubmissionStartResult.STARTED
                if changed:
                    self._persist_locked()
                return result
            except SyntheticCommitOutcomeUnknown:
                # Keep process memory aligned with the atomically replaced file;
                # the caller still receives an explicit ambiguous-commit error.
                self._reload_locked()
                raise
            except BaseException:
                self._install_snapshot(before)
                raise

    def get(self, key):
        return self._read("get", key)

    def records(self):
        return self._read("records")

    def evidence(self):
        return self._read("evidence")

    def counts(self, authorization_ref, when):
        return self._read("counts", authorization_ref, when)

    def is_revoked(self, authorization_ref):
        return self._read("is_revoked", authorization_ref)

    def submission_owner_is_alive(self, key):
        with self._exclusive_file_lock():
            self._reload_locked()
            with self._lock:
                owner_pid = self._inflight_owners.get(key)
            return owner_pid is not None and _pid_is_alive(owner_pid)

    def read_current_profile(self, candidate_ref):
        return self._read("read_current_profile", candidate_ref)

    def read_profile_revision(self, candidate_ref, revision_ref):
        return self._read("read_profile_revision", candidate_ref, revision_ref)

    def profile_revisions(self, candidate_ref):
        return self._read("profile_revisions", candidate_ref)

    def snapshot(self):
        return self._read("snapshot")

    def put_if_absent(self, key, record):
        return self._mutate("put_if_absent", key, record)

    def replace(self, key, record):
        if type(record) is ApplicationRecord and record.status is ApplicationStatus.SUBMITTING:
            raise ValueError("durable SUBMITTING state must be created by atomic begin_submission")
        return self._mutate("replace", key, record)

    def transition_if_status(self, key, expected, record):
        if type(record) is ApplicationRecord and record.status is ApplicationStatus.SUBMITTING:
            raise ValueError("durable SUBMITTING state must be created by atomic begin_submission")
        return self._mutate("transition_if_status", key, expected, record)

    def finalize_with_evidence(self, key, record, evidence: SyntheticEvidence):
        return self._mutate("finalize_with_evidence", key, record, evidence)

    def reserve_submission(self, key, authorization_ref, when, daily_limit, total_limit):
        return self._mutate("reserve_submission", key, authorization_ref, when, daily_limit, total_limit)

    def begin_submission(
        self, key, authorization_ref, when, valid_from, valid_until,
        daily_limit, total_limit, record,
    ):
        return self._mutate(
            "begin_submission", key, authorization_ref, when, valid_from,
            valid_until, daily_limit, total_limit, record,
        )

    def revoke(self, authorization_ref):
        return self._mutate("revoke", authorization_ref)

    def register_profile(self, profile):
        return self._mutate("register_profile", profile)

    def associate_profile_revision(self, profile, *, expected_current_revision_ref):
        return self._mutate("associate_profile_revision", profile, expected_current_revision_ref=expected_current_revision_ref)
