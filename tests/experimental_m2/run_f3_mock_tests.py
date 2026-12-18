"""Fail-closed LEVEL E runner for the fixed F3 mock-only unit-test allowlist.

This is an application-level tripwire, not an OS sandbox. Invoke only as:
    python -I -S -B tests/experimental_m2/run_f3_mock_tests.py
No test module is imported until flags, paths, source files, import paths and
runtime guards have been checked.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import stat
import sys
import sysconfig
import unittest


ALLOWED_TEST_MODULE = "__edgebot_f3_allowlisted_tests__"
ALLOWED_TEST_CASES = (
    "test_navigation_is_fixture_only",
    "test_factory_exposes_only_fixed_mock_coordinator",
    "test_fixture_flow_and_synthetic_evidence",
    "test_fill_accepts_only_fixture_value_keys",
    "test_action_is_idempotent_and_conflicting_reuse_rejected",
    "test_checkpoint_recovery_preserves_action_idempotence",
    "test_cannot_fill_action_or_secret_fields",
    "test_timeouts_fail_closed",
    "test_cancel_and_close_are_idempotent",
    "test_recovery_restores_only_synthetic_checkpoint",
    "test_recovery_rejects_terminal_checkpoint",
    "test_recovery_rejects_unknown_page",
    "test_state_transitions_require_initialization",
    "test_fixture_values_must_be_marked_synthetic",
)

ALLOWED_SOURCE_FILES = (
    "tests/experimental_m2/run_f3_mock_tests.py",
    "tests/experimental_m2/test_f3_mock_browser.py",
    "experimental/__init__.py",
    "experimental/m2/__init__.py",
    "experimental/m2/f3/__init__.py",
    "experimental/m2/f3/contracts.py",
    "experimental/m2/f3/coordinator.py",
    "experimental/m2/f3/factory.py",
    "experimental/m2/f3/fixtures.py",
    "experimental/m2/f3/mock_browser.py",
)
ALLOWED_DIRS = (
    ".",
    "tests",
    "tests/experimental_m2",
    "experimental",
    "experimental/m2",
    "experimental/m2/f3",
)
DENIED_IMPORT_PREFIXES = (
    "_ctypes",
    "_multiprocessing",
    "_posixsubprocess",
    "_socket",
    "_ssl",
    "_winapi",
    "asyncio",
    "browser_cookie3",
    "getpass",
    "http",
    "keyring",
    "multiprocessing",
    "msvcrt",
    "poplib",
    "pty",
    "selenium",
    "playwright",
    "undetected_chromedriver",
    "requests",
    "httpx",
    "socket",
    "socketserver",
    "subprocess",
    "ssl",
    "telnetlib",
    "webbrowser",
    "winreg",
    "win32api",
    "win32com",
    "win32cred",
    "win32crypt",
    "win32security",
    "ctypes",
    "urllib.request",
    "urllib.robotparser",
    "http.client",
    "ftplib",
    "smtplib",
    "imaplib",
    "xmlrpc",
)
# CPython 3.13 on Windows preloads winreg during interpreter startup and loads
# _winapi while importing the runner's standard-library dependencies. These
# exact built-in modules are not test imports; they are removed from sys.modules
# before the test import, while explicit imports remain denied.
CPYTHON_BOOTSTRAP_BUILTINS = frozenset({"winreg", "_winapi"})
DENIED_AUDIT_PREFIXES = (
    "socket.",
    "subprocess.",
    "ctypes.",
    "winreg.",
)
DENIED_AUDIT_EVENTS = {
    "os.chdir",
    "os.chmod",
    "os.chown",
    "os.exec",
    "os.fchmod",
    "os.fchown",
    "os.fork",
    "os.link",
    "os.mkdir",
    "os.remove",
    "os.rename",
    "os.rmdir",
    "os.spawn",
    "os.startfile",
    "os.symlink",
    "os.system",
    "os.truncate",
    "os.utime",
}


class LevelEGuardViolation(PermissionError):
    """Raised when a LEVEL E test attempts a forbidden capability."""


class LevelESecurityViolation(KeyboardInterrupt):
    """Fatal application-level tripwire that unittest must not swallow."""


class RunnerConfigurationError(RuntimeError):
    """Raised when the constrained runner cannot establish its controls."""


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.normcase(os.path.commonpath((path, root))) == os.path.normcase(root)
    except (ValueError, OSError):
        return False


def _has_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for part in absolute.parts[1:]:
        current = current / part
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode):
            return True
        if getattr(info, "st_file_attributes", 0) & reparse_flag:
            return True
    return False


def _canonical_existing(path: Path, *, expect_directory: bool) -> str:
    absolute = Path(os.path.abspath(os.fspath(path)))
    if _has_reparse_component(absolute):
        raise RunnerConfigurationError(f"reparse point or symlink rejected: {path}")
    resolved = absolute.resolve(strict=True)
    if os.path.normcase(os.fspath(resolved)) != os.path.normcase(os.fspath(absolute)):
        raise RunnerConfigurationError(f"ambiguous path rejected: {path}")
    info = os.stat(resolved, follow_symlinks=False)
    valid = stat.S_ISDIR(info.st_mode) if expect_directory else stat.S_ISREG(info.st_mode)
    if not valid:
        raise RunnerConfigurationError(f"unexpected filesystem object: {path}")
    return os.path.normcase(os.fspath(resolved))


def _resolve_allowlisted_file(root: Path, relative_name: str) -> str:
    relative = Path(relative_name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise RunnerConfigurationError("allowlist contains an unsafe relative path")
    candidate = root.joinpath(*relative.parts)
    canonical = _canonical_existing(candidate, expect_directory=False)
    if not _inside(canonical, os.path.normcase(os.fspath(root))):
        raise RunnerConfigurationError("allowlisted file escaped repository root")
    return canonical


def _stdlib_roots() -> tuple[str, ...]:
    paths = sysconfig.get_paths()
    candidates = [paths.get("stdlib"), paths.get("platstdlib"), sysconfig.get_config_var("DESTSHARED")]
    if os.name == "nt":
        # Windows Python keeps extension modules under this interpreter-owned directory;
        # some builds leave sysconfig's DESTSHARED unset even though it is on sys.path.
        candidates.append(os.path.join(sys.base_prefix, "DLLs"))
    roots: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        absolute = os.path.normcase(os.path.abspath(candidate))
        if absolute.startswith(("\\\\", "//")):
            raise RunnerConfigurationError("UNC standard-library path is forbidden")
        if os.path.isdir(absolute):
            roots.add(_canonical_existing(Path(absolute), expect_directory=True))
    # The Windows standard-library zip is an interpreter distribution path.
    zip_candidate = Path(sys.base_prefix) / f"python{sys.version_info.major}{sys.version_info.minor}.zip"
    if os.path.normcase(os.path.abspath(os.fspath(zip_candidate))).startswith(("\\\\", "//")):
        raise RunnerConfigurationError("UNC standard-library archive path is forbidden")
    if zip_candidate.is_file():
        roots.add(_canonical_existing(zip_candidate, expect_directory=False))
    if not roots:
        raise RunnerConfigurationError("standard-library roots could not be established")
    return tuple(sorted(roots))


def _path_string(value: object) -> str | None:
    if isinstance(value, (str, bytes, os.PathLike)):
        try:
            return os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(value))))
        except (TypeError, ValueError, OSError):
            return None
    return None


def _module_name_for_path(relative_name: str) -> str | None:
    if relative_name in {"tests/experimental_m2/run_f3_mock_tests.py", "tests/experimental_m2/test_f3_mock_browser.py"}:
        return None
    path = Path(relative_name)
    if path.name == "__init__.py":
        parts = path.parent.parts
    else:
        parts = (*path.parent.parts, path.stem)
    return ".".join(parts)


def _validate_static_import_graph(expected_files: dict[str, str]) -> None:
    """Parse the fixed source set without executing it and reject non-stdlib imports."""
    local_modules = {
        name
        for relative in ALLOWED_SOURCE_FILES
        if (name := _module_name_for_path(relative)) is not None
    }
    stdlib_roots = set(sys.stdlib_module_names) | set(sys.builtin_module_names) | {"__future__"}
    local_roots = {name.split(".", 1)[0] for name in local_modules}

    for relative, absolute in expected_files.items():
        source = Path(absolute).read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=relative)
        except SyntaxError as exc:
            raise RunnerConfigurationError(f"allowlisted source is not parseable: {relative}") from exc
        current_module = _module_name_for_path(relative)
        if current_module is None:
            current_module = "__edgebot_f3_allowlisted_tests__" if relative.endswith("test_f3_mock_browser.py") else "__runner__"
        current_package = current_module if relative.endswith("__init__.py") else current_module.rpartition(".")[0]

        for node in ast.walk(tree):
            imported_names: list[str] = []
            if isinstance(node, ast.Import):
                imported_names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    package_parts = current_package.split(".") if current_package else []
                    ascend = node.level - 1
                    if ascend > len(package_parts):
                        raise RunnerConfigurationError(f"relative import escapes package: {relative}")
                    base = package_parts[: len(package_parts) - ascend]
                    if node.module:
                        base.extend(node.module.split("."))
                    imported_names.append(".".join(base))
                elif node.module:
                    imported_names.append(node.module)
                else:
                    raise RunnerConfigurationError(f"unresolved import form in {relative}")

            for imported in imported_names:
                root_name = imported.split(".", 1)[0]
                if root_name in local_roots:
                    if imported not in local_modules:
                        raise RunnerConfigurationError(f"local import is outside the exact allowlist: {relative}: {imported}")
                elif root_name not in stdlib_roots:
                    raise RunnerConfigurationError(f"non-standard dependency is not eligible for LEVEL E: {relative}: {imported}")
                if any(imported == denied or imported.startswith(denied + ".") for denied in DENIED_IMPORT_PREFIXES):
                    raise RunnerConfigurationError(f"forbidden capability import in allowlisted source: {relative}: {imported}")


class _ExactSourceLoader:
    """Compile only a prevalidated allowlisted source, without probing .pyc files."""

    def __init__(self, source_path: str, *, is_package: bool) -> None:
        self._source_path = source_path
        self._is_package = is_package

    def create_module(self, spec):
        return None

    def exec_module(self, module) -> None:
        # The audit hook is already armed. This exact path is in ALLOWED_SOURCE_FILES.
        with open(self._source_path, "rb") as source_file:
            source_bytes = source_file.read()
        code = compile(source_bytes, self._source_path, "exec", dont_inherit=True)
        exec(code, module.__dict__)

    def get_filename(self, fullname: str) -> str:
        return self._source_path


class _ExactAllowlistFinder:
    """Resolve project imports only from the literal source-file allowlist."""

    def __init__(self, expected_files: dict[str, str]) -> None:
        self._modules: dict[str, tuple[str, bool]] = {}
        for relative, absolute in expected_files.items():
            module_name = _module_name_for_path(relative)
            if module_name is not None:
                self._modules[module_name] = (absolute, relative.endswith("/__init__.py"))

    def find_spec(self, fullname: str, path=None, target=None):
        entry = self._modules.get(fullname)
        if entry is None:
            return None
        source_path, is_package = entry
        loader = _ExactSourceLoader(source_path, is_package=is_package)
        spec = importlib.machinery.ModuleSpec(fullname, loader, origin=source_path, is_package=is_package)
        if is_package:
            spec.submodule_search_locations = [os.path.dirname(source_path)]
        return spec


def _main() -> int:
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise RunnerConfigurationError("refusing execution; invoke Python with -I -S -B")

    raw_script_path = Path(__file__)
    if ".." in raw_script_path.parts:
        raise RunnerConfigurationError("ambiguous runner path containing parent traversal")
    script_path = raw_script_path.absolute()
    if _has_reparse_component(script_path):
        raise RunnerConfigurationError("runner path contains a symlink/reparse point")
    root = script_path.parents[2].resolve(strict=True)
    if os.fspath(root.anchor).startswith(("\\\\", "//")):
        raise RunnerConfigurationError("network/UNC repository paths are forbidden in LEVEL E")
    root_string = _canonical_existing(root, expect_directory=True)
    expected_files = {
        relative: _resolve_allowlisted_file(root, relative)
        for relative in ALLOWED_SOURCE_FILES
    }
    runner_file = expected_files["tests/experimental_m2/run_f3_mock_tests.py"]
    if os.path.normcase(os.fspath(script_path.resolve(strict=True))) != runner_file:
        raise RunnerConfigurationError("executed runner does not match its allowlisted source path")

    _validate_static_import_graph(expected_files)

    # Do not accept cached bytecode for the test or F3 code; -B prevents new caches.
    for relative in ALLOWED_SOURCE_FILES:
        source = Path(expected_files[relative])
        try:
            cache_file = Path(importlib.util.cache_from_source(os.fspath(source)))
        except (NotImplementedError, ValueError) as exc:
            raise RunnerConfigurationError("cannot establish bytecode cache path") from exc
        if os.path.lexists(cache_file):
            raise RunnerConfigurationError("pre-existing bytecode cache for allowlisted source; refusing run")

    stdlib_roots = _stdlib_roots()
    raw_base_prefix = os.path.abspath(sys.base_prefix)
    if os.path.normcase(raw_base_prefix).startswith(("\\\\", "//")):
        raise RunnerConfigurationError("UNC Python installation path is forbidden")
    base_prefix = _canonical_existing(Path(raw_base_prefix), expect_directory=True)
    base_executable_value = getattr(sys, "_base_executable", None)
    if not base_executable_value:
        raise RunnerConfigurationError("interpreter base executable could not be established")
    raw_base_executable = os.path.abspath(base_executable_value)
    if os.path.normcase(raw_base_executable).startswith(("\\\\", "//")):
        raise RunnerConfigurationError("UNC base executable path is forbidden")
    base_executable = _canonical_existing(Path(raw_base_executable), expect_directory=False)
    if not _inside(base_executable, base_prefix):
        raise RunnerConfigurationError("base executable is outside the verified Python installation")

    allowed_sys_path_entries = set(stdlib_roots)
    allowed_sys_path_entries.update({root_string, base_prefix})
    missing_standard_zip = os.path.normcase(
        os.path.abspath(os.path.join(base_prefix, f"python{sys.version_info.major}{sys.version_info.minor}.zip"))
    )
    inert_missing_entries: set[str] = set()
    if os.name == "nt" and not os.path.exists(missing_standard_zip):
        # CPython adds this conventional zip path on Windows even when the archive is absent.
        # Accept only this exact absent entry, then remove it so it cannot become a late import source.
        allowed_sys_path_entries.add(missing_standard_zip)
        inert_missing_entries.add(missing_standard_zip)

    seen_sys_path_entries: set[str] = set()
    for entry in sys.path:
        if not isinstance(entry, str) or not entry:
            raise RunnerConfigurationError("empty import path entry is forbidden")
        path_for_parts = entry.replace(os.altsep, os.sep) if os.altsep else entry
        raw_parts = path_for_parts.split(os.sep)
        if not os.path.isabs(entry) or any(part in {".", ".."} for part in raw_parts):
            raise RunnerConfigurationError("relative or traversing Python import path")
        normalized = os.path.normcase(os.path.abspath(entry))
        if normalized.startswith(("\\\\", "//")):
            raise RunnerConfigurationError("UNC Python import path is forbidden")
        if normalized in seen_sys_path_entries:
            raise RunnerConfigurationError("duplicate Python import path is forbidden")
        seen_sys_path_entries.add(normalized)
        if "site-packages" in normalized.casefold() or "dist-packages" in normalized.casefold():
            raise RunnerConfigurationError("third-party package path is forbidden in LEVEL E")
        if normalized != os.path.normcase(os.path.realpath(entry)):
            raise RunnerConfigurationError("symlinked or ambiguous Python import path")
        if normalized not in allowed_sys_path_entries:
            raise RunnerConfigurationError("unapproved Python import path")
    if inert_missing_entries:
        sys.path[:] = [
            entry
            for entry in sys.path
            if os.path.normcase(os.path.abspath(entry)) not in inert_missing_entries
        ]

    allowed_finders = {
        importlib.machinery.BuiltinImporter,
        importlib.machinery.FrozenImporter,
        importlib.machinery.PathFinder,
    }
    if any(finder not in allowed_finders for finder in sys.meta_path):
        raise RunnerConfigurationError("custom import finder detected")
    spec = origin = None
    for loaded_name, loaded_module in tuple(sys.modules.items()):
        if not any(loaded_name == prefix or loaded_name.startswith(prefix + ".") for prefix in DENIED_IMPORT_PREFIXES):
            continue
        spec = getattr(loaded_module, "__spec__", None)
        origin = getattr(spec, "origin", None)
        if loaded_name in CPYTHON_BOOTSTRAP_BUILTINS and origin == "built-in":
            continue
        if isinstance(origin, str) and os.path.isabs(origin):
            normalized_origin = os.path.normcase(os.path.abspath(origin))
            stdlib_root = next((base for base in stdlib_roots if _inside(normalized_origin, base)), None)
            if stdlib_root is not None:
                origin = "<stdlib>/" + os.path.relpath(normalized_origin, stdlib_root)
            else:
                project_file = next((name for name, path in expected_files.items() if normalized_origin == path), None)
                origin = f"<project>/{project_file}" if project_file is not None else "<external-filesystem-origin-redacted>"
        else:
            origin = origin if origin in {"built-in", "frozen"} else "unavailable"
        raise RunnerConfigurationError(
            "preflight refusal phase=pre-guard rule=forbidden-preloaded-module "
            f"module={loaded_name} origin={origin}"
        )
    del loaded_name, loaded_module, spec, origin

    # Project files are served only by _ExactAllowlistFinder below. Do not put
    # the repository on sys.path: PathFinder would probe arbitrary repository
    # paths (including bytecode caches) before reaching the standard library.
    sys.path[:] = [
        entry for entry in sys.path
        if os.path.normcase(os.path.abspath(entry)) != root_string
    ]

    allowed_files = set(expected_files.values())
    for loaded_name, loaded_module in tuple(sys.modules.items()):
        module_file = getattr(loaded_module, "__file__", None)
        if module_file is not None and module_file not in {"built-in", "frozen"}:
            module_path = _path_string(module_file)
            if module_path not in allowed_files and not any(_inside(module_path or "", base) for base in stdlib_roots):
                raise RunnerConfigurationError(f"preloaded module is outside the import allowlist: {loaded_name}")
        else:
            spec = getattr(loaded_module, "__spec__", None)
            origin = getattr(spec, "origin", None)
            if origin not in {None, "built-in", "frozen"}:
                raise RunnerConfigurationError(f"preloaded module has an unverified origin: {loaded_name}")
    allowed_dirs = {
        os.path.normcase(os.path.abspath(os.path.join(root_string, relative.replace("/", os.sep))))
        for relative in ALLOWED_DIRS
    }
    allowed_dirs.update(stdlib_roots)
    allowed_metadata_paths = set(allowed_sys_path_entries)
    metadata_ancestors: set[str] = set()
    ancestor = Path(root_string)
    while True:
        metadata_ancestors.add(os.path.normcase(os.path.abspath(os.fspath(ancestor))))
        if ancestor.parent == ancestor:
            break
        ancestor = ancestor.parent
    probe_hits: set[str] = set()
    observed_imports: set[str] = set()
    guard_armed = [False]
    execution_phase = ["guard-self-check"]
    active_case: list[str | None] = [None]
    active_result: list[unittest.TestResult | None] = [None]
    first_violation: list[dict[str, str] | None] = [None]

    violation_rules = {
        "forbidden import": "imports-in-denied-capability-set",
        "import from non-allowlisted path": "import-origin-must-be-allowlisted",
        "filesystem write": "all-filesystem-writes-denied-for-f3",
        "filesystem read outside allowlist": "read-only-from-allowlisted-source-or-stdlib",
        "network/process/browser capability": "external-capabilities-denied",
        "directory enumeration outside allowlist": "directory-enumeration-must-be-allowlisted",
        "environment mutation": "environment-mutation-denied",
        "filesystem metadata access outside allowlist": "metadata-path-must-be-allowlisted",
        "environment read": "environment-reads-denied",
        "environment enumeration": "environment-enumeration-denied",
    }

    def safe_token(value: object) -> str:
        if not isinstance(value, str):
            return "unavailable"
        token = "".join(
            char if char.isascii() and (char.isalnum() or char in "._:-") else "_"
            for char in value
        )[:120]
        return token or "unavailable"

    safe_path_types = (str, bytes, type(Path()))

    def guard_path_string(path_value: object) -> str | None:
        # Audit hooks must not invoke a caller-controlled __fspath__ method.
        if type(path_value) not in safe_path_types:
            return None
        return _path_string(path_value)

    def safe_path_label(path_value: object) -> str:
        normalized = guard_path_string(path_value)
        if normalized is None:
            return "unavailable"
        for relative, absolute in expected_files.items():
            if normalized == absolute:
                return "<project>/" + relative.replace("\\", "/")
        if _inside(normalized, root_string):
            return "<repository>/" + os.path.relpath(normalized, root_string).replace("\\", "/")
        for base in stdlib_roots:
            if _inside(normalized, base):
                return "<stdlib>/" + os.path.relpath(normalized, base).replace("\\", "/")
        return "<external-path-redacted>"

    def emit_violation(record: dict[str, str]) -> None:
        fields = " ".join(f"{name}={value}" for name, value in record.items())
        try:
            sys.stderr.write("LEVEL E SECURITY VIOLATION " + fields + "\n")
            sys.stderr.flush()
        except BaseException:
            # Keep the fatal exception even if the diagnostic stream is broken.
            pass

    def reject(category: str, *, operation: str = "unknown", path_value: object = None) -> None:
        if not guard_armed[0]:
            probe_hits.add(category)
            raise LevelEGuardViolation(f"LEVEL E blocked {category}")

        if first_violation[0] is None:
            first_violation[0] = {
                "category": safe_token(category),
                "operation": safe_token(operation),
                "path": safe_path_label(path_value),
                "rule": safe_token(violation_rules.get(category, "deny-by-default")),
                "phase": safe_token(execution_phase[0]),
                "case": safe_token(active_case[0] or "none"),
            }
            emit_violation(first_violation[0])
        result = active_result[0]
        if result is not None:
            result.stop()
        raise LevelESecurityViolation(category)

    def is_allowed_read(path_value: object) -> bool:
        path = guard_path_string(path_value)
        if path is None:
            return False
        if path in allowed_files:
            return True
        return any(_inside(path, base) for base in stdlib_roots)

    def is_allowed_metadata_path(path_value: object) -> bool:
        path = guard_path_string(path_value)
        if path is None:
            return False
        if path in allowed_files or path in allowed_dirs or path in allowed_metadata_paths or path in metadata_ancestors:
            return True
        if any(_inside(path, base) for base in stdlib_roots):
            return True
        # Import machinery may query the expected cache name. Caches are prechecked absent.
        parent = os.path.normcase(os.path.dirname(path))
        basename = os.path.basename(path)
        return parent.endswith(os.path.normcase(os.sep + "__pycache__")) and basename.endswith(".pyc") and _inside(parent, root_string)

    def audit_guard(event: str, args: tuple[object, ...]) -> None:
        if event == "import":
            name = args[0] if args else ""
            filename = args[1] if len(args) > 1 else None
            if isinstance(name, str):
                observed_imports.add(name)
            if isinstance(name, str) and any(name == prefix or name.startswith(prefix + ".") for prefix in DENIED_IMPORT_PREFIXES):
                reject("forbidden import", operation=f"import:{name}", path_value=filename)
            if filename is not None and not is_allowed_read(filename):
                reject("import from non-allowlisted path", operation=f"import:{name}", path_value=filename)
            return
        if event == "open":
            path_value = args[0] if args else None
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            if (isinstance(mode, str) and any(char in mode for char in "wax+")) or flags & write_mask:
                reject("filesystem write", operation="open:write", path_value=path_value)
            if not is_allowed_read(path_value):
                reject("filesystem read outside allowlist", operation="open:read", path_value=path_value)
            return
        if event.startswith(DENIED_AUDIT_PREFIXES) or event in DENIED_AUDIT_EVENTS:
            reject("network/process/browser capability", operation=event)
        if event in {"os.listdir", "os.scandir"}:
            path_value = args[0] if args else None
            path = guard_path_string(path_value)
            if path not in allowed_dirs and not any(_inside(path or "", base) for base in stdlib_roots):
                reject("directory enumeration outside allowlist", operation=event, path_value=path_value)
        if event in {"os.putenv", "os.unsetenv"}:
            reject("environment mutation", operation=event)

    try:
        sys.addaudithook(audit_guard)
    except BaseException as exc:
        raise RunnerConfigurationError("could not install LEVEL E audit guard") from exc

    # Do not leave CPython's bootstrap capability modules available through
    # sys.modules. The audit hook and source import check continue to reject
    # attempts to load them after this point.
    module = None
    for module_name in CPYTHON_BOOTSTRAP_BUILTINS:
        module = sys.modules.get(module_name)
        if module is not None:
            origin = getattr(getattr(module, "__spec__", None), "origin", None)
            if origin != "built-in":
                raise RunnerConfigurationError(
                    "preflight refusal phase=guard-setup rule=bootstrap-origin-mismatch "
                    f"module={module_name} origin={origin if origin in {'frozen', 'built-in'} else 'unavailable'}"
                )
            sys.modules.pop(module_name, None)
    del module

    # Verify that audit dispatch rejects representative operations without invoking them.
    probes = (
        ("socket.connect", ("synthetic", ("127.0.0.1", 0)), "network/process/browser capability"),
        ("socket.getaddrinfo", ("synthetic.invalid", 0), "network/process/browser capability"),
        ("subprocess.Popen", ("synthetic",), "network/process/browser capability"),
        ("os.startfile", ("synthetic",), "network/process/browser capability"),
        ("open", (os.path.join(root_string, "not-allowlisted.txt"), "r", 0), "filesystem read outside allowlist"),
        ("open", (os.path.join(root_string, "not-allowlisted.txt"), "w", 0), "filesystem write"),
        ("os.putenv", ("LEVEL_E_PROBE", "synthetic"), "environment mutation"),
    )
    for event_name, event_args, category in probes:
        try:
            sys.audit(event_name, *event_args)
        except LevelEGuardViolation:
            if category not in probe_hits:
                raise RunnerConfigurationError("audit guard self-check did not record expected control")
        else:
            raise RunnerConfigurationError("audit guard self-check failed open")

    # Python APIs without universal audit events are wrapped as additional tripwires.
    def guard_os_path_function(name: str):
        original = getattr(os, name)

        def guarded(path_value, *args, **kwargs):
            if not is_allowed_metadata_path(path_value):
                reject("filesystem metadata access outside allowlist", operation=f"os.{name}", path_value=path_value)
            return original(path_value, *args, **kwargs)

        return guarded

    try:
        for function_name in ("stat", "lstat", "scandir", "listdir", "access"):
            if hasattr(os, function_name):
                setattr(os, function_name, guard_os_path_function(function_name))
        def denied_getenv(key, default=None):
            reject("environment read", operation="os.getenv")

        os.getenv = denied_getenv
        if hasattr(os, "getenvb"):
            os.getenvb = denied_getenv
        os.environ = _DenyEnvironment(reject)
        if hasattr(os, "environb"):
            os.environb = _DenyEnvironment(reject)
    except BaseException as exc:
        raise RunnerConfigurationError("could not install filesystem/environment tripwires") from exc

    def require_api_rejection(label: str, operation, category: str) -> None:
        try:
            operation()
        except LevelEGuardViolation:
            if category not in probe_hits:
                raise RunnerConfigurationError(f"{label} self-check did not record its guard")
        else:
            raise RunnerConfigurationError(f"{label} self-check failed open")

    forbidden_path = os.path.join(root_string, "not-allowlisted.txt")
    for function_name in ("stat", "lstat", "scandir", "listdir", "access"):
        if hasattr(os, function_name):
            function = getattr(os, function_name)
            if function_name == "access":
                operation = lambda function=function: function(forbidden_path, os.F_OK)
            else:
                operation = lambda function=function: function(forbidden_path)
            require_api_rejection(f"os.{function_name}", operation, "filesystem metadata access outside allowlist")
    require_api_rejection("os.getenv", lambda: os.getenv("LEVEL_E_PROBE"), "environment read")
    require_api_rejection("os.environ", lambda: os.environ.get("LEVEL_E_PROBE"), "environment read")
    if hasattr(os, "environb"):
        require_api_rejection("os.environb", lambda: os.environb.get(b"LEVEL_E_PROBE"), "environment read")

    # A final pre-import check catches caches or path replacement after initial validation.
    for relative, expected in expected_files.items():
        current = _canonical_existing(Path(expected), expect_directory=False)
        if current != expected or not _inside(current, root_string):
            raise RunnerConfigurationError(f"allowlisted source changed before import: {relative}")

    test_file = expected_files["tests/experimental_m2/test_f3_mock_browser.py"]
    digest_before = {
        relative: hashlib.sha256(Path(absolute).read_bytes()).hexdigest()
        for relative, absolute in expected_files.items()
    }
    execution_phase[0] = "test-module-import"
    guard_armed[0] = True
    test_module = None
    try:
        # PathFinder/SourceFileLoader probes __pycache__ even with -B. Use one
        # runner-owned finder bound to the exact prevalidated source map instead.
        # It never searches directories and never reads or writes bytecode caches.
        exact_finder = _ExactAllowlistFinder(expected_files)
        if any(isinstance(finder, _ExactAllowlistFinder) for finder in sys.meta_path):
            raise RunnerConfigurationError("duplicate runner-owned source finder detected")
        sys.meta_path.insert(0, exact_finder)
        loader = _ExactSourceLoader(test_file, is_package=False)
        spec = importlib.machinery.ModuleSpec(ALLOWED_TEST_MODULE, loader, origin=test_file)
        spec.has_location = True
        test_module = importlib.util.module_from_spec(spec)
        sys.modules[ALLOWED_TEST_MODULE] = test_module
        loader.exec_module(test_module)
        loaded_path = _path_string(getattr(test_module, "__file__", None))
        if loaded_path != test_file:
            raise RunnerConfigurationError("loaded test module path differs from the validated allowlist")

        case_type = getattr(test_module, "F3MockBrowserTests", None)
        if not isinstance(case_type, type) or not issubclass(case_type, unittest.TestCase):
            raise RunnerConfigurationError("allowlisted test case class is missing or invalid")
        actual_test_methods = {name for name in vars(case_type) if name.startswith("test_")}
        if actual_test_methods != set(ALLOWED_TEST_CASES):
            raise RunnerConfigurationError("test methods differ from the explicit 14-case allowlist")

        suite = unittest.TestSuite(case_type(name) for name in ALLOWED_TEST_CASES)
        class ImmediateAbortResult(unittest.TextTestResult):
            def startTest(self, test):
                active_case[0] = test.id()
                execution_phase[0] = "test-case"
                active_result[0] = self
                super().startTest(test)

            def stopTest(self, test):
                super().stopTest(test)
                active_case[0] = None

        execution_phase[0] = "test-suite"
        result = unittest.TextTestRunner(verbosity=2, resultclass=ImmediateAbortResult).run(suite)
    except LevelESecurityViolation:
        # The hook already emitted the sanitized first-violation record. This
        # is not a normal Exception, so unittest must re-raise it.
        return 1
    finally:
        # Do not retain a test module in a caller's process after its exact suite.
        sys.modules.pop(ALLOWED_TEST_MODULE, None)

    if first_violation[0] is not None:
        # Also fail if test code explicitly swallows BaseException; result.stop()
        # prevents the suite from starting any subsequent case.
        return 1

    execution_phase[0] = "post-suite-source-integrity"
    digest_after = {
        relative: hashlib.sha256(Path(absolute).read_bytes()).hexdigest()
        for relative, absolute in expected_files.items()
    }
    if digest_before != digest_after:
        raise RunnerConfigurationError("allowlisted source changed while the suite was running")
    print(f"LEVEL E allowlisted tests: {len(ALLOWED_TEST_CASES)}; Python filesystem writes: guarded; M1/operational paths: blocked by Python path guard")
    print("LEVEL E allowlisted source files:", ", ".join(ALLOWED_SOURCE_FILES))
    print("LEVEL E observed imports:", ", ".join(sorted(observed_imports)))
    print("LEVEL E is not OS isolation and does not satisfy LEVEL H.")
    return 0 if result.wasSuccessful() else 1


class _DenyEnvironment:
    """Mapping facade that makes environment reads/writes visible and fail closed."""

    def __init__(self, reject_operation):
        self._reject = reject_operation

    def __getitem__(self, key):
        self._reject("environment read", operation="environ.__getitem__")

    def __setitem__(self, key, value):
        self._reject("environment mutation", operation="environ.__setitem__")

    def __delitem__(self, key):
        self._reject("environment mutation", operation="environ.__delitem__")

    def __iter__(self):
        self._reject("environment enumeration", operation="environ.__iter__")

    def __len__(self):
        self._reject("environment enumeration", operation="environ.__len__")

    def get(self, key, default=None):
        self._reject("environment read", operation="environ.get")

    def copy(self):
        self._reject("environment enumeration", operation="environ.copy")


def main() -> int:
    try:
        return _main()
    except LevelESecurityViolation:
        # The first violation was already emitted in sanitized form by reject().
        return 1
    except (RunnerConfigurationError, LevelEGuardViolation, OSError, ValueError) as exc:
        print(f"LEVEL E REFUSED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
