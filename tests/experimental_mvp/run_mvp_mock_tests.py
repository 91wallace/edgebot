"""Fixed LEVEL E runner for the synthetic MVP unit cases.

This is an application-level tripwire, not OS isolation. It must be invoked
with CPython ``-I -S -B``. It deliberately has no discovery or CLI selection.
The owner-approved scope contains only fixed synthetic fixtures and methods.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import stat
import sys
import sysconfig
import tempfile
import unittest


TESTS = (
    ("test_auth_flow.py", "AuthWorkflowTests", (
        "test_registration_activation_uses_only_the_synthetic_mailbox",
        "test_registration_without_explicit_consent_stops_for_intervention",
        "test_mfa_captcha_and_consent_challenges_never_auto_continue",
        "test_unknown_result_does_not_retry",
        "test_expired_or_missing_activation_requires_intervention",
        "test_profile_and_references_must_be_synthetic_and_complete",
        "test_operation_reference_cannot_be_reused_across_candidate_identity",
        "test_operation_reference_cannot_be_reused_with_changed_timeout_budget",
        "test_check_only_distinguishes_login_from_registration_required",
    )),
    ("test_application_flow.py", "ApplicationFlowTests", (
        "test_synthetic_end_to_end_match_submit_evidence_and_deduplicate",
        "test_authentication_from_another_revision_is_rejected",
        "test_unknown_legal_answer_requires_human_and_is_not_submitted",
        "test_interrupted_submission_recovers_to_unknown_without_resend",
        "test_salary_scope_and_revocation_are_fail_closed",
        "test_simulated_unknown_submit_is_not_retried",
        "test_snapshot_rejects_daily_quota_counts_below_reserved_submissions",
        "test_failure_before_atomic_finalization_leaves_unknown_recoverable_state",
        "test_full_synthetic_mvp_composes_browser_auth_discovery_and_application",
    )),
    ("test_profile_registry.py", "SyntheticProfileRegistryTests", (
        "test_initial_profile_is_available_by_explicit_candidate_identity",
        "test_revision_requires_expected_current_revision_and_keeps_candidate_identity",
        "test_cross_candidate_and_stale_revision_associations_are_rejected",
        "test_duplicate_initial_profile_and_revision_rebinding_are_rejected",
        "test_unknown_candidate_returns_no_profile",
    )),
    ("test_reference_properties.py", "ReferenceModelProperties", (
        "test_seeded_job_decisions_match_independent_model_after_each_operation",
    )),
    ("test_durable_store.py", "DurableSyntheticStoreTests", (
        "test_profile_and_application_state_survive_store_reopen",
        "test_revision_association_is_durable_and_does_not_copy_answers",
        "test_rejected_write_and_injected_persist_failure_leave_authoritative_bytes_unchanged",
        "test_corrupt_snapshot_is_rejected_without_repair",
        "test_two_store_instances_cannot_both_reserve_last_quota_slot",
        "test_lock_timeout_does_not_change_state",
        "test_revocation_and_submission_start_linearize_and_recover_conservatively",
        "test_revocation_persistence_failure_is_not_confirmed_and_retry_is_idempotent",
        "test_revocation_during_provider_wait_blocks_later_jobs_without_store_lock",
    )),
    ("test_platform_pipeline.py", "SequentialPipelineTests", (
        "test_pipeline_advances_from_exhausted_platform_to_next_fixture",
        "test_invalid_later_platform_is_rejected_before_any_platform_is_processed",
        "test_no_discovered_jobs_returns_empty_batches_without_submission",
    )),
)

TEST_PACKAGE = "__edgebot_mvp_allowlisted_tests__"
DENIED_IMPORTS = (
    "_ctypes", "_multiprocessing", "_posixsubprocess", "_socket", "_ssl", "_winapi",
    "asyncio", "browser_cookie3", "ctypes", "getpass", "http", "httpx", "keyring",
    "multiprocessing", "playwright", "poplib", "requests", "selenium", "signal", "socket",
    "socketserver", "ssl", "subprocess", "urllib.request", "webbrowser", "winreg",
    "win32api", "win32com", "win32cred", "win32crypt", "win32security",
)
PROJECT_SOURCES = (
    "experimental/__init__.py",
    "experimental/m2/__init__.py",
    "experimental/m2/f3/__init__.py",
    "experimental/m2/f3/contracts.py",
    "experimental/m2/f3/coordinator.py",
    "experimental/m2/f3/factory.py",
    "experimental/m2/f3/fixtures.py",
    "experimental/m2/f3/mock_browser.py",
    "experimental/mvp/__init__.py",
    "experimental/mvp/application_flow.py",
    "experimental/mvp/auth_flow.py",
    "experimental/mvp/durable_store.py",
    "experimental/mvp/fixtures.py",
    "experimental/mvp/profile_registry.py",
    "experimental/mvp/runner.py",
    "tests/experimental_mvp/reference_model.py",
    "tests/experimental_mvp/test_auth_flow.py",
    "tests/experimental_mvp/test_application_flow.py",
    "tests/experimental_mvp/test_profile_registry.py",
    "tests/experimental_mvp/test_reference_properties.py",
    "tests/experimental_mvp/test_durable_store.py",
    "tests/experimental_mvp/test_platform_pipeline.py",
    "tests/experimental_mvp/run_mvp_mock_tests.py",
)
DENIED_AUDIT_PREFIXES = ("socket.", "subprocess.", "ctypes.", "winreg.", "signal.")
DENIED_AUDIT_EVENTS = {
    "os.chdir", "os.chmod", "os.chown", "os.exec", "os.fchmod", "os.fchown",
    "os.fork", "os.link", "os.spawn", "os.startfile", "os.symlink", "os.system",
    "os.chflags", "os.lchflags", "os.setxattr", "os.removexattr", "os.utime", "os.kill", "os.killpg",
}


class RunnerRefusal(RuntimeError):
    pass


class SecurityAbort(KeyboardInterrupt):
    pass


_ACTIVE_TEMP_CONTEXTS = []


def _within(path: str, root: str) -> bool:
    try:
        return os.path.normcase(os.path.commonpath((path, root))) == os.path.normcase(root)
    except (ValueError, OSError):
        return False


def _verify_path(path: Path, *, directory: bool) -> str:
    absolute = Path(os.path.abspath(os.fspath(path)))
    if os.path.normcase(os.fspath(absolute)).startswith(("\\\\", "//")):
        raise RunnerRefusal("UNC/reparse-backed paths are not eligible for LEVEL E")
    current = Path(absolute.anchor)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for part in absolute.parts[1:]:
        current /= part
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse:
            raise RunnerRefusal("symlink/reparse point in an authorized path")
    resolved = absolute.resolve(strict=True)
    if os.path.normcase(os.fspath(resolved)) != os.path.normcase(os.fspath(absolute)):
        raise RunnerRefusal("ambiguous authorized path")
    info = os.stat(resolved, follow_symlinks=False)
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise RunnerRefusal("unexpected object in authorized path")
    return os.path.normcase(os.fspath(resolved))


def _redact_import_path(value, roots: tuple[tuple[str, str], ...]) -> str:
    """Return a stable label without disclosing arbitrary host paths."""
    if not isinstance(value, str) or not value:
        return "<non-path-entry>"
    if not os.path.isabs(value):
        return "<relative-path-entry>"
    normalized = os.path.normcase(os.path.abspath(value))
    for label, root in roots:
        if _within(normalized, root):
            relative = os.path.relpath(normalized, root)
            return label if relative == "." else f"{label}/{relative.replace(os.sep, '/')}"
    return "<external-path>"


def _import_path_refusal(value, *, rule: str, reason: str, roots, origin="unverified"):
    safe_path = _redact_import_path(value, tuple(roots))
    raise RunnerRefusal(
        "category=import-path phase=preflight.sys_path "
        f"origin={origin} rule={rule} path={safe_path} reason={reason}"
    )


def _module_name(relative: str) -> str | None:
    path = Path(relative)
    if path.name == "run_mvp_mock_tests.py" or path.name.startswith("test_"):
        return None
    return ".".join(path.parent.parts if path.name == "__init__.py" else (*path.parent.parts, path.stem))


def _validate_import_closure(files: dict[str, str]) -> None:
    names = {name for rel in PROJECT_SOURCES if (name := _module_name(rel)) is not None}
    names.add(TEST_PACKAGE)
    names.add(f"{TEST_PACKAGE}.reference_model")
    names.update(f"{TEST_PACKAGE}.{filename[:-3]}" for filename, _, _ in TESTS)
    roots = {name.split(".", 1)[0] for name in names} | {TEST_PACKAGE}
    stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {"__future__"}
    for rel, path in files.items():
        source = Path(path).read_bytes()
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as error:
            raise RunnerRefusal(f"unparseable allowlisted source: {rel}") from error
        mod = _module_name(rel)
        if mod is None:
            if rel.endswith("reference_model.py"):
                package = TEST_PACKAGE
            elif rel.startswith("tests/"):
                package = TEST_PACKAGE
            else:
                package = ""
        else:
            package = mod if rel.endswith("__init__.py") else mod.rpartition(".")[0]
        for node in ast.walk(tree):
            imported_names = []
            if isinstance(node, ast.Import):
                imported_names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    parts = package.split(".") if package else []
                    if node.level - 1 > len(parts):
                        raise RunnerRefusal(f"relative import escapes package: {rel}")
                    parts = parts[: len(parts) - node.level + 1]
                    if node.module:
                        parts.extend(node.module.split("."))
                    imported_names.append(".".join(parts))
                elif node.module:
                    imported_names.append(node.module)
            for imported in imported_names:
                root = imported.split(".", 1)[0]
                if any(imported == denied or imported.startswith(denied + ".") for denied in DENIED_IMPORTS):
                    raise RunnerRefusal(f"forbidden capability import: {rel}: {imported}")
                if root in roots and imported not in names and imported != TEST_PACKAGE:
                    raise RunnerRefusal(f"local import outside exact source allowlist: {rel}: {imported}")
                if root not in roots and root not in stdlib:
                    raise RunnerRefusal(f"third-party/unreviewed import: {rel}: {imported}")


class _SourceLoader:
    def __init__(self, path: str, display_name: str, package: bool = False):
        self.path, self.display_name, self.package = path, display_name, package

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        code = compile(Path(self.path).read_bytes(), self.display_name, "exec", dont_inherit=True)
        exec(code, module.__dict__)


class _ExactFinder:
    def __init__(self, files: dict[str, str]):
        self.modules = {}
        for rel, path in files.items():
            name = _module_name(rel)
            if name:
                self.modules[name] = (path, rel, rel.endswith("__init__.py"))
        for filename, _, _ in TESTS:
            rel = f"tests/experimental_mvp/{filename}"
            self.modules[f"{TEST_PACKAGE}.{filename[:-3]}"] = (files[rel], rel, False)
        rel = "tests/experimental_mvp/reference_model.py"
        self.modules[f"{TEST_PACKAGE}.reference_model"] = (files[rel], rel, False)

    def find_spec(self, fullname, path=None, target=None):
        entry = self.modules.get(fullname)
        if entry is None:
            return None
        source, display_name, package = entry
        loader = _SourceLoader(source, display_name, package)
        spec = importlib.machinery.ModuleSpec(fullname, loader, origin=source, is_package=package)
        if package:
            spec.submodule_search_locations = [os.path.dirname(source)]
        return spec


class _DenyEnvironment:
    """Fail-closed facade for environment access after runner setup."""

    def __init__(self, reject):
        self._reject = reject

    def __getitem__(self, key):
        self._reject("environment-read", "environ.__getitem__", None, "environment-reads-denied")

    def __setitem__(self, key, value):
        self._reject("environment-mutation", "environ.__setitem__", None, "environment-mutation-denied")

    def __delitem__(self, key):
        self._reject("environment-mutation", "environ.__delitem__", None, "environment-mutation-denied")

    def __iter__(self):
        self._reject("environment-enumeration", "environ.__iter__", None, "environment-enumeration-denied")

    def __len__(self):
        self._reject("environment-enumeration", "environ.__len__", None, "environment-enumeration-denied")

    def get(self, key, default=None):
        self._reject("environment-read", "environ.get", None, "environment-reads-denied")

    def copy(self):
        self._reject("environment-enumeration", "environ.copy", None, "environment-enumeration-denied")


def _main_impl() -> int:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise RunnerRefusal("invoke with CPython -I -S -B")
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 13):
        raise RunnerRefusal("runner is reviewed only for CPython 3.13")
    if os.name != "nt":
        raise RunnerRefusal("runner controls are reviewed only for Windows")
    case_ids = [(filename, class_name, method) for filename, class_name, methods in TESTS for method in methods]
    if len(case_ids) != 36 or len(case_ids) != len(set(case_ids)):
        raise RunnerRefusal("literal test allowlist is not the reviewed 36 unique cases")
    if len(PROJECT_SOURCES) != len(set(PROJECT_SOURCES)):
        raise RunnerRefusal("literal source allowlist contains duplicates")
    script = Path(__file__).absolute()
    root = Path(_verify_path(script.parents[2], directory=True))
    files = {}
    for relative in PROJECT_SOURCES:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise RunnerRefusal("unsafe literal source path")
        absolute = _verify_path(root.joinpath(*path.parts), directory=False)
        if not _within(absolute, os.path.normcase(os.fspath(root))):
            raise RunnerRefusal("source path escaped repository root")
        files[relative] = absolute
    if files["tests/experimental_mvp/run_mvp_mock_tests.py"] != os.path.normcase(os.fspath(script.resolve(strict=True))):
        raise RunnerRefusal("executed runner differs from authorized source")
    _validate_import_closure(files)

    stdlib_paths = sysconfig.get_paths()
    stdlib_roots = set()
    for key in ("stdlib", "platstdlib"):
        value = stdlib_paths.get(key)
        if value and os.path.isdir(value):
            stdlib_roots.add(_verify_path(Path(value), directory=True))
    if os.name == "nt":
        dlls = Path(sys.base_prefix) / "DLLs"
        if dlls.is_dir():
            stdlib_roots.add(_verify_path(dlls, directory=True))
        standard_zip = Path(sys.base_prefix) / f"python{sys.version_info.major}{sys.version_info.minor}.zip"
        if standard_zip.is_file():
            stdlib_roots.add(_verify_path(standard_zip, directory=False))
    if not stdlib_roots:
        raise RunnerRefusal("cannot establish interpreter-owned standard library roots")
    # On CPython 3.13 Windows with -S, venv prefix discovery is disabled and
    # the interpreter base directory is appended to sys.path. It is a startup
    # path, not a permitted import root: prove its relationship to the base
    # executable, then remove it before any allowlisted source is imported.
    if not isinstance(sys.base_prefix, str) or not os.path.isabs(sys.base_prefix):
        raise RunnerRefusal("cannot establish an absolute interpreter base prefix")
    base_root = _verify_path(Path(sys.base_prefix), directory=True)
    base_executable_value = getattr(sys, "_base_executable", None)
    if not isinstance(base_executable_value, str) or not os.path.isabs(base_executable_value):
        raise RunnerRefusal("cannot establish the interpreter base executable")
    base_executable = _verify_path(Path(base_executable_value), directory=False)
    if os.path.normcase(os.path.dirname(base_executable)) != base_root:
        raise RunnerRefusal("interpreter base executable is outside its verified base prefix")
    if base_root in stdlib_roots:
        raise RunnerRefusal("interpreter base prefix overlaps a standard-library import root")
    expected_path = set(stdlib_roots)
    raw_zip = os.path.normcase(os.path.abspath(os.fspath(Path(sys.base_prefix) / f"python{sys.version_info.major}{sys.version_info.minor}.zip")))
    missing_zip_entry = False
    if os.name == "nt" and not os.path.lexists(raw_zip):
        # CPython may place a not-installed stdlib ZIP in sys.path. Keep that
        # startup detail out of the effective import path; lexists above
        # distinguishes a truly absent ZIP from a dangling symlink/reparse.
        missing_zip_entry = True
    seen_paths = set()
    bootstrap_entries = []
    removable_entries = []
    diagnostic_roots = tuple(("<stdlib>", path) for path in stdlib_roots) + (("<python-base>", base_root),)
    for entry in tuple(sys.path):
        if not isinstance(entry, str) or not entry or not os.path.isabs(entry):
            _import_path_refusal(entry, rule="absolute-canonical-reviewed-path", reason="entry is empty, non-string, or relative", roots=diagnostic_roots)
        normalized = os.path.normcase(os.path.abspath(entry))
        if normalized.startswith(("\\\\", "//")) or normalized in seen_paths:
            _import_path_refusal(entry, rule="local-unique-path", reason="UNC or duplicate entry", roots=diagnostic_roots)
        if missing_zip_entry and normalized == raw_zip:
            seen_paths.add(normalized)
            removable_entries.append(entry)
            continue
        if normalized == base_root:
            if normalized != os.path.normcase(os.path.realpath(entry)):
                _import_path_refusal(entry, rule="verified-interpreter-bootstrap-only", reason="base prefix is not canonical", roots=diagnostic_roots, origin="CPython-startup-path")
            seen_paths.add(normalized)
            bootstrap_entries.append(entry)
            continue
        if normalized not in expected_path:
            _import_path_refusal(entry, rule="exact-interpreter-standard-library-roots", reason="entry is not an approved standard-library root", roots=diagnostic_roots)
        if normalized != os.path.normcase(os.path.realpath(entry)):
            _import_path_refusal(entry, rule="canonical-no-reparse-path", reason="entry resolves differently", roots=diagnostic_roots)
        if "site-packages" in normalized.casefold() or "dist-packages" in normalized.casefold():
            _import_path_refusal(entry, rule="no-third-party-import-roots", reason="third-party package path", roots=diagnostic_roots)
        seen_paths.add(normalized)
    if len(bootstrap_entries) > 1:
        _import_path_refusal(base_root, rule="single-interpreter-bootstrap-entry", reason="duplicate base prefix", roots=diagnostic_roots, origin="CPython-startup-path")
    if bootstrap_entries or removable_entries:
        removed = {os.path.normcase(os.path.abspath(entry)) for entry in (*bootstrap_entries, *removable_entries)}
        sys.path[:] = [entry for entry in sys.path if os.path.normcase(os.path.abspath(entry)) not in removed]

    # Read only the standard Windows temp variables before the environment
    # guard; never let tempfile probe candidates by creating/deleting a file.
    # The selected existing directory is canonicalized before one owned
    # workspace is created, and no test/project module has been imported yet.
    temp_candidate = os.getenv("TEMP")
    if temp_candidate is None:
        temp_candidate = os.getenv("TMP")
    if not isinstance(temp_candidate, str) or not temp_candidate.strip():
        raise RunnerRefusal("TEMP/TMP must name an existing local temporary directory")
    raw_temp_path = Path(temp_candidate)
    if not raw_temp_path.is_absolute() or any(part in {".", ".."} for part in raw_temp_path.parts):
        raise RunnerRefusal("TEMP/TMP path must be absolute and traversal-free")
    temp_parent = Path(_verify_path(raw_temp_path, directory=True))
    if _within(os.fspath(temp_parent), os.fspath(root)) or _within(os.fspath(root), os.fspath(temp_parent)):
        raise RunnerRefusal("temporary parent overlaps the repository")
    temp_context = tempfile.TemporaryDirectory(prefix="edgebot-mvp-level-e-", dir=os.fspath(temp_parent))
    _ACTIVE_TEMP_CONTEXTS.append(temp_context)
    temp_root = Path(temp_context.name)
    temp_root = Path(_verify_path(temp_root, directory=True))
    tempfile.tempdir = os.fspath(temp_root)
    temp_metadata_ancestors = {os.path.normcase(os.fspath(temp_root))}
    temp_ancestor = temp_root.parent
    while True:
        temp_metadata_ancestors.add(os.path.normcase(os.fspath(temp_ancestor)))
        if temp_ancestor.parent == temp_ancestor:
            break
        temp_ancestor = temp_ancestor.parent
    project_files = set(files.values())
    stdlib_roots_frozen = tuple(stdlib_roots)
    active = ["pre-import"]
    case = ["none"]
    violation = [None]
    probing = [True]
    active_result = [None]
    pending_write_fds = set()

    def path_of(value):
        if type(value) not in (str, bytes, type(Path())):
            return None
        try:
            return os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(value))))
        except (TypeError, ValueError, OSError):
            return None

    def label(value):
        path = path_of(value)
        if path is None:
            return "<unavailable>"
        if _within(path, os.fspath(temp_root)):
            return "<temporary>/" + os.path.relpath(path, os.fspath(temp_root)).replace("\\", "/")
        for rel, absolute in files.items():
            if path == absolute:
                return "<project>/" + rel
        for base in stdlib_roots_frozen:
            if _within(path, base):
                return "<stdlib>"
        return "<external-path-redacted>"

    def reject(category, operation, path=None, rule="deny-by-default"):
        if probing[0]:
            raise SecurityAbort(category)
        if violation[0] is None:
            violation[0] = (category, operation, label(path), rule, active[0], case[0])
            line = "LEVEL E SECURITY VIOLATION category=%s operation=%s path=%s rule=%s phase=%s case=%s\n" % violation[0]
            try:
                original_os_write(2, line.encode("ascii", "backslashreplace"))
            except BaseException:
                pass
            result = active_result[0]
            if result is not None:
                result.stop()
        raise SecurityAbort(category)

    def allowed_read(path):
        normalized = path_of(path)
        return normalized in project_files or any(_within(normalized or "", base) for base in stdlib_roots_frozen) or _within(normalized or "", os.fspath(temp_root))

    def allowed_write(path):
        normalized = path_of(path)
        return normalized is not None and _within(normalized, os.fspath(temp_root))

    original_open = builtins.open
    def guarded_open(file, mode="r", *args, **kwargs):
        writing = isinstance(mode, str) and any(flag in mode for flag in "wax+")
        if writing:
            if not allowed_write(file):
                reject("filesystem-write", "open", file, "writes-only-under-runner-temp")
        elif not allowed_read(file):
            reject("filesystem-read", "open", file, "reads-from-allowlist-stdlib-or-temp")
        return original_open(file, mode, *args, **kwargs)

    original_os_open = os.open
    original_fdopen = os.fdopen
    original_os_write = os.write
    def guarded_os_open(path, flags, *args, **kwargs):
        write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        if flags & write_mask:
            if not allowed_write(path):
                reject("filesystem-write", "os.open", path, "writes-only-under-runner-temp")
        elif not allowed_read(path):
            reject("filesystem-read", "os.open", path, "reads-from-allowlist-stdlib-or-temp")
        descriptor = original_os_open(path, flags, *args, **kwargs)
        if flags & write_mask:
            pending_write_fds.add(descriptor)
        return descriptor

    def guarded_fdopen(descriptor, mode="r", *args, **kwargs):
        if type(descriptor) is not int or descriptor not in pending_write_fds:
            reject("filesystem-descriptor", "os.fdopen", None, "only-runner-created-temp-fds")
        stream = original_fdopen(descriptor, mode, *args, **kwargs)
        pending_write_fds.discard(descriptor)
        return stream

    def denied_os_read(descriptor, size):
        reject("filesystem-descriptor", "os.read", None, "raw-descriptor-reads-denied")

    def denied_os_write(descriptor, data):
        reject("filesystem-descriptor", "os.write", None, "raw-descriptor-writes-denied")

    def audit(event, args):
        if event == "import":
            name = args[0] if args else ""
            filename = args[1] if len(args) > 1 else None
            if isinstance(name, str) and any(name == denied or name.startswith(denied + ".") for denied in DENIED_IMPORTS):
                reject("import", f"import:{name}", filename, "capability-import-denied")
            if filename and not allowed_read(filename):
                reject("import-origin", f"import:{name}", filename, "origin-must-be-allowlisted")
        elif event == "open":
            filename = args[0] if args else None
            mode = args[1] if len(args) > 1 else "r"
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            writing = (isinstance(mode, str) and any(flag in mode for flag in "wax+")) or bool(flags & write_mask)
            if isinstance(filename, int):
                if filename not in pending_write_fds:
                    reject("filesystem-descriptor", "open:fd", None, "only-runner-created-temp-fds")
            elif writing and not allowed_write(filename):
                reject("filesystem-write", "open", filename, "writes-only-under-runner-temp")
            elif not writing and not allowed_read(filename):
                reject("filesystem-read", "open", filename, "reads-from-allowlist-stdlib-or-temp")
        elif event.startswith(DENIED_AUDIT_PREFIXES) or event in DENIED_AUDIT_EVENTS:
            reject("external-capability", event, None, "network-process-or-platform-denied")
        elif event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.truncate", "os.replace"}:
            candidates = [arg for arg in args[:2] if isinstance(arg, (str, bytes, Path))]
            if not candidates or any(not allowed_write(arg) for arg in candidates):
                reject("filesystem-mutation", event, candidates[0] if candidates else None, "mutations-only-under-runner-temp")
        elif event in {"os.listdir", "os.scandir"}:
            path = args[0] if args else None
            normalized = path_of(path)
            if not allowed_read(path) or not (normalized is not None and _within(normalized, os.fspath(temp_root))) and not any(_within(normalized or "", base) for base in stdlib_roots_frozen):
                reject("directory-enumeration", event, path, "enumeration-only-under-temp-or-stdlib")
        elif event in {"os.putenv", "os.unsetenv"}:
            reject("environment-mutation", event, None, "environment-mutation-denied")

    try:
        sys.addaudithook(audit)
        builtins.open = guarded_open
        os.open = guarded_os_open
        os.fdopen = guarded_fdopen
        os.read = denied_os_read
        os.write = denied_os_write
        for name in ("_exit", "abort"):
            if hasattr(os, name):
                setattr(os, name, lambda *args, _name=name, **kwargs: reject(
                    "process-control", f"os.{_name}", None, "abrupt-process-control-denied"
                ))
        def denied_getenv(key, default=None):
            reject("environment-read", "os.getenv", None, "environment-reads-denied")
        os.getenv = denied_getenv
        if hasattr(os, "getenvb"):
            os.getenvb = denied_getenv
        os.environ = _DenyEnvironment(reject)
        if hasattr(os, "environb"):
            os.environb = _DenyEnvironment(reject)
        # Refuse path-based metadata probes outside reviewed source, stdlib and temp.
        for name in ("stat", "lstat", "access", "listdir", "scandir"):
            original = getattr(os, name)
            def make_guard(function, function_name):
                def guarded(path, *args, **kwargs):
                    normalized = path_of(path)
                    permitted = (
                        normalized in project_files
                        or normalized in temp_metadata_ancestors
                        or (normalized is not None and _within(normalized, os.fspath(temp_root)))
                        or any(_within(normalized or "", base) for base in stdlib_roots_frozen)
                    )
                    if not permitted:
                        reject("filesystem-metadata", f"os.{function_name}", path, "metadata-only-on-reviewed-roots")
                    return function(path, *args, **kwargs)
                return guarded
            setattr(os, name, make_guard(original, name))
    except BaseException as error:
        raise RunnerRefusal("LEVEL E guards could not be installed and verified") from error

    allowed_finders = {
        importlib.machinery.BuiltinImporter,
        importlib.machinery.FrozenImporter,
        importlib.machinery.PathFinder,
    }
    if any(finder not in allowed_finders for finder in sys.meta_path):
        raise RunnerRefusal("custom import finder is present before runner setup")
    for loaded_name, loaded_module in tuple(sys.modules.items()):
        if any(loaded_name == denied or loaded_name.startswith(denied + ".") for denied in DENIED_IMPORTS):
            spec = getattr(loaded_module, "__spec__", None)
            if loaded_name in sys.builtin_module_names and getattr(spec, "origin", None) == "built-in":
                # CPython preloads some capability builtins on Windows before
                # the script starts (currently winreg and _winapi). Remove
                # only verified builtin references; the import audit hook
                # continues to reject later attempts to load them.
                sys.modules.pop(loaded_name, None)
                continue
            if loaded_name == "signal":
                filename = getattr(loaded_module, "__file__", None)
                normalized = path_of(filename) if filename is not None else None
                if normalized is not None and any(_within(normalized, base) for base in stdlib_roots_frozen):
                    # unittest imports signal as part of its own harness. Its
                    # process-control operations remain denied by signal.*
                    # audit events after the guards are installed.
                    continue
            raise RunnerRefusal(f"forbidden capability module is already loaded: {loaded_name}")
        origin = getattr(getattr(loaded_module, "__spec__", None), "origin", None)
        filename = getattr(loaded_module, "__file__", None)
        if filename is not None:
            normalized = path_of(filename)
            if normalized not in project_files and not any(_within(normalized or "", base) for base in stdlib_roots_frozen):
                raise RunnerRefusal(f"preloaded module has an unapproved origin: {loaded_name}")
        elif origin not in (None, "built-in", "frozen"):
            raise RunnerRefusal(f"preloaded module has an unverifiable origin: {loaded_name}")

    # Self-checks dispatch audit events without performing the forbidden operation.
    for event_name, args in (
        ("socket.connect", ("synthetic",)),
        ("subprocess.Popen", ("synthetic",)),
        ("open", (os.path.join(os.fspath(root), "not-allowlisted"), "r", 0)),
        ("os.putenv", ("LEVEL_E_PROBE", b"synthetic")),
    ):
        try:
            sys.audit(event_name, *args)
        except SecurityAbort:
            continue
        else:
            raise RunnerRefusal(f"guard self-check failed for {event_name}")

    forbidden_path = os.path.join(os.fspath(root), "not-allowlisted-level-e-probe")
    def require_tripwire(label, operation):
        try:
            operation()
        except SecurityAbort:
            return
        raise RunnerRefusal(f"guard self-check failed for {label}")

    require_tripwire("builtins.open", lambda: builtins.open(forbidden_path, "r"))
    require_tripwire("os.open", lambda: os.open(forbidden_path, os.O_RDONLY))
    require_tripwire("os.fdopen", lambda: os.fdopen(-1, "r"))
    require_tripwire("os.read", lambda: os.read(-1, 1))
    require_tripwire("os.write", lambda: os.write(1, b"synthetic"))
    require_tripwire("os.getenv", lambda: os.getenv("LEVEL_E_PROBE"))
    require_tripwire("os.environ", lambda: os.environ.get("LEVEL_E_PROBE"))
    for name in ("stat", "lstat", "access", "listdir", "scandir"):
        function = getattr(os, name)
        require_tripwire(f"os.{name}", lambda function=function: function(forbidden_path))
    for name in ("_exit", "abort"):
        if hasattr(os, name):
            function = getattr(os, name)
            require_tripwire(f"os.{name}", lambda function=function: function(0))
    probing[0] = False

    finder = _ExactFinder(files)
    sys.meta_path.insert(0, finder)
    package = type(sys)(TEST_PACKAGE)
    package.__path__ = []
    package.__package__ = TEST_PACKAGE
    sys.modules[TEST_PACKAGE] = package
    before = {rel: hashlib.sha256(Path(path).read_bytes()).hexdigest() for rel, path in files.items()}
    cases = []
    class ImmediateResult(unittest.TextTestResult):
        def startTest(self, test):
            case[0] = test.id()
            active[0] = "test-case"
            active_result[0] = self
            super().startTest(test)

        def stopTest(self, test):
            super().stopTest(test)
            case[0] = "none"
            active[0] = "test-suite"
            active_result[0] = None

    try:
        active[0] = "test-import"
        for filename, class_name, methods in TESTS:
            module_name = f"{TEST_PACKAGE}.{filename[:-3]}"
            module = importlib.import_module(module_name)
            cls = getattr(module, class_name, None)
            if not isinstance(cls, type) or not issubclass(cls, unittest.TestCase):
                raise RunnerRefusal(f"expected test class missing: {filename}:{class_name}")
            found = {name for name in vars(cls) if name.startswith("test_")}
            if found != set(methods):
                raise RunnerRefusal(f"test methods differ from literal allowlist: {filename}")
            cases.extend(cls(name) for name in methods)
        active[0] = "test-suite"
        result = unittest.TextTestRunner(verbosity=2, resultclass=ImmediateResult).run(unittest.TestSuite(cases))
    except SecurityAbort:
        return 1
    finally:
        for name in tuple(sys.modules):
            if name == TEST_PACKAGE or name.startswith(TEST_PACKAGE + "."):
                sys.modules.pop(name, None)
        try:
            temp_context.cleanup()
        except BaseException:
            # The runner returns a failure if its task-scoped files cannot be removed.
            violation[0] = violation[0] or ("temporary-cleanup", "cleanup", "<temporary>", "cleanup-must-succeed", "post-suite", "none")

    if violation[0] is not None:
        return 1
    after = {rel: hashlib.sha256(Path(path).read_bytes()).hexdigest() for rel, path in files.items()}
    if before != after:
        raise RunnerRefusal("allowlisted source changed during execution")
    print(f"LEVEL E fixed MVP cases: {len(cases)}; synthetic temporary writes only; no OS isolation.")
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    """Run preflight and always clean a workspace created before refusal."""
    result = 1
    try:
        result = _main_impl()
    finally:
        cleanup_error = None
        while _ACTIVE_TEMP_CONTEXTS:
            context = _ACTIVE_TEMP_CONTEXTS.pop()
            try:
                context.cleanup()
            except BaseException as error:
                cleanup_error = error
        if cleanup_error is not None:
            raise RunnerRefusal("temporary workspace cleanup failed") from cleanup_error
    return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SecurityAbort:
        raise SystemExit(1)
    except (RunnerRefusal, OSError, ValueError) as error:
        detail = str(error) if isinstance(error, RunnerRefusal) else "preflight or temporary I/O failed; paths redacted"
        print(f"LEVEL E REFUSED: {type(error).__name__}: {detail}", file=sys.stderr)
        raise SystemExit(2)
