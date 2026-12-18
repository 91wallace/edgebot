"""
candidate_profile.py

Candidate Profile & Screening Knowledge Engine for Edgebot M1.
Part of Edgebot Autonomous Job Application System (Milestone M1).

Responsibilities:
1. Canonical Pydantic v2 data model (CandidateProfile) with strict typing,
   domain validations, and formatting helpers.
2. Robust file ingestion (load_candidate_profile) validating downloads/curriculo_texto.txt
   and downloads/curriculo.pdf (magic bytes %PDF-, strict size <= 500KB).
3. Deterministic screening questions resolution engine (get_screening_answer) with
   priority disambiguation, unicode normalization, and fallback handling.
4. Deterministic skill rating matrix (get_technology_rating) with alias resolution,
   case-insensitivity, and invariant 1 <= rating <= 10.
"""

from __future__ import annotations

import ctypes
import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Dict, Mapping, Optional, Sequence, Union, get_args, get_origin
from urllib.parse import urlparse
from contextlib import contextmanager
from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    StringConstraints,
    field_validator,
    model_validator,
)
from pypdf import PdfReader
from pypdf.errors import PdfReadError

# ==============================================================================
# Platform Limits & Constraints
# ==============================================================================

MAX_PDF_SIZE_BYTES = 500 * 1024  # 500 KB = 512,000 bytes
MIN_PDF_HEADER_BYTES = b"%PDF-"

BRAZILIAN_UFS = {
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA",
    "MT", "MS", "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN",
    "RS", "RO", "RR", "SC", "SP", "SE", "TO"
}


def _is_unicode_content_base(character: str, *, path: bool = False) -> bool:
    """Return whether one code point can contribute semantic content.

    This is a conservative content check, not a renderer. Unicode categories
    alone are insufficient: some characters classified as letters or symbols
    are explicitly fillers/blanks. Unicode names let us recognize these
    semantic families without enumerating individual code points. The input is
    never normalized or rewritten.
    """
    category = unicodedata.category(character)
    if category[0] in {"C", "M", "Z"}:
        return False
    name = unicodedata.name(character, "")
    name_words = set(name.split())
    if ("FILLER" in name_words or "BLANK" in name_words
            or {"FILL", "SPACE"}.issubset(name_words)):
        return False
    if category[0] in {"L", "N", "S"}:
        return True
    # Path syntax may include punctuation, but punctuation alone is not human
    # text and therefore cannot make a prompt or answer meaningful.
    return path and category[0] == "P"


def _has_visible_text_content(value: str) -> bool:
    """Check for significant human text, without normalization or rewriting.

    Letters, numbers and visible symbols contribute to generic content checks.
    More specific contracts should use _has_human_language_content when a
    prompt or human answer needs language-bearing content.
    """
    return isinstance(value, str) and any(
        _is_unicode_content_base(character) for character in value
    )


def _has_pre_h14_label_content(value: str) -> bool:
    """Reproduce the exact v3 label-content predicate used before H14.

    This is solely a storage compatibility test. It must not decide whether a
    persisted label is safe to show to a user.
    """
    if not isinstance(value, str):
        return False
    for character in value:
        category = unicodedata.category(character)
        name = unicodedata.name(character, "")
        if category[0] in {"L", "N", "S"} and "FILLER" not in name and "BLANK" not in name:
            return True
    return False


def _has_identifier_content(value: str) -> bool:
    """Check technical identifiers without treating symbols as identity data."""
    return isinstance(value, str) and any(
        _is_unicode_content_base(character) and unicodedata.category(character)[0] in {"L", "N"}
        for character in value
    )


def _has_human_language_content(value: str) -> bool:
    """Require at least one meaningful Unicode letter/number, not emoji alone."""
    return _has_identifier_content(value)


HUMAN_TEXT_FIELDS = frozenset({
    "first_name", "last_name", "full_name", "city", "country",
    "work_model_preference", "education_degree", "education_institution",
    "education_status", "bio_summary_pt", "bio_summary_en",
    "gender", "cnh", "marital_status", "experience_company",
    "experience_role", "experience_period", "experience_start",
    "experience_end", "experience_description",
})


def _has_path_content(value: str) -> bool:
    """Check that a path has a meaningful code point; preserve its spelling."""
    return isinstance(value, str) and any(
        _is_unicode_content_base(character, path=True) for character in value
    )

MONTH_NAME_TO_DIGIT = {
    "jan": "01", "fev": "02", "mar": "03", "abr": "04",
    "mai": "05", "jun": "06", "jul": "07", "ago": "08",
    "set": "09", "out": "10", "nov": "11", "dez": "12",
    "sep": "09", "oct": "10", "dec": "12"
}


# ==============================================================================
# Custom Exceptions Hierarchy
# ==============================================================================

class CandidateProfileError(Exception):
    """Base exception for candidate_profile module."""
    pass


class ProfileFileNotFoundError(CandidateProfileError, FileNotFoundError):
    """Raised when resume text or PDF file is not found."""
    pass


class CorruptedFileError(CandidateProfileError, ValueError):
    """Raised when file is 0 bytes, exceeds size constraints, or has invalid header/content."""
    pass


class ProfileValidationError(CandidateProfileError, ValueError):
    """Raised when CandidateProfile validation fails."""
    pass


class ProfileStoreStateError(ProfileValidationError):
    """Structured fail-closed error for malformed authoritative profile state."""

    def __init__(self, code: str = "invalid_v3_state"):
        self.code = code
        super().__init__("Local completion data is inconsistent")


class ProfileCompletionContextError(ProfileValidationError):
    """Raised when a pending request is stale or belongs to another context."""

    def __init__(self, code: str):
        self.code = code
        super().__init__("Profile completion request is invalid for this source context")


class ProfileStoreBusyError(CandidateProfileError, TimeoutError):
    """Raised when the local profile store lock cannot be acquired in time."""

    def __init__(self):
        super().__init__("Local profile store is busy; retry the operation")


class _CandidateAssociationRequired(Exception):
    """Raised internally when a source revision lacks a verified candidate link."""

    def __init__(self, candidate_ids: Sequence[str]):
        self.candidate_ids = tuple(sorted(set(candidate_ids)))


@dataclass(frozen=True)
class ProfileFieldRequest:
    field: str
    label: str
    reason: str


@dataclass(frozen=True)
class ProfileCompletionRequest:
    request_id: str
    status: str
    fields: Sequence[ProfileFieldRequest]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "fields": [
                {"field": item.field, "label": item.label, "reason": item.reason}
                for item in self.fields
            ],
        }


@dataclass(frozen=True)
class CandidateIntake:
    """Opaque operation identity paired with its stable candidate UUID."""

    intake_id: str
    candidate_id: str


class ProfileCompletionRequired(ProfileValidationError):
    """Non-blocking signal that user-supplied profile fields are required."""

    def __init__(self, request: ProfileCompletionRequest, intake_id: Optional[str] = None):
        self.request = request
        self.intake_id = intake_id
        names = ", ".join(field.field for field in request.fields)
        super().__init__(f"Profile completion required for fields: {names}")


class ProfileCompletionValidationError(ProfileValidationError):
    """One or more user-supplied values failed validation; values are not included."""

    def __init__(self, errors: Mapping[str, str]):
        self.errors = dict(errors)
        detail = "; ".join(f"{field}: {message}" for field, message in self.errors.items())
        super().__init__(detail)


class ProfileCompletionCancelled(ProfileValidationError):
    """Interactive completion was cancelled; the pending request remains resumable."""

    def __init__(self, request_id: str):
        self.request_id = request_id
        super().__init__("Profile completion was cancelled; pending request is resumable")


class ProtectedFileError(CandidateProfileError, PermissionError):
    """PDF is encrypted and requires a password that this flow does not request."""


class PdfTextExtractionError(CandidateProfileError, ValueError):
    """PDF is structurally readable but contains no extractable text layer."""


@dataclass(repr=False)
class CandidateProfilePartial:
    """PII-bearing in-memory extraction draft; repr intentionally omits values."""

    data: Dict[str, Any]
    missing_fields: Sequence[str]
    ambiguous_fields: Sequence[str]
    source_txt_path: str
    source_pdf_path: str
    source_fingerprint: str

    def __repr__(self) -> str:
        return (
            "CandidateProfilePartial("
            f"present_fields={sorted(self.data)}, missing_fields={list(self.missing_fields)}, "
            f"ambiguous_fields={list(self.ambiguous_fields)})"
        )


# ==============================================================================
# Default Data Factories
# ==============================================================================

def get_default_screening_dict() -> Dict[str, str]:
    """Return no candidate-specific answers unless they were explicitly supplied."""
    return {}


def get_default_skill_ratings() -> Dict[str, int]:
    """Return no candidate proficiency claims unless explicitly provided."""
    return {}


# Canonical technology alias mapping
TECH_ALIASES: Dict[str, str] = {
    "c": "c",
    "r": "r",
    "ux": "ux",
    "js": "javascript",
    "java script": "javascript",
    "ts": "typescript",
    "node": "node.js",
    "nodejs": "node.js",
    "node js": "node.js",
    "node.js": "node.js",
    "react": "react",
    "reactjs": "react",
    "react.js": "react",
    "react js": "react",
    "html": "html5",
    "html5": "html5",
    "css": "css3",
    "css3": "css3",
    "bootstrap": "bootstrap",
    "git": "git",
    "github": "github",
    "rest": "rest api",
    "rest api": "rest api",
    "apis rest": "rest api",
    "api rest": "rest api",
    "restful": "rest api",
    "python": "python",
    "python3": "python",
    "mysql": "mysql",
    "sql": "sql",
    "postgres": "postgresql",
    "postgresql": "postgresql",
    "gcp": "gcp",
    "google cloud": "gcp",
    "google cloud platform": "gcp",
    "aws": "aws",
    "amazon web services": "aws",
    "ec2": "ec2",
    "linux": "linux",
    "docker": "docker",
    "express": "express",
    "expressjs": "express",
    "express.js": "express",
    "ai": "ai",
    "ia": "ai",
    "mcp": "mcp",
    "model context protocol": "mcp",
    "autonomous agents": "agentes autonomos",
    "agentes autonomos": "agentes autonomos",
    "angular": "angular",
    "angularjs": "angular",
    "vue": "vue",
    "vuejs": "vue",
    "vue.js": "vue",
    "java": "java",
    "spring": "spring",
    "spring boot": "spring boot",
    "springboot": "spring boot",
    "c#": "c#",
    "csharp": "c#",
    ".net": ".net",
    "dotnet": ".net",
    "php": "php",
    "laravel": "laravel",
    "go": "golang",
    "golang": "golang",
    "ruby": "ruby",
    "rails": "rails",
    "ruby on rails": "ruby on rails",
    "rust": "rust",
    "swift": "swift",
    "kotlin": "kotlin",
    "flutter": "flutter",
    "cobol": "cobol",
}


# ==============================================================================
# Canonical Pydantic v2 CandidateProfile Model
# ==============================================================================

class CandidateProfile(BaseModel):
    """
    Canonical complete profile. Personal/contact fields have no fixed defaults.
    """
    model_config = ConfigDict(
        extra="ignore",
        validate_assignment=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )

    first_name: str
    last_name: str
    full_name: str
    birth_date: str
    email_primary: str
    email_google: str
    phone_formatted: str
    phone_digits: str
    linkedin_url: str
    github_url: str
    city: str
    state: str
    cep: str
    country: str
    work_model_preference: str
    education_degree: str
    education_institution: str
    education_status: str
    education_end_date: str
    bio_summary_pt: str
    bio_summary_en: str
    resume_pdf_path: Annotated[str, StringConstraints(strip_whitespace=False)]
    screening_defaults: Dict[str, str]
    skill_ratings: Dict[str, int]

    # Optional metadata retained for compatibility; these are not completion prompts.
    birth_date_iso: Optional[str] = None
    phone_ddd: Optional[str] = None
    phone_number_only: Optional[str] = None
    cep_digits: Optional[str] = None
    country_code: Optional[str] = None
    education_start_date: Optional[str] = None
    gender: Optional[str] = None
    gender_code: Optional[str] = None
    pcd: Optional[bool] = None
    cnh: Optional[str] = None
    marital_status: Optional[str] = None
    experience_company: Optional[str] = None
    experience_role: Optional[str] = None
    experience_period: Optional[str] = None
    experience_start: Optional[str] = None
    experience_end: Optional[str] = None
    experience_description: Optional[str] = None

    @field_validator("email_primary", "email_google")
    @classmethod
    def validate_emails(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("E-mail obrigatório deve ser texto não vazio")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v):
            raise ValueError("Formato de e-mail inválido")
        local, domain = v.rsplit("@", 1)
        if not _has_identifier_content(local) or not _has_identifier_content(domain):
            raise ValueError("E-mail deve conter identificador e domínio significativos")
        return v

    @field_validator("phone_digits")
    @classmethod
    def validate_phone_digits(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("Telefone obrigatório deve ser texto não vazio")
        clean = re.sub(r"\D", "", v)
        if len(clean) not in (10, 11):
            raise ValueError("Telefone deve conter DDD e 8 ou 9 dígitos")
        return clean

    @field_validator("phone_formatted")
    @classmethod
    def validate_phone_formatted(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("Telefone formatado obrigatório deve ser texto não vazio")
        clean = re.sub(r"\D", "", v)
        if len(clean) not in (10, 11):
            raise ValueError("Telefone formatado deve conter DDD e 8 ou 9 dígitos")
        return v

    @field_validator("birth_date")
    @classmethod
    def validate_birth_date(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("Data de nascimento obrigatória")
        value = v.strip()
        try:
            parsed = date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else datetime.strptime(value, "%d/%m/%Y").date()
        except ValueError as exc:
            raise ValueError("Data de nascimento inválida; use DD/MM/AAAA ou AAAA-MM-DD") from exc
        return parsed.strftime("%d/%m/%Y")

    @field_validator("education_end_date")
    @classmethod
    def validate_education_end_date(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("Data de conclusão obrigatória")
        value = v.strip()
        if re.fullmatch(r"\d{2}/\d{4}", value):
            month, year = map(int, value.split("/"))
            if 1 <= month <= 12 and year > 0:
                return value
        elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
            try:
                datetime.strptime(value, "%d/%m/%Y")
                return value
            except ValueError:
                pass
        raise ValueError("Data de conclusão inválida; use MM/AAAA ou DD/MM/AAAA")

    @field_validator("cep")
    @classmethod
    def validate_cep(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("CEP obrigatório")
        digits = re.sub(r"\D", "", v)
        if len(digits) != 8:
            raise ValueError("CEP deve conter oito dígitos")
        return f"{digits[:5]}-{digits[5:]}"

    @field_validator("state")
    @classmethod
    def validate_state(cls, v: Any) -> str:
        if not isinstance(v, str) or not _has_visible_text_content(v):
            raise ValueError("UF deve ser texto")
        state = v.strip().upper()
        if state not in BRAZILIAN_UFS:
            raise ValueError("UF inválida; informe uma das 27 UFs brasileiras")
        return state

    @field_validator("linkedin_url", "github_url")
    @classmethod
    def validate_profile_urls(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_visible_text_content(v):
            raise ValueError("URL obrigatória")
        parsed = urlparse(v.strip())
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or not _has_identifier_content(parsed.hostname or "")):
            raise ValueError("URL deve usar HTTP ou HTTPS e conter host")
        return v.strip()

    @field_validator(
        "first_name", "last_name", "full_name", "city", "country",
        "work_model_preference", "education_degree", "education_institution",
        "education_status", "bio_summary_pt", "bio_summary_en",
    )
    @classmethod
    def validate_required_text(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip() or not _has_human_language_content(v):
            raise ValueError("Campo obrigatório deve ser texto não vazio")
        return v.strip()

    @field_validator("resume_pdf_path")
    @classmethod
    def validate_resume_pdf_path(cls, v: Any) -> str:
        if not isinstance(v, str) or not _has_path_content(v):
            raise ValueError("Caminho do currículo deve conter um componente significativo")
        return v

    @field_validator("skill_ratings")
    @classmethod
    def validate_skill_ratings(cls, v: Any) -> Dict[str, int]:
        if not isinstance(v, dict):
            raise ValueError("skill_ratings deve ser um dicionário")
        for tech, rating in v.items():
            if (not isinstance(tech, str) or not tech.strip()
                    or not _has_identifier_content(tech)
                    or isinstance(rating, bool) or not isinstance(rating, int)
                    or rating < 1 or rating > 10):
                raise ValueError("Cada rating deve ter uma tecnologia e um inteiro entre 1 e 10")
        return v

    @field_validator("screening_defaults")
    @classmethod
    def validate_screening_defaults(cls, v: Any) -> Dict[str, str]:
        if (not isinstance(v, dict)
                or any(not isinstance(k, str) or not _has_identifier_content(k)
                       or not isinstance(value, str)
                       or (value != "" and not _has_human_language_content(value))
                       for k, value in v.items())):
            raise ValueError("screening_defaults deve mapear texto para texto")
        for key, value in v.items():
            if _is_legal_screening_key(key) and value:
                classification = _classify_legal_response(value, key)
                if classification in {"insufficient", "invalid", "contradictory"}:
                    raise ValueError("resposta legal exige declaração explícita e não contraditória")
        return v

    @model_validator(mode="after")
    def sync_derived_fields(self) -> "CandidateProfile":
        clean_phone = re.sub(r"\D", "", self.phone_digits)
        formatted_digits = re.sub(r"\D", "", self.phone_formatted)
        if clean_phone != formatted_digits:
            raise ValueError("Telefone formatado e dígitos precisam representar o mesmo número")
        _normalize_phone(clean_phone)
        if len(clean_phone) in (10, 11):
            object.__setattr__(self, "phone_ddd", clean_phone[:2])
            object.__setattr__(self, "phone_number_only", clean_phone[2:])
        clean_cep = re.sub(r"\D", "", self.cep)
        if len(clean_cep) == 8:
            object.__setattr__(self, "cep_digits", clean_cep)
        parsed_birth_date = datetime.strptime(self.birth_date, "%d/%m/%Y").date()
        object.__setattr__(self, "birth_date_iso", parsed_birth_date.isoformat())
        full_name_parts = {part.casefold() for part in self.full_name.split()}
        if self.first_name.casefold() not in full_name_parts or self.last_name.casefold() not in full_name_parts:
            raise ValueError("Nome completo deve conter o primeiro nome e o sobrenome informados")
        if self.country.strip().casefold() in {"brasil", "brazil"}:
            object.__setattr__(self, "country_code", "BR")
        return self


# ==============================================================================
# File Ingestion & Verification Engine
# ==============================================================================

_CACHED_PROFILE: Optional[CandidateProfile] = None
_CACHED_PROFILE_KEY: Optional[tuple[Any, ...]] = None


def clear_cache() -> None:
    """Limpa o cache singleton do perfil em memória."""
    global _CACHED_PROFILE, _CACHED_PROFILE_KEY
    _CACHED_PROFILE = None
    _CACHED_PROFILE_KEY = None


def _resolve_existing_path(path: str) -> str:
    """Resolve caminho para arquivo existente relativo a cwd ou ao diretório do módulo."""
    if os.path.isabs(path):
        return path
    if os.path.exists(path):
        return os.path.abspath(path)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(base_dir, path)
    if os.path.exists(candidate):
        return candidate
    return os.path.abspath(path)


def _default_completion_dir() -> Path:
    override = os.environ.get("EDGEBOT_PROFILE_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA")
        if root:
            return Path(root) / "Edgebot" / "ProfileCompletion"
    root = os.environ.get("XDG_DATA_HOME")
    return (Path(root) if root else Path.home() / ".local" / "share") / "edgebot" / "profile-completion"


def _protect_local_data(payload: bytes) -> bytes:
    """Encrypt on Windows with per-user DPAPI; otherwise rely on 0600 file ACLs."""
    if os.name != "nt":
        return b"EDGEBOT-USERONLY-1\n" + payload

    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DataBlob), wintypes.LPCWSTR, ctypes.POINTER(DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source_buffer = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
    source = DataBlob(len(payload), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(source), None, None, None, None, wintypes.DWORD(0x1), ctypes.byref(target)
    ):
        raise OSError(ctypes.get_last_error(), "Windows DPAPI encryption failed")
    try:
        protected = ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))
    return b"EDGEBOT-DPAPI-1\n" + protected


def _unprotect_local_data(payload: bytes) -> bytes:
    if payload.startswith(b"EDGEBOT-USERONLY-1\n"):
        return payload.split(b"\n", 1)[1]
    if not payload.startswith(b"EDGEBOT-DPAPI-1\n") or os.name != "nt":
        raise ProfileValidationError("Local completion data cannot be decrypted in this user context")

    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    protected = payload.split(b"\n", 1)[1]
    source_buffer = (ctypes.c_ubyte * len(protected)).from_buffer_copy(protected)
    source = DataBlob(len(protected), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, wintypes.DWORD(0x1), ctypes.byref(target)
    ):
        raise OSError(ctypes.get_last_error(), "Windows DPAPI decryption failed")
    try:
        cleartext = ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))
    return cleartext


_STORE_LOCKS: Dict[str, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCK_LOCAL = threading.local()
_STORE_SCHEMA_VERSION = 3
_REQUEST_TERMINAL_STATES = {"completed", "cancelled", "expired", "invalidated"}
_REQUEST_TRANSITIONS = {
    "created": {"awaiting_user", "invalidated", "cancelled"},
    "awaiting_user": {"resumed", "completed", "cancelled", "expired", "invalidated"},
    "resumed": {"awaiting_user", "completed", "cancelled", "expired", "invalidated"},
    "completed": set(),
    "cancelled": set(),
    "expired": set(),
    "invalidated": set(),
}

_REQUEST_REQUIRED_KEYS = {
    "request_id", "status", "profile_identity", "source_fingerprint",
    "source_context", "txt_path", "pdf_path", "fields", "validated_answers",
    "sequence", "state_history",
}
_REQUEST_OPTIONAL_KEYS = {
    "intake_id", "confirmed_fields", "ignored_fields", "request_kind",
    "candidate_choices", "associated_candidate_id", "terminal_reason",
}
_REQUEST_FIELD_REASONS = {
    "missing", "ambiguous", "conflict", "identity_association",
    "multiple_conflicting_values", "conflicting_name_fields", "invalid_phone_format",
    "invalid_date_format_or_value", "invalid_cep_format", "invalid_brazilian_uf",
    "invalid_email_format", "invalid_value_requires_correction",
}


def _validate_request_state_history(
    status: Any, history: Any, *, error_type: type[Exception], allow_legacy: bool = True
) -> None:
    """Validate a complete request history without repairing caller-supplied values."""
    def fail() -> None:
        raise error_type("invalid_request_history")

    if not isinstance(status, str) or status not in _REQUEST_TRANSITIONS:
        fail()
    if not isinstance(history, list) or not history or any(not isinstance(item, str) for item in history):
        fail()
    if history == ["legacy_imported", "invalidated"]:
        if not allow_legacy or status != "invalidated":
            fail()
        return
    if history[-1] != status or history[0] != "created":
        fail()
    if len(history) == 1:
        if status != "created":
            fail()
        return
    if any(
        current not in _REQUEST_TRANSITIONS.get(previous, set())
        for previous, current in zip(history, history[1:])
    ):
        fail()


def _validate_request_record_schema(
    request: Mapping[str, Any], *, error_type: type[Exception],
    allow_historical_labels: bool = False,
) -> None:
    """Validate the closed persisted request shape before write or exposure."""
    def fail() -> None:
        raise error_type("invalid_request_record")

    if not isinstance(request, Mapping):
        fail()
    keys = set(request)
    if (keys - (_REQUEST_REQUIRED_KEYS | _REQUEST_OPTIONAL_KEYS)
            or _REQUEST_REQUIRED_KEYS - keys):
        fail()
    status = request.get("status")
    history = request.get("state_history")
    legacy = history == ["legacy_imported", "invalidated"]
    _validate_request_state_history(status, history, error_type=error_type)
    sequence = request.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        fail()
    if "terminal_reason" in request:
        if not legacy or request.get("terminal_reason") != "legacy_state_unbound":
            fail()
    for name in ("request_id", "source_fingerprint", "source_context"):
        value = request.get(name)
        if not isinstance(value, str) or not value.strip() or not _has_identifier_content(value):
            fail()
    for name in ("txt_path", "pdf_path"):
        value = request.get(name)
        if (not isinstance(value, str)
                or (not legacy and (not value.strip() or not _has_path_content(value)))):
            fail()
    owner = request.get("profile_identity")
    if owner is not None and (
        not isinstance(owner, str) or not owner.strip() or not _has_identifier_content(owner)
    ):
        fail()
    answers = request.get("validated_answers")
    if (not isinstance(answers, dict)
            or any(not isinstance(name, str) for name in answers)):
        fail()
    request_kind = request.get("request_kind")
    if request_kind not in (None, "candidate_association"):
        fail()
    if request_kind != "candidate_association" and any(
        name in request for name in ("candidate_choices", "associated_candidate_id")
    ):
        fail()
    if request_kind == "candidate_association" and "candidate_choices" not in request:
        fail()

    fields = request.get("fields")
    if not isinstance(fields, list):
        fail()
    allowed_names = set(CandidateProfile.model_fields)
    if request_kind == "candidate_association":
        allowed_names.add("candidate_association")
        if (len(fields) != 1 or not isinstance(fields[0], Mapping)
                or fields[0].get("field") != "candidate_association"):
            fail()
    for item in fields:
        if not isinstance(item, Mapping) or set(item) != {"field", "label", "reason"}:
            fail()
        field_name = item.get("field")
        field_valid = (
            isinstance(field_name, str)
            and _has_identifier_content(field_name)
            and field_name in allowed_names
        )
        label = item.get("label")
        label_valid = (
            field_valid and isinstance(label, str)
            and _request_label_matches(field_name, label, request)
        )
        if (not label_valid and allow_historical_labels
                and isinstance(label, str) and label.strip()
                and _has_pre_h14_label_content(label)):
            # Earlier v3 writers allowed any non-empty visible label. This is
            # structural compatibility only; operational readers separately
            # require a current field label or a registered legacy template.
            label_valid = True
        if (not field_valid
                or not isinstance(label, str)
                or not label_valid
                or not isinstance(item.get("reason"), str) or not _has_identifier_content(item["reason"])
                or not label.strip()
                or item["reason"] not in _REQUEST_FIELD_REASONS
                or (item["field"] == "candidate_association"
                    and item["reason"] != "identity_association")
                or (item["field"] != "candidate_association"
                    and item["reason"] == "identity_association")):
            fail()
    if len({item["field"] for item in fields}) != len(fields):
        fail()

    if status == "awaiting_user":
        if not fields:
            fail()
        if request_kind == "candidate_association":
            if owner is not None or answers:
                fail()
        else:
            for item in fields:
                if item["reason"] == "missing":
                    if item["field"] not in REQUIRED_PROFILE_FIELDS:
                        fail()
                    if item["field"] in answers:
                        fail()

    for name in ("confirmed_fields", "ignored_fields"):
        if name not in request:
            continue
        values = request[name]
        if (not isinstance(values, list)
                or any(not isinstance(item, str) or item not in allowed_names for item in values)
                or len(values) != len(set(values))):
            fail()
    choices = request.get("candidate_choices")
    if choices is not None and (
        not isinstance(choices, list) or not choices
        or any(not isinstance(item, str) or not item.strip()
               or not _has_identifier_content(item) for item in choices)
        or len(choices) != len(set(choices))
    ):
        fail()
    associated = request.get("associated_candidate_id")
    if associated is not None and (
        not isinstance(associated, str) or not associated.strip()
        or not _has_identifier_content(associated)
    ):
        fail()
    intake_id = request.get("intake_id")
    if intake_id is not None and (
        not isinstance(intake_id, str) or not intake_id.strip()
        or not _has_identifier_content(intake_id)
    ):
        fail()


def _validate_request_actionability(
    request: Mapping[str, Any], answers: Mapping[str, Any], *, error_type: type[Exception]
) -> None:
    """A pending missing-field prompt must ask for an unresolved required value."""
    if request.get("status") != "awaiting_user" or request.get("request_kind") == "candidate_association":
        return

    def fail() -> None:
        raise error_type("request_field_not_actionable")

    resolved = dict(answers)
    if "full_name" not in resolved:
        first, last = resolved.get("first_name"), resolved.get("last_name")
        if isinstance(first, str) and first.strip() and isinstance(last, str) and last.strip():
            resolved["full_name"] = f"{first} {last}"
    if isinstance(resolved.get("full_name"), str):
        parts = resolved["full_name"].split()
        if len(parts) == 2:
            resolved.setdefault("first_name", parts[0])
            resolved.setdefault("last_name", parts[1])
    phone = resolved.get("phone_formatted") or resolved.get("phone_digits")
    if isinstance(phone, str):
        try:
            formatted, digits = _normalize_phone(phone)
        except ValueError:
            pass
        else:
            resolved.setdefault("phone_formatted", formatted)
            resolved.setdefault("phone_digits", digits)

    for item in request.get("fields", ()):
        if item["reason"] == "missing" and item["field"] in resolved:
            fail()
        if item["reason"] == "missing" and item["field"] in request.get("ignored_fields", ()):
            fail()


class ProfileCompletionStore:
    """Single-record encrypted store for M1 identity, answers and request state."""

    def __init__(self, root: Optional[Path] = None, lock_timeout: float = 5.0):
        self.root = Path(root) if root else _default_completion_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.root.chmod(0o700)
        self.answers_path = self.root / "answers.dat"
        # Kept as compatibility paths only. Schema v3 never reads them as authority.
        self.pending_path = self.root / "pending.dat"
        self.pending_requests_path = self.root / "pending-requests"
        self.lock_path = self.root / ".profile-store.lock"
        self.lock_timeout = max(0.0, float(lock_timeout))
        self._lock_key = str(self.root.resolve()).casefold() if os.name == "nt" else str(self.root.resolve())
        with _STORE_LOCKS_GUARD:
            self._thread_lock = _STORE_LOCKS.setdefault(self._lock_key, threading.RLock())

    @contextmanager
    def transaction(self):
        """Serialize and atomically commit the complete local state record."""
        acquired = self._thread_lock.acquire(timeout=self.lock_timeout)
        if not acquired:
            raise ProfileStoreBusyError()
        held = getattr(_STORE_LOCK_LOCAL, "held", None)
        if held is None:
            held = _STORE_LOCK_LOCAL.held = {}
        state = held.get(self._lock_key)
        outermost = state is None
        try:
            if outermost:
                lock_file = open(self.lock_path, "a+b")
                try:
                    if os.name != "nt":
                        os.chmod(self.lock_path, 0o600)
                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(b"\0")
                        lock_file.flush()
                    deadline = time.monotonic() + self.lock_timeout
                    while True:
                        try:
                            if os.name == "nt":
                                import msvcrt
                                lock_file.seek(0)
                                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                            else:
                                import fcntl
                                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except (OSError, BlockingIOError):
                            if time.monotonic() >= deadline:
                                raise ProfileStoreBusyError()
                            time.sleep(min(0.025, max(0.001, deadline - time.monotonic())))
                    working, migrated = self._load_state_from_disk()
                    state = {
                        "depth": 1, "lock_file": lock_file, "working": working,
                        "dirty": migrated,
                    }
                    held[self._lock_key] = state
                except Exception:
                    lock_file.close()
                    raise
            else:
                state["depth"] += 1
            try:
                yield
            except BaseException as exc:
                state["depth"] -= 1
                if outermost and isinstance(exc, ProfileCompletionRequired):
                    self._commit_state(state)
                raise
            else:
                state["depth"] -= 1
                if outermost:
                    self._commit_state(state)
            finally:
                if outermost:
                    current = held.pop(self._lock_key, None)
                    if current:
                        lock_file = current["lock_file"]
                    else:
                        lock_file = state["lock_file"]
                    try:
                        if os.name == "nt":
                            import msvcrt
                            lock_file.seek(0)
                            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_file.close()
        finally:
            self._thread_lock.release()

    def _load_state_from_disk(self) -> tuple[Dict[str, Any], bool]:
        raw = self._read_json(self.answers_path, None)
        if raw is not None and not isinstance(raw, dict):
            raise ProfileStoreStateError()
        if isinstance(raw, dict) and "version" in raw:
            version = raw.get("version")
            if (isinstance(version, bool) or not isinstance(version, int)
                    or version > _STORE_SCHEMA_VERSION):
                # Never reinterpret a future/unknown authoritative format as legacy data.
                raise ProfileStoreStateError("unsupported_store_version")
        if isinstance(raw, dict) and raw.get("version") == _STORE_SCHEMA_VERSION:
            # ADR-M1-05 permits only this additive compatibility default for
            # v3 stores created before intake support. Other missing fields are
            # malformed authoritative state and must not be silently repaired.
            migrated = False
            if "intakes" not in raw:
                raw["intakes"] = {}
                migrated = True
            for name in ("profiles", "decisions", "identity_bindings", "source_bindings",
                         "revision_bindings", "candidates", "intakes", "requests", "tombstones"):
                if not isinstance(raw.get(name), dict):
                    raise ProfileStoreStateError()
            if "legacy_quarantine" not in raw or "next_request_sequence" not in raw:
                raise ProfileStoreStateError()
            if self._migrate_revision_scoped_profiles(raw):
                migrated = True
            self._validate_v3_state(raw, allow_historical_labels=True)
            revisions_by_context: Dict[str, set[str]] = {}
            for candidate_id, candidate in raw["candidates"].items():
                if not isinstance(candidate, dict):
                    raise ProfileStoreStateError()
                source_context = candidate.get("source_context")
                source_fingerprint = candidate.get("source_fingerprint")
                if isinstance(source_context, str) and isinstance(source_fingerprint, str):
                    binding_key = self._revision_binding_key(source_context, source_fingerprint)
                    prior = raw["revision_bindings"].get(binding_key)
                    if prior and prior != candidate_id:
                        raise ProfileStoreStateError("invalid_candidate_revision_binding")
                    raw["revision_bindings"].setdefault(binding_key, candidate_id)
                    raw["identity_bindings"].setdefault(binding_key, candidate_id)
                    revisions_by_context.setdefault(source_context, set()).add(candidate_id)
            for source_context, candidate_ids in revisions_by_context.items():
                if len(candidate_ids) == 1:
                    raw["source_bindings"].setdefault(source_context, next(iter(candidate_ids)))
            for intake_id, intake in raw["intakes"].items():
                if (not isinstance(intake_id, str) or not intake_id
                        or not isinstance(intake, dict)
                        or not isinstance(intake.get("candidate_id"), str)
                        or intake.get("candidate_id") not in raw["candidates"]
                        or not isinstance(intake.get("source_context"), str)
                        or not isinstance(intake.get("resume_revision"), str)
                        or not isinstance(intake.get("txt_path"), str)
                        or not isinstance(intake.get("pdf_path"), str)):
                    raise ProfileStoreStateError()
            for request_id, request in raw["requests"].items():
                if (not isinstance(request_id, str) or not request_id
                        or not isinstance(request, dict) or request.get("request_id") != request_id):
                    raise ProfileStoreStateError()
                _validate_request_record_schema(
                    request, error_type=ProfileStoreStateError, allow_historical_labels=True
                )
                status = request.get("status")
                if not isinstance(status, str) or status not in _REQUEST_TRANSITIONS:
                    raise ProfileStoreStateError()
                history = request.get("state_history")
                if history is not None:
                    if (not isinstance(history, list) or not history
                            or any(not isinstance(item, str) for item in history)
                            or history[-1] != status):
                        raise ProfileStoreStateError()
                    legacy_invalidated = history == ["legacy_imported", "invalidated"] and status == "invalidated"
                    if not legacy_invalidated:
                        if history[0] not in _REQUEST_TRANSITIONS:
                            raise ProfileStoreStateError()
                        if any(
                            current not in _REQUEST_TRANSITIONS.get(previous, set())
                            for previous, current in zip(history, history[1:])
                        ):
                            raise ProfileStoreStateError()
                intake_id = request.get("intake_id")
                if intake_id is not None:
                    if not isinstance(intake_id, str):
                        raise ProfileStoreStateError()
                    intake = raw["intakes"].get(intake_id)
                    if (not isinstance(intake, dict)
                            or intake.get("candidate_id") != request.get("profile_identity")
                            or intake.get("source_context") != request.get("source_context")
                            or intake.get("resume_revision") != request.get("source_fingerprint")):
                        raise ProfileStoreStateError()
                if status in _REQUEST_TERMINAL_STATES:
                    tombstone = raw["tombstones"].get(request_id)
                    if tombstone is None:
                        raw["tombstones"][request_id] = status
                        migrated = True
                    elif tombstone != status:
                        raise ProfileStoreStateError()
                elif request_id in raw["tombstones"]:
                    raise ProfileStoreStateError()
            for request_id, status in raw["tombstones"].items():
                if not isinstance(status, str) or status not in _REQUEST_TERMINAL_STATES:
                    raise ProfileStoreStateError()
            self._validate_v3_state(raw, allow_historical_labels=True)
            return raw, migrated

        legacy_requests = []
        if self.pending_requests_path.exists():
            for path in self.pending_requests_path.glob("*.dat"):
                item = self._read_json(path, None)
                if isinstance(item, dict):
                    legacy_requests.append(item)
        legacy_pointer = self._read_json(self.pending_path, None)
        if isinstance(legacy_pointer, dict):
            legacy_requests.append(legacy_pointer)
        state = {
            "version": _STORE_SCHEMA_VERSION,
            "profiles": {},
            "decisions": {},
            "identity_bindings": {},
            "source_bindings": {},
            "revision_bindings": {},
            "candidates": {},
            "intakes": {},
            "requests": {},
            "tombstones": {},
            "legacy_quarantine": {
                "source_version": raw.get("version") if isinstance(raw, dict) else None,
                "profiles": dict(raw.get("profiles", {})) if isinstance(raw, dict) else {},
                "decisions": dict(raw.get("decisions", {})) if isinstance(raw, dict) else {},
                "requests": legacy_requests,
            },
            "next_request_sequence": 1,
        }
        for legacy in legacy_requests:
            request_id = legacy.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                continue
            request = {
                "request_id": request_id,
                "status": "invalidated",
                "profile_identity": None,
                "source_fingerprint": "legacy-unbound",
                "source_context": "legacy-unbound",
                "txt_path": "",
                "pdf_path": "",
                "fields": [],
                "validated_answers": {},
                "state_history": ["legacy_imported", "invalidated"],
                "terminal_reason": "legacy_state_unbound",
                "sequence": state["next_request_sequence"],
            }
            state["next_request_sequence"] += 1
            state["requests"][request_id] = request
            state["tombstones"][request_id] = "invalidated"
        had_legacy = raw is not None or bool(legacy_requests)
        self._validate_v3_state(state, allow_historical_labels=True)
        return state, had_legacy

    def _migrate_revision_scoped_profiles(self, state: Dict[str, Any]) -> bool:
        """Conservatively merge old candidate:fingerprint answer keys into their owner."""
        profiles = state["profiles"]
        candidates = state["candidates"]
        migrated = False
        for storage_key, answers in list(profiles.items()):
            if storage_key in candidates or not isinstance(storage_key, str):
                continue
            matches = []
            for candidate_id, candidate in candidates.items():
                prefix = f"{candidate_id}:"
                if not storage_key.startswith(prefix) or not isinstance(candidate, dict):
                    continue
                fingerprint = storage_key[len(prefix):]
                revisions = candidate.get("resume_revisions", [])
                exact_revision = isinstance(revisions, list) and any(
                    isinstance(revision, dict) and revision.get("fingerprint") == fingerprint
                    for revision in revisions
                )
                if (candidate.get("source_fingerprint") == fingerprint
                        or exact_revision):
                    matches.append(candidate_id)
            if len(matches) != 1:
                continue  # The central validator rejects this unresolved orphan.
            if not isinstance(answers, dict):
                raise ProfileStoreStateError("invalid_profile_answers")
            try:
                _validate_profile_answer_mapping(answers, normalize=False)
            except ProfileValidationError:
                raise ProfileStoreStateError("invalid_profile_answers") from None
            candidate_id = matches[0]
            stable_answers = profiles.get(candidate_id, {})
            if not isinstance(stable_answers, dict):
                raise ProfileStoreStateError("invalid_profile_answers")
            if any(name in stable_answers and stable_answers[name] != value
                   for name, value in answers.items()):
                raise ProfileStoreStateError("conflicting_legacy_profile_answers")
            stable_answers = dict(stable_answers)
            stable_answers.update(answers)
            profiles[candidate_id] = stable_answers
            profiles.pop(storage_key)
            migrated = True
        return migrated

    def _validate_v3_state(
        self, state: Mapping[str, Any], *, allow_historical_labels: bool = False
    ) -> None:
        """Validate the complete authoritative v3 graph before any reader sees it."""
        maps = (
            "profiles", "decisions", "identity_bindings", "source_bindings",
            "revision_bindings", "candidates", "intakes", "requests", "tombstones",
        )
        if state.get("version") != _STORE_SCHEMA_VERSION:
            raise ProfileStoreStateError("unsupported_store_version")
        for name in maps:
            value = state.get(name)
            key_check = _has_path_content if name == "source_bindings" else _has_identifier_content
            if (not isinstance(value, dict)
                    or any(not isinstance(key, str) or not key_check(key)
                           for key in value)):
                raise ProfileStoreStateError()
        sequence = state.get("next_request_sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ProfileStoreStateError()
        if not isinstance(state.get("legacy_quarantine"), dict):
            raise ProfileStoreStateError()
        quarantine = state["legacy_quarantine"]
        if (("profiles" in quarantine and not isinstance(quarantine["profiles"], dict))
                or ("decisions" in quarantine and not isinstance(quarantine["decisions"], dict))
                or ("requests" in quarantine and not isinstance(quarantine["requests"], list))):
            raise ProfileStoreStateError()

        def candidate_revisions(candidate: Mapping[str, Any]) -> set[tuple[str, str]]:
            revisions: set[tuple[str, str]] = set()
            contexts = candidate.get("source_contexts", [])
            listed = candidate.get("resume_revisions", [])
            if (not isinstance(contexts, list)
                    or any(not isinstance(item, str) or not _has_identifier_content(item)
                           for item in contexts)):
                raise ProfileStoreStateError("invalid_candidate_revision_binding")
            if not isinstance(listed, list):
                raise ProfileStoreStateError("invalid_candidate_revision_binding")
            for revision in listed:
                if not isinstance(revision, dict):
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                context, fingerprint = revision.get("source_context"), revision.get("fingerprint")
                if (not isinstance(context, str) or not _has_identifier_content(context)
                        or not isinstance(fingerprint, str) or not _has_identifier_content(fingerprint)
                        or context not in contexts):
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                revisions.add((context, fingerprint))
            # Read older v3 candidate rows conservatively when their exact legacy
            # source pair exists; it is not a wildcard for other revisions.
            legacy_context = candidate.get("source_context")
            legacy_fingerprint = candidate.get("source_fingerprint")
            if legacy_context is not None or legacy_fingerprint is not None:
                if (not isinstance(legacy_context, str) or not _has_identifier_content(legacy_context)
                        or not isinstance(legacy_fingerprint, str)
                        or not _has_identifier_content(legacy_fingerprint)):
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                revisions.add((legacy_context, legacy_fingerprint))
            if not revisions:
                raise ProfileStoreStateError("invalid_candidate_revision_binding")
            return revisions

        revisions_by_candidate: Dict[str, set[tuple[str, str]]] = {}
        for candidate_id, candidate in state["candidates"].items():
            if not isinstance(candidate, dict):
                raise ProfileStoreStateError("invalid_candidate_revision_binding")
            revisions_by_candidate[candidate_id] = candidate_revisions(candidate)

        for intake_id, intake in state["intakes"].items():
            if (not _has_identifier_content(intake_id) or not isinstance(intake, dict)
                    or not isinstance(intake.get("candidate_id"), str)
                    or not _has_identifier_content(intake.get("candidate_id"))
                    or not isinstance(intake.get("source_context"), str)
                    or not _has_identifier_content(intake.get("source_context"))
                    or not isinstance(intake.get("resume_revision"), str)
                    or not _has_identifier_content(intake.get("resume_revision"))
                    or not isinstance(intake.get("txt_path"), str)
                    or not _has_path_content(intake.get("txt_path"))
                    or not isinstance(intake.get("pdf_path"), str)
                    or not _has_path_content(intake.get("pdf_path"))):
                raise ProfileStoreStateError("invalid_intake_record")
            candidate_id = intake["candidate_id"]
            if (candidate_id not in revisions_by_candidate
                    or (intake["source_context"], intake["resume_revision"])
                    not in revisions_by_candidate[candidate_id]):
                raise ProfileStoreStateError("invalid_candidate_revision_binding")

        for name in ("revision_bindings", "identity_bindings"):
            for binding_key, candidate_id in state[name].items():
                if (not isinstance(candidate_id, str) or candidate_id not in revisions_by_candidate):
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                # Both indexes are digests of the exact context+revision pair.
                if not any(self._revision_binding_key(*revision) == binding_key
                           for revision in revisions_by_candidate[candidate_id]):
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
        for context, candidate_id in state["source_bindings"].items():
            if (not isinstance(candidate_id, str) or candidate_id not in revisions_by_candidate
                    or not any(revision_context == context
                               for revision_context, _ in revisions_by_candidate[candidate_id])):
                raise ProfileStoreStateError("invalid_candidate_revision_binding")

        max_sequence = 0
        for request_id, request in state["requests"].items():
            if (not _has_identifier_content(request_id) or not isinstance(request, dict)
                    or request.get("request_id") != request_id):
                raise ProfileStoreStateError("invalid_request_record")
            _validate_request_record_schema(
                request, error_type=ProfileStoreStateError,
                allow_historical_labels=allow_historical_labels,
            )
            status = request.get("status")
            if not isinstance(status, str) or status not in _REQUEST_TRANSITIONS:
                raise ProfileStoreStateError("invalid_request_record")
            context, fingerprint = request.get("source_context"), request.get("source_fingerprint")
            fields, answers = request.get("fields"), request.get("validated_answers")
            sequence_value = request.get("sequence")
            if (not isinstance(context, str) or not context
                    or not isinstance(fingerprint, str) or not fingerprint
                    or not isinstance(request.get("txt_path"), str)
                    or not isinstance(request.get("pdf_path"), str)
                    or not isinstance(fields, list)
                    or not isinstance(answers, dict)
                    or any(not isinstance(key, str) for key in answers)
                    or isinstance(sequence_value, bool) or not isinstance(sequence_value, int)
                    or sequence_value < 1):
                raise ProfileStoreStateError("invalid_request_record")
            try:
                _validate_profile_answer_mapping(answers, normalize=False)
            except ProfileValidationError:
                raise ProfileStoreStateError("invalid_request_answers") from None
            max_sequence = max(max_sequence, sequence_value)
            if len({item["field"] for item in fields}) != len(fields):
                raise ProfileStoreStateError("invalid_request_record")
            seen_fields = {item["field"] for item in fields}
            for name in ("confirmed_fields", "ignored_fields"):
                values = request.get(name, [])
                if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                    raise ProfileStoreStateError("invalid_request_record")
            intake_id = request.get("intake_id")
            request_kind = request.get("request_kind")
            candidate_id = request.get("profile_identity")
            history = request.get("state_history")
            legacy_history = history == ["legacy_imported", "invalidated"]
            if legacy_history:
                if status != "invalidated" or intake_id is not None or candidate_id is not None:
                    raise ProfileStoreStateError("invalid_request_history")
            elif request_kind == "candidate_association":
                choices = request.get("candidate_choices")
                association_pending = candidate_id is None
                if (intake_id is not None
                        or bool(answers)
                        or not isinstance(choices, list) or not choices
                        or any(not isinstance(item, str) or item not in revisions_by_candidate
                               for item in choices)
                        or (association_pending and (status not in {
                                                        "awaiting_user", "cancelled", "expired", "invalidated"
                                                    }
                                                     or "candidate_association" not in seen_fields))
                        or (not association_pending and (
                            status != "completed"
                            or not isinstance(candidate_id, str)
                            or request.get("associated_candidate_id") != candidate_id
                            or (context, fingerprint) not in revisions_by_candidate.get(candidate_id, set())
                        ))):
                    raise ProfileStoreStateError("invalid_request_record")
            else:
                if request_kind is not None:
                    raise ProfileStoreStateError("invalid_request_record")
                if not isinstance(candidate_id, str) or candidate_id not in revisions_by_candidate:
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                if (context, fingerprint) not in revisions_by_candidate[candidate_id]:
                    raise ProfileStoreStateError("invalid_candidate_revision_binding")
                if intake_id is not None:
                    if not isinstance(intake_id, str) or intake_id not in state["intakes"]:
                        raise ProfileStoreStateError("invalid_candidate_revision_binding")
                    intake = state["intakes"][intake_id]
                    if (intake["candidate_id"] != candidate_id
                            or intake["source_context"] != context
                            or intake["resume_revision"] != fingerprint):
                        raise ProfileStoreStateError("invalid_candidate_revision_binding")

            if candidate_id is not None:
                combined_answers = dict(state["profiles"].get(candidate_id, {}))
                combined_answers.update(answers)
                try:
                    _validate_profile_answer_mapping(combined_answers, normalize=False)
                except ProfileValidationError:
                    raise ProfileStoreStateError("invalid_request_answers") from None
                if status == "awaiting_user":
                    _validate_request_actionability(
                        request, combined_answers, error_type=ProfileStoreStateError
                    )

            if legacy_history:
                if status != "invalidated":
                    raise ProfileStoreStateError("invalid_request_history")

            tombstone = state["tombstones"].get(request_id)
            if status in _REQUEST_TERMINAL_STATES:
                if tombstone not in (None, status):
                    raise ProfileStoreStateError("request_tombstone_mismatch")
            elif tombstone is not None:
                raise ProfileStoreStateError("request_tombstone_mismatch")
        if sequence < max_sequence + 1:
            raise ProfileStoreStateError("invalid_request_sequence")
        for request_id, status in state["tombstones"].items():
            if not isinstance(status, str) or status not in _REQUEST_TERMINAL_STATES:
                raise ProfileStoreStateError()
            request = state["requests"].get(request_id)
            if request is not None and request.get("status") != status:
                raise ProfileStoreStateError("request_tombstone_mismatch")

        for identity, answers in state["profiles"].items():
            if identity not in revisions_by_candidate:
                raise ProfileStoreStateError("invalid_profile_identity")
            if not isinstance(answers, dict):
                raise ProfileStoreStateError("invalid_profile_answers")
            try:
                _validate_profile_answer_mapping(answers, normalize=False)
            except ProfileValidationError:
                raise ProfileStoreStateError("invalid_profile_answers") from None
        for identity, by_source in state["decisions"].items():
            if identity not in revisions_by_candidate or not isinstance(by_source, dict):
                raise ProfileStoreStateError("invalid_profile_decisions")
            for fingerprint, decision_record in by_source.items():
                if (not isinstance(fingerprint, str) or not _has_identifier_content(fingerprint)
                        or not isinstance(decision_record, dict)):
                    raise ProfileStoreStateError("invalid_profile_decisions")
                if not any(revision_fingerprint == fingerprint
                           for _, revision_fingerprint in revisions_by_candidate[identity]):
                    raise ProfileStoreStateError("invalid_profile_decisions")
                fields = decision_record.get("fields")
                if (not isinstance(fields, dict)
                        or any(not isinstance(name, str) or not isinstance(value, str)
                               or value not in {"corrected", "ignored"}
                               for name, value in fields.items())):
                    raise ProfileStoreStateError("invalid_profile_decisions")

    def _commit_state(self, transaction_state: Dict[str, Any]) -> None:
        if transaction_state["dirty"]:
            self._validate_v3_state(
                transaction_state["working"], allow_historical_labels=True
            )
            self._write_json(self.answers_path, transaction_state["working"])

    def _working_state(self) -> Dict[str, Any]:
        held = getattr(_STORE_LOCK_LOCAL, "held", {})
        transaction_state = held.get(self._lock_key)
        if transaction_state is None:
            raise RuntimeError("Profile store access must occur inside a transaction")
        return transaction_state["working"]

    def _mark_dirty(self) -> None:
        held = getattr(_STORE_LOCK_LOCAL, "held", {})
        held[self._lock_key]["dirty"] = True

    def _request_path(self, request_id: str) -> Path:
        # Compatibility helper; schema v3 stores requests in answers.dat.
        safe_id = hashlib.sha256(str(request_id).encode("utf-8")).hexdigest()
        return self.pending_requests_path / f"{safe_id}.dat"

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(_unprotect_local_data(path.read_bytes()).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProfileValidationError("Local completion data is unreadable") from exc

    def _write_json(self, path: Path, value: Any) -> None:
        payload = _protect_local_data(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        fd, temp_name = tempfile.mkstemp(prefix=".edgebot-", dir=str(self.root))
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != "nt":
                os.chmod(temp_name, 0o600)
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def read_answers(self, identity_key: Optional[str] = None) -> Dict[str, Any]:
        with self.transaction():
            if identity_key is None:
                pending = self.read_pending()
                identity_key = pending.get("profile_identity") if pending else None
            profiles = self._working_state().get("profiles", {})
            if not identity_key or not isinstance(profiles, dict):
                return {}
            value = profiles.get(identity_key, {})
            return copy.deepcopy(value) if isinstance(value, dict) else {}

    def write_answers(self, answers: Mapping[str, Any], identity_key: Optional[str] = None) -> None:
        with self.transaction():
            if identity_key is None:
                pending = self.read_pending()
                identity_key = pending.get("profile_identity") if pending else None
            if not identity_key:
                raise ProfileCompletionContextError("unknown_candidate_association")
            state = self._working_state()
            if identity_key not in state["candidates"]:
                raise ProfileCompletionContextError("unknown_candidate_association")
            validated = _validate_profile_answer_mapping(copy.deepcopy(answers), normalize=True)
            profiles = state["profiles"]
            current = profiles.get(identity_key, {})
            merged = dict(current)
            merged.update(validated)
            profiles[identity_key] = _validate_profile_answer_mapping(merged, normalize=True)
            self._mark_dirty()

    def bind_answers(
        self, source_identity: str, target_identity: str, answers: Mapping[str, Any]
    ) -> None:
        """Bind validated answers to a completed identity without losing the request key."""
        with self.transaction():
            if not source_identity or not target_identity:
                raise ProfileValidationError("Profile identity is unavailable for completion")
            state = self._working_state()
            if source_identity != target_identity:
                raise ProfileCompletionContextError("candidate_identity_mismatch")
            if source_identity not in state["candidates"]:
                raise ProfileCompletionContextError("unknown_candidate_association")
            self.write_answers(answers, target_identity)

    def read_decisions(self, identity_key: str, source_fingerprint: str) -> Dict[str, str]:
        with self.transaction():
            item = self._working_state()["decisions"].get(identity_key, {})
            if not isinstance(item, dict):
                return {}
            fields = item.get(source_fingerprint, {})
            fields = fields.get("fields", {}) if isinstance(fields, dict) else {}
            return copy.deepcopy(fields) if isinstance(fields, dict) else {}

    def write_decisions(
        self, identity_key: str, source_fingerprint: str, fields: Mapping[str, str]
    ) -> None:
        with self.transaction():
            if (not isinstance(identity_key, str) or not _has_identifier_content(identity_key)
                    or not isinstance(source_fingerprint, str)
                    or not _has_identifier_content(source_fingerprint)):
                raise ProfileValidationError("Profile decision identity is unavailable")
            state = self._working_state()
            decisions = state["decisions"]
            by_source = decisions.setdefault(identity_key, {})
            prior = by_source.get(source_fingerprint, {})
            merged = dict(prior.get("fields", {})) if isinstance(prior, dict) else {}
            merged.update(copy.deepcopy(dict(fields)))
            by_source[source_fingerprint] = {"fields": merged}
            self._mark_dirty()

    def bind_decisions(self, source_identity: str, target_identity: str, source_fingerprint: str) -> None:
        with self.transaction():
            if source_identity == target_identity:
                return
            state = self._working_state()
            decisions = state["decisions"]
            if not isinstance(decisions, dict) or source_identity not in decisions:
                return
            source = decisions[source_identity].get(source_fingerprint)
            if not isinstance(source, dict):
                return
            existing = decisions.get(target_identity, {}).get(source_fingerprint)
            fields = dict(source.get("fields", {}))
            if isinstance(existing, dict):
                fields.update(existing.get("fields", {}))
            decisions.setdefault(target_identity, {})[source_fingerprint] = {"fields": fields}
            self._mark_dirty()

    def clear_decision(self, identity_key: str, field_name: str) -> None:
        with self.transaction():
            state = self._working_state()
            decisions = state["decisions"]
            item = decisions.get(identity_key, {}) if isinstance(decisions, dict) else {}
            changed = False
            if isinstance(item, dict):
                if isinstance(item.get("fields"), dict) and field_name in item["fields"]:
                    item["fields"].pop(field_name, None)
                    changed = True
                for source in item.values():
                    fields = source.get("fields", {}) if isinstance(source, dict) else {}
                    if isinstance(fields, dict) and field_name in fields:
                        fields.pop(field_name, None)
                        changed = True
            if changed:
                decisions[identity_key] = item
                self._mark_dirty()

    def clear_answer(self, identity_key: str, field_name: str) -> None:
        with self.transaction():
            state = self._working_state()
            profiles = state["profiles"]
            values = profiles.get(identity_key, {})
            if field_name in values:
                values.pop(field_name, None)
                profiles[identity_key] = values
                self._mark_dirty()

    def read_pending(self) -> Optional[Dict[str, Any]]:
        with self.transaction():
            active = [
                item for item in self._working_state()["requests"].values()
                if item.get("status") == "awaiting_user"
            ]
            if not active:
                return None
            latest = max(active, key=lambda item: (item.get("sequence", 0), item.get("request_id", "")))
            # Do not silently fall back to an older, unrelated request when the
            # newest one requires review of a historical custom label.
            return copy.deepcopy(latest) if _request_has_operational_labels(latest) else None

    def read_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        if not isinstance(request_id, str) or not request_id.strip():
            return None
        with self.transaction():
            request = self._working_state()["requests"].get(request_id)
            if not isinstance(request, dict):
                return None
            if not _request_has_operational_labels(request):
                raise ProfileStoreStateError("legacy_request_label_untrusted")
            return copy.deepcopy(request)

    def read_intake(self, intake_id: str) -> Optional[Dict[str, Any]]:
        with self.transaction():
            if not isinstance(intake_id, str) or not intake_id:
                return None
            intake = self._working_state()["intakes"].get(intake_id)
            return copy.deepcopy(intake) if isinstance(intake, dict) else None

    def create_intake(
        self, source_context: str, resume_revision: str, txt_path: str, pdf_path: str,
        candidate_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """Create a unique intake; source equality never selects a candidate."""
        if (not isinstance(source_context, str) or not _has_identifier_content(source_context)
                or not isinstance(resume_revision, str) or not _has_identifier_content(resume_revision)
                or not _has_path_content(txt_path) or not _has_path_content(pdf_path)):
            raise ProfileValidationError("invalid_intake_record")
        with self.transaction():
            state = self._working_state()
            if candidate_id is None:
                candidate_id = str(uuid.uuid4())
                while candidate_id in state["candidates"]:
                    candidate_id = str(uuid.uuid4())
                state["candidates"][candidate_id] = {
                    "source_contexts": [source_context],
                    "resume_revisions": [{"source_context": source_context, "fingerprint": resume_revision}],
                }
            elif (not isinstance(candidate_id, str) or not candidate_id
                  or candidate_id not in state["candidates"]):
                raise ProfileCompletionContextError("unknown_candidate_association")
            else:
                candidate = state["candidates"][candidate_id]
                candidate.setdefault("source_contexts", [])
                if source_context not in candidate["source_contexts"]:
                    candidate["source_contexts"].append(source_context)
                revision = {"source_context": source_context, "fingerprint": resume_revision}
                candidate.setdefault("resume_revisions", [])
                if revision not in candidate["resume_revisions"]:
                    candidate["resume_revisions"].append(revision)
            intake_id = str(uuid.uuid4())
            while intake_id in state["intakes"]:
                intake_id = str(uuid.uuid4())
            state["intakes"][intake_id] = {
                "candidate_id": candidate_id,
                "resume_revision": resume_revision,
                "source_context": source_context,
                "txt_path": txt_path,
                "pdf_path": pdf_path,
            }
            self._mark_dirty()
            return intake_id, candidate_id

    def list_pending(self) -> list[Dict[str, Any]]:
        with self.transaction():
            records = [
                copy.deepcopy(item) for item in self._working_state()["requests"].values()
                if item.get("status") == "awaiting_user"
                and _request_has_operational_labels(item)
            ]
            return sorted(records, key=lambda item: (item.get("sequence", 0), item.get("request_id", "")))

    def list_quarantined_requests(self) -> list[Dict[str, Any]]:
        """Return safe metadata for stored requests that must not be presented.

        This is a read-only, per-record quarantine view. Raw records remain in
        the authoritative v3 payload; no automatic migration or deletion occurs.
        """
        with self.transaction():
            records = []
            for request_id, item in self._working_state()["requests"].items():
                if not _request_has_operational_labels(item):
                    records.append({
                        "request_id": request_id,
                        "status": item.get("status"),
                        "reason_code": "legacy_request_label_untrusted",
                    })
            return sorted(records, key=lambda item: item["request_id"])

    def find_pending(
        self, source_fingerprint: str, profile_identity: str, source_context: str,
        intake_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        for item in self.list_pending():
            if (item.get("source_fingerprint") == source_fingerprint
                    and item.get("profile_identity") == profile_identity
                    and item.get("source_context", source_context) == source_context
                    and item.get("intake_id") == intake_id):
                return item
        return None

    def write_pending(self, pending: Mapping[str, Any]) -> None:
        if not isinstance(pending, Mapping):
            raise ProfileValidationError("invalid_profile_completion_request")
        try:
            pending = copy.deepcopy(dict(pending))
        except Exception:
            raise ProfileValidationError("invalid_profile_completion_request") from None
        request_id = pending.get("request_id")
        if (not isinstance(request_id, str) or not request_id.strip()
                or not _has_identifier_content(request_id)):
            raise ProfileValidationError("Profile completion request identity is unavailable")
        if set(pending) - (
            _REQUEST_REQUIRED_KEYS | _REQUEST_OPTIONAL_KEYS
        ):
            raise ProfileValidationError("invalid_profile_completion_request")
        supplied_status = pending.get("status", "awaiting_user")
        if (not isinstance(supplied_status, str)
                or supplied_status not in {"awaiting_user", "resumed"}):
            raise ProfileValidationError("invalid_request_record")
        if "state_history" in pending:
            _validate_request_state_history(
                supplied_status, pending["state_history"],
                error_type=ProfileValidationError, allow_legacy=False,
            )
        if "sequence" in pending:
            sequence_input = pending["sequence"]
            if isinstance(sequence_input, bool) or not isinstance(sequence_input, int) or sequence_input < 1:
                raise ProfileValidationError("invalid_request_sequence")
        with self.transaction():
            record = dict(pending)
            state = self._working_state()
            requests = state["requests"]
            if request_id in state["tombstones"]:
                raise ProfileCompletionContextError("request_id_reuse")
            prior = requests.get(request_id)
            if prior:
                for key in ("profile_identity", "source_fingerprint", "source_context", "intake_id"):
                    if prior.get(key) != record.get(key):
                        raise ProfileCompletionContextError("request_id_collision")
                if prior.get("status") in _REQUEST_TERMINAL_STATES:
                    raise ProfileCompletionContextError("request_id_reuse")
                history = list(prior.get("state_history", ()))
                previous = prior.get("status")
                if previous != "awaiting_user" and "awaiting_user" not in _REQUEST_TRANSITIONS.get(previous, set()):
                    raise ProfileCompletionContextError("invalid_request_transition")
                if previous != "awaiting_user":
                    history.append("awaiting_user")
                sequence = prior.get("sequence", 0)
                if "sequence" in pending and pending["sequence"] != sequence:
                    raise ProfileCompletionContextError("request_sequence_mismatch")
            else:
                if supplied_status != "awaiting_user":
                    raise ProfileValidationError("invalid_request_transition")
                history = pending.get("state_history", ["created", "awaiting_user"])
                if history != ["created", "awaiting_user"]:
                    raise ProfileValidationError("invalid_request_history")
                sequence = state["next_request_sequence"]
                if "sequence" in pending and pending["sequence"] != sequence:
                    raise ProfileValidationError("invalid_request_sequence")
            record["sequence"] = sequence
            record["state_history"] = history
            record["status"] = "awaiting_user"
            _validate_request_record_schema(record, error_type=ProfileValidationError)
            request_answers = _validate_profile_answer_mapping(
                record.get("validated_answers", {}), normalize=False
            )
            owner = record.get("profile_identity")
            combined: Dict[str, Any] = {}
            if isinstance(owner, str) and owner in state["candidates"]:
                saved_answers = state["profiles"].get(owner, {})
                if not isinstance(saved_answers, dict):
                    raise ProfileStoreStateError("invalid_profile_answers")
                combined = dict(saved_answers)
                combined.update(request_answers)
                _validate_profile_answer_mapping(combined, normalize=False)
            _validate_request_actionability(
                record, combined, error_type=ProfileValidationError
            )
            if not prior:
                state["next_request_sequence"] += 1
            requests[request_id] = record
            self._mark_dirty()

    def set_request_status(self, request_id: str, status: str) -> None:
        if (not isinstance(request_id, str) or not request_id.strip()
                or not _has_identifier_content(request_id)
                or not isinstance(status, str) or status not in _REQUEST_TRANSITIONS):
            raise ProfileCompletionContextError("invalid_request_transition")
        with self.transaction():
            state = self._working_state()
            record = state["requests"].get(request_id)
            if not record:
                return
            previous = record.get("status")
            if previous == status:
                return
            if status not in _REQUEST_TRANSITIONS.get(previous, set()):
                raise ProfileCompletionContextError("invalid_request_transition")
            record["status"] = status
            record.setdefault("state_history", []).append(status)
            if status in _REQUEST_TERMINAL_STATES:
                state["tombstones"][request_id] = status
            self._mark_dirty()

    def bind_request_candidate(self, request_id: str, candidate_id: str) -> None:
        """Record the explicitly selected stable candidate before terminal completion."""
        if (not isinstance(request_id, str) or not request_id.strip()
                or not _has_identifier_content(request_id)
                or not isinstance(candidate_id, str) or not candidate_id.strip()
                or not _has_identifier_content(candidate_id)):
            raise ProfileCompletionContextError("invalid_candidate_association")
        with self.transaction():
            state = self._working_state()
            record = state["requests"].get(request_id)
            if (not record or record.get("status") != "awaiting_user"
                    or record.get("request_kind") != "candidate_association"
                    or candidate_id not in state["candidates"]):
                raise ProfileCompletionContextError("invalid_candidate_association")
            record["profile_identity"] = candidate_id
            record["associated_candidate_id"] = candidate_id
            self._mark_dirty()

    def clear_pending(self, request_id: Optional[str] = None) -> None:
        if request_id is not None and (
            not isinstance(request_id, str) or not request_id.strip()
            or not _has_identifier_content(request_id)
        ):
            raise ProfileCompletionContextError("invalid_request_identity")
        with self.transaction():
            target = request_id
            if target is None:
                latest = self.read_pending()
                target = latest.get("request_id") if latest else None
            if target:
                self.set_request_status(target, "completed")

    def cancel_pending(self, request_id: str) -> None:
        self.set_request_status(request_id, "cancelled")

    @staticmethod
    def profile_version_key(candidate_id: Optional[str], source_fingerprint: Optional[str]) -> Optional[str]:
        if not candidate_id or not source_fingerprint:
            return None
        return f"{candidate_id}:{source_fingerprint}"

    @staticmethod
    def _revision_binding_key(source_context: str, source_fingerprint: str) -> str:
        return hashlib.sha256(f"{source_context}\0{source_fingerprint}".encode("utf-8")).hexdigest()

    def resolve_candidate_id(self, source_context: str, source_fingerprint: str) -> str:
        if (not isinstance(source_context, str) or not _has_identifier_content(source_context)
                or not isinstance(source_fingerprint, str)
                or not _has_identifier_content(source_fingerprint)):
            raise ProfileValidationError("invalid_candidate_revision_binding")
        with self.transaction():
            state = self._working_state()
            binding_key = self._revision_binding_key(source_context, source_fingerprint)
            matching_candidates = set()
            for known_candidate_id, candidate in state["candidates"].items():
                known_revisions = {
                    (item["source_context"], item["fingerprint"])
                    for item in candidate.get("resume_revisions", ())
                }
                if (isinstance(candidate.get("source_context"), str)
                        and isinstance(candidate.get("source_fingerprint"), str)):
                    known_revisions.add((candidate["source_context"], candidate["source_fingerprint"]))
                if (source_context, source_fingerprint) in known_revisions:
                    matching_candidates.add(known_candidate_id)
            if len(matching_candidates) > 1:
                raise _CandidateAssociationRequired(tuple(matching_candidates))
            candidate_id = (state["revision_bindings"].get(binding_key)
                            or state["identity_bindings"].get(binding_key))
            if candidate_id is None and len(matching_candidates) == 1:
                candidate_id = next(iter(matching_candidates))
                state["revision_bindings"][binding_key] = candidate_id
                state["identity_bindings"][binding_key] = candidate_id
                self._mark_dirty()
            if candidate_id:
                if candidate_id not in state["candidates"]:
                    raise ProfileValidationError("Stored candidate identity binding is inconsistent")
                candidate = state["candidates"][candidate_id]
                linked_revision = {
                    "source_context": source_context,
                    "fingerprint": source_fingerprint,
                }
                known_revisions = candidate.get("resume_revisions", ())
                exact_legacy_revision = (
                    candidate.get("source_context") == source_context
                    and candidate.get("source_fingerprint") == source_fingerprint
                )
                if (not exact_legacy_revision and linked_revision not in known_revisions):
                    raise ProfileValidationError("Stored candidate identity context is inconsistent")
                return candidate_id
            if not state["candidates"]:
                return self.associate_candidate_revision(source_context, source_fingerprint)
            raise _CandidateAssociationRequired(tuple(state["candidates"]))

    def associate_candidate_revision(
        self,
        source_context: str,
        source_fingerprint: str,
        candidate_id: Optional[str] = None,
    ) -> str:
        """Explicitly link one resume revision to a stable, random candidate UUID."""
        if (not isinstance(source_context, str) or not _has_identifier_content(source_context)
                or not isinstance(source_fingerprint, str)
                or not _has_identifier_content(source_fingerprint)):
            raise ProfileValidationError("invalid_candidate_revision_binding")
        with self.transaction():
            state = self._working_state()
            binding_key = self._revision_binding_key(source_context, source_fingerprint)
            prior_id = state["revision_bindings"].get(binding_key) or state["identity_bindings"].get(binding_key)
            if prior_id and candidate_id and prior_id != candidate_id:
                raise ProfileCompletionContextError("revision_already_associated")
            if prior_id:
                return prior_id
            if candidate_id is None:
                candidate_id = str(uuid.uuid4())
                while candidate_id in state["candidates"]:
                    candidate_id = str(uuid.uuid4())
                state["candidates"][candidate_id] = {
                    "source_context": source_context,
                    "source_fingerprint": source_fingerprint,
                    "source_contexts": [source_context],
                    "resume_revisions": [],
                }
            elif candidate_id not in state["candidates"]:
                raise ProfileCompletionContextError("unknown_candidate_association")

            candidate = state["candidates"][candidate_id]
            contexts = candidate.setdefault("source_contexts", [])
            if source_context not in contexts:
                contexts.append(source_context)
            revisions = candidate.setdefault("resume_revisions", [])
            revision = {"source_context": source_context, "fingerprint": source_fingerprint}
            if revision not in revisions:
                revisions.append(revision)
            state["revision_bindings"][binding_key] = candidate_id
            state["identity_bindings"][binding_key] = candidate_id
            state["source_bindings"][source_context] = candidate_id

            # v5 stored answers under candidate_id:fingerprint. A user-confirmed
            # association permits migration of that candidate's exact old revision.
            legacy_fingerprint = candidate.get("source_fingerprint")
            legacy_key = self.profile_version_key(candidate_id, legacy_fingerprint)
            profiles = state["profiles"]
            if legacy_key and isinstance(profiles.get(legacy_key), dict):
                stable = dict(profiles.get(candidate_id, {}))
                for field_name, value in profiles[legacy_key].items():
                    stable.setdefault(field_name, value)
                profiles[candidate_id] = stable
            self._mark_dirty()
            return candidate_id


def verify_pdf_file(pdf_path: str) -> None:
    """Verifica existência, tamanho <= 500KB e magic bytes %PDF- do arquivo PDF."""
    if not os.path.exists(pdf_path):
        raise ProfileFileNotFoundError(f"Arquivo PDF do currículo não encontrado: '{pdf_path}'")

    st_size = os.path.getsize(pdf_path)
    if st_size == 0:
        raise CorruptedFileError(f"Arquivo PDF está vazio (0 bytes): '{pdf_path}'")

    if st_size > MAX_PDF_SIZE_BYTES:
        raise CorruptedFileError(
            f"Arquivo PDF ({st_size} bytes) excede o limite máximo permitido de 500 KB "
            f"({MAX_PDF_SIZE_BYTES} bytes): '{pdf_path}'"
        )

    try:
        with open(pdf_path, "rb") as f:
            header = f.read(1024)
            if not header.startswith(b"%PDF-") and b"%PDF-" not in header[:1024]:
                raise CorruptedFileError(
                    f"Arquivo não é um PDF válido (magic bytes %PDF- ausentes): '{pdf_path}'"
                )
    except OSError as e:
        if isinstance(e, CandidateProfileError):
            raise
        raise CorruptedFileError(f"Erro ao ler cabeçalho do PDF '{pdf_path}': {e}") from e


def extract_pdf_text(pdf_path: str) -> str:
    """Extract actual PDF text. OCR is intentionally out of scope."""
    verify_pdf_file(pdf_path)
    try:
        reader = PdfReader(pdf_path, strict=False)
        if reader.is_encrypted:
            raise ProtectedFileError("PDF protegido por senha; forneça uma versão desbloqueada")
        text = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
    except ProtectedFileError:
        raise
    except (PdfReadError, EOFError, OSError, ValueError) as exc:
        raise CorruptedFileError("Não foi possível interpretar o conteúdo do PDF") from None
    except Exception:
        # Parser failures may contain document fragments; keep diagnostics content-free.
        raise CorruptedFileError("Não foi possível interpretar o conteúdo do PDF") from None
    if not text:
        raise PdfTextExtractionError("PDF válido, mas sem texto extraível")
    return text


def verify_txt_file(txt_path: str) -> str:
    """Verifica existência, não-vacuidade e integridade do conteúdo textual do currículo."""
    if not os.path.exists(txt_path):
        raise ProfileFileNotFoundError(f"Arquivo de texto do currículo não encontrado: '{txt_path}'")

    st_size = os.path.getsize(txt_path)
    if st_size == 0:
        raise CorruptedFileError(f"Arquivo de texto do currículo está vazio (0 bytes): '{txt_path}'")

    content = ""
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            with open(txt_path, "r", encoding=enc) as f:
                content = f.read()
                break
        except UnicodeDecodeError:
            continue

    if not content:
        raise CorruptedFileError(f"Falha na decodificação do arquivo de texto: '{txt_path}'")

    content_upper = content.upper()
    expected_sections = [
        "RESUMO PROFISSIONAL",
        "EXPERIÊNCIA PROFISSIONAL",
        "COMPETÊNCIAS TÉCNICAS",
        "FORMAÇÃO ACADÊMICA",
    ]
    if not any(sec in content_upper for sec in expected_sections):
        raise CorruptedFileError(
            f"Conteúdo de '{txt_path}' malformado: seções essenciais ausentes."
        )

    return content


REQUIRED_PROFILE_FIELDS = (
    "first_name", "last_name", "full_name", "birth_date", "email_primary",
    "email_google", "phone_formatted", "phone_digits", "linkedin_url",
    "github_url", "city", "state", "cep", "country", "work_model_preference",
    "education_degree", "education_institution", "education_status",
    "education_end_date", "bio_summary_pt", "bio_summary_en", "resume_pdf_path",
)


def _validate_profile_answer_value(field_name: str, value: Any, *, normalize: bool) -> Any:
    """Validate one stored answer against CandidateProfile's declared field contract."""
    field_info = CandidateProfile.model_fields.get(field_name)
    if field_info is None:
        raise ProfileValidationError("Unknown candidate profile field")

    annotation = field_info.annotation
    origin = get_origin(annotation)
    args = get_args(annotation)
    optional = origin in (Union,) and type(None) in args
    value_types = tuple(arg for arg in args if arg is not type(None)) if optional else (annotation,)

    if value is None:
        if optional:
            return None
        raise ProfileValidationError("Null is not valid for this candidate profile field")

    expected_type = value_types[0]
    if get_origin(expected_type) is dict:
        if type(value) is not dict:
            raise ProfileValidationError("Candidate profile field has an invalid structure")
        key_type, item_type = get_args(expected_type)
        if any(type(key) is not key_type or type(item) is not item_type
               for key, item in value.items()):
            raise ProfileValidationError("Candidate profile field has an invalid structure")
        try:
            if field_name == "skill_ratings":
                return CandidateProfile.validate_skill_ratings(value)
            if field_name == "screening_defaults":
                return CandidateProfile.validate_screening_defaults(value)
        except (TypeError, ValueError):
            raise ProfileValidationError("Candidate profile field has an invalid structure") from None
        return dict(value)

    if expected_type is bool:
        if type(value) is not bool:
            raise ProfileValidationError("Candidate profile field has an invalid type")
        return value
    if expected_type is not str or type(value) is not str:
        raise ProfileValidationError("Candidate profile field has an invalid type")

    if field_name == "resume_pdf_path":
        valid_text = _has_path_content(value)
    elif field_name in HUMAN_TEXT_FIELDS:
        valid_text = _has_human_language_content(value)
    else:
        valid_text = _has_visible_text_content(value)
    if value and not valid_text:
        raise ProfileValidationError("Candidate profile text has no visible content")

    if field_name in REQUIRED_PROFILE_FIELDS or field_name == "education_start_date":
        try:
            normalized = _validate_completion_value(field_name, value)
            return normalized if normalize else value
        except ValueError:
            raise ProfileValidationError("Candidate profile field is invalid") from None

    # The optional textual metadata fields have no extra domain validator in
    # CandidateProfile; their declared contract is Optional[str].
    if field_name == "birth_date_iso":
        try:
            date.fromisoformat(value)
        except ValueError:
            raise ProfileValidationError("Candidate profile field is invalid") from None
    elif field_name == "phone_ddd" and not re.fullmatch(r"\d{2}", value):
        raise ProfileValidationError("Candidate profile field is invalid")
    elif field_name == "phone_number_only" and not re.fullmatch(r"\d{8,9}", value):
        raise ProfileValidationError("Candidate profile field is invalid")
    elif field_name == "cep_digits" and not re.fullmatch(r"\d{8}", value):
        raise ProfileValidationError("Candidate profile field is invalid")
    return value


def _validate_profile_answer_relations(values: Mapping[str, Any]) -> None:
    """Check model-declared cross-field invariants when their inputs are present."""
    full_name = values.get("full_name")
    if isinstance(full_name, str):
        name_parts = {part.casefold() for part in full_name.split()}
        for component_name in ("first_name", "last_name"):
            component = values.get(component_name)
            if isinstance(component, str) and component.casefold() not in name_parts:
                raise ProfileValidationError("Candidate profile name fields are inconsistent")

    formatted = values.get("phone_formatted")
    digits = values.get("phone_digits")
    if isinstance(formatted, str) and isinstance(digits, str):
        formatted_digits = re.sub(r"\D", "", formatted)
        phone_digits = re.sub(r"\D", "", digits)
        if formatted_digits != phone_digits:
            raise ProfileValidationError("Candidate profile phone fields are inconsistent")

    birth_date = values.get("birth_date")
    birth_date_iso = values.get("birth_date_iso")
    if isinstance(birth_date, str) and isinstance(birth_date_iso, str):
        try:
            parsed_birth_date = (
                date.fromisoformat(birth_date)
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", birth_date)
                else datetime.strptime(birth_date, "%d/%m/%Y").date()
            )
            expected_iso = parsed_birth_date.isoformat()
        except ValueError:
            raise ProfileValidationError("Candidate profile date fields are inconsistent") from None
        if birth_date_iso != expected_iso:
            raise ProfileValidationError("Candidate profile date fields are inconsistent")

    phone_source = digits if isinstance(digits, str) else formatted
    if isinstance(phone_source, str):
        phone_value = re.sub(r"\D", "", phone_source)
        if (isinstance(values.get("phone_ddd"), str)
                and values["phone_ddd"] != phone_value[:2]):
            raise ProfileValidationError("Candidate profile derived phone fields are inconsistent")
        if (isinstance(values.get("phone_number_only"), str)
                and values["phone_number_only"] != phone_value[2:]):
            raise ProfileValidationError("Candidate profile derived phone fields are inconsistent")

    cep, cep_digits = values.get("cep"), values.get("cep_digits")
    if isinstance(cep, str) and isinstance(cep_digits, str):
        if re.sub(r"\D", "", cep) != cep_digits:
            raise ProfileValidationError("Candidate profile postal fields are inconsistent")

    country, country_code = values.get("country"), values.get("country_code")
    if (isinstance(country, str) and country.strip().casefold() in {"brasil", "brazil"}
            and isinstance(country_code, str) and country_code != "BR"):
        raise ProfileValidationError("Candidate profile country fields are inconsistent")


def _validate_profile_answer_mapping(
    values: Mapping[str, Any], *, normalize: bool
) -> Dict[str, Any]:
    """Validate the full answer map; optionally apply only existing explicit normalizers."""
    if not isinstance(values, Mapping):
        raise ProfileValidationError("Candidate profile answers must be a mapping")
    validated: Dict[str, Any] = {}
    for field_name, value in values.items():
        if not isinstance(field_name, str):
            raise ProfileValidationError("Candidate profile field name is invalid")
        validated[field_name] = _validate_profile_answer_value(
            field_name, value, normalize=normalize
        )
    _validate_profile_answer_relations(validated)
    return validated

FIELD_LABELS = {
    "full_name": {"nome", "nome completo", "full name", "name"},
    "first_name": {"primeiro nome", "first name", "given name"},
    "last_name": {"sobrenome", "ultimo nome", "last name", "surname"},
    "birth_date": {"data de nascimento", "nascimento", "birth date", "date of birth", "dob"},
    "email_primary": {"email principal", "e mail principal", "primary email", "email", "e mail"},
    "email_google": {"email google", "e mail google", "google email", "secondary email"},
    "phone_formatted": {"telefone", "celular", "phone", "mobile", "whatsapp"},
    "linkedin_url": {"linkedin", "linkedin url", "perfil linkedin"},
    "github_url": {"github", "github url", "perfil github"},
    "city": {"cidade", "city", "municipio", "município"},
    "state": {"estado", "state", "uf"},
    "cep": {"cep", "codigo postal", "postal code", "zip code"},
    "country": {"pais", "país", "country"},
    "work_model_preference": {"modelo de trabalho", "preferencia de trabalho", "work model", "work preference"},
    "education_degree": {"curso", "formacao", "formacao academica", "degree", "education degree"},
    "education_institution": {"instituicao", "instituicao de ensino", "institution", "school", "university"},
    "education_status": {"status academico", "situacao academica", "education status"},
    "education_end_date": {"conclusao", "data de conclusao", "ano de conclusao", "graduation date", "education end date"},
    "education_start_date": {"inicio", "data de inicio", "education start date"},
    "bio_summary_pt": {"resumo profissional", "resumo", "professional summary"},
    "bio_summary_en": {"resumo profissional em ingles", "english summary", "professional summary en"},
}

FIELD_LABEL_BY_NORMALIZED = {
    _label: _field
    for _field, _labels in FIELD_LABELS.items()
    for _label in _labels
}

FIELD_DISPLAY_LABELS = {
    "first_name": "Primeiro nome",
    "last_name": "Sobrenome",
    "full_name": "Nome completo",
    "birth_date": "Data de nascimento (DD/MM/AAAA)",
    "email_primary": "E-mail principal",
    "email_google": "E-mail secundário/Google",
    "phone_formatted": "Telefone com DDD",
    "phone_digits": "Telefone com DDD",
    "linkedin_url": "URL do LinkedIn",
    "github_url": "URL do GitHub",
    "city": "Cidade",
    "state": "Estado (UF)",
    "cep": "CEP",
    "country": "País",
    "work_model_preference": "Preferência de modalidade de trabalho",
    "education_degree": "Curso/formação",
    "education_institution": "Instituição de ensino",
    "education_status": "Situação da formação",
    "education_end_date": "Data de conclusão (MM/AAAA)",
    "education_start_date": "Data de início (MM/AAAA, opcional)",
    "birth_date_iso": "Data de nascimento em formato ISO",
    "phone_ddd": "DDD do telefone",
    "phone_number_only": "Número de telefone sem DDD",
    "cep_digits": "CEP com oito dígitos",
    "country_code": "Código do país",
    "gender": "Gênero (opcional)",
    "gender_code": "Código de gênero (opcional)",
    "pcd": "Pessoa com deficiência (sim/não, opcional)",
    "cnh": "Carteira de habilitação (opcional)",
    "marital_status": "Estado civil (opcional)",
    "experience_company": "Empresa da experiência profissional",
    "experience_role": "Cargo da experiência profissional",
    "experience_period": "Período da experiência profissional",
    "experience_start": "Início da experiência profissional",
    "experience_end": "Fim da experiência profissional",
    "experience_description": "Descrição da experiência profissional",
    "bio_summary_pt": "Resumo profissional em português",
    "bio_summary_en": "Resumo profissional em inglês",
}

# Exact field-bound prompts observed as accepted by pre-H14 v3 writers. This
# compatibility registry is intentionally not used for new writes. Unknown
# historical labels remain stored but are quarantined from operational reads.
LEGACY_INSTRUCTIVE_FIELD_LABELS = {
    "email_primary": {"tell us your email"},
}


def _normalize_label(label: str) -> str:
    return _normalize_text(label).strip(" :-_\t")


def _candidate_association_label(candidate_choices: Sequence[str]) -> str:
    """Canonical prompt for the one supported candidate-association action."""
    choices = tuple(sorted(set(candidate_choices)))
    candidates = ", ".join(choices)
    return f"Escolha __new_candidate__ ou informe um candidate_id existente: {candidates}"


def _request_label_matches(
    field_name: str, label: str, request: Mapping[str, Any], *,
    allow_legacy_custom: bool = False,
) -> bool:
    """Match a trusted current label, or a narrowly registered legacy prompt."""
    if not isinstance(label, str) or not _has_human_language_content(label):
        return False
    if field_name == "candidate_association":
        choices = request.get("candidate_choices")
        return (isinstance(choices, list) and bool(choices)
                and label == _candidate_association_label(choices))
    display = FIELD_DISPLAY_LABELS.get(field_name)
    accepted = {_normalize_label(value) for value in FIELD_LABELS.get(field_name, set())}
    if display:
        accepted.add(_normalize_label(display))
    normalized = _normalize_label(label)
    if normalized and normalized in accepted:
        return True
    legacy = LEGACY_INSTRUCTIVE_FIELD_LABELS.get(field_name, set())
    return allow_legacy_custom and bool(normalized) and normalized in legacy


def _request_has_operational_labels(request: Mapping[str, Any]) -> bool:
    """Whether stored labels can safely be presented as actual instructions."""
    fields = request.get("fields")
    if not isinstance(fields, list):
        return False
    return all(
        isinstance(item, Mapping)
        and _request_label_matches(
            item.get("field"), item.get("label"), request, allow_legacy_custom=True
        )
        for item in fields
    )


def _normalize_phone(value: str) -> tuple[str, str]:
    digits = re.sub(r"\D", "", value)
    if len(digits) in (12, 13) and digits.startswith("55"):
        digits = digits[2:]
    if len(digits) not in (10, 11):
        raise ValueError("Telefone deve conter DDD e 8 ou 9 dígitos")
    valid_ddds = {
        "11", "12", "13", "14", "15", "16", "17", "18", "19", "21", "22", "24",
        "27", "28", "31", "32", "33", "34", "35", "37", "38", "41", "42", "43",
        "44", "45", "46", "47", "48", "49", "51", "53", "54", "55", "61", "62",
        "63", "64", "65", "66", "67", "68", "69", "71", "73", "74", "75",
        "77", "79", "81", "82", "83", "84", "85", "86", "87", "88", "89", "91",
        "92", "93", "94", "95", "96", "97", "98", "99",
    }
    if digits[:2] not in valid_ddds:
        raise ValueError("DDD brasileiro inválido")
    formatted = f"({digits[:2]}) {digits[2:-4]}-{digits[-4:]}"
    return formatted, digits


def _read_resume_sections(text: str) -> Dict[str, str]:
    headings = {
        "resumo profissional": "bio_summary_pt",
        "professional summary": "bio_summary_en",
        "resumo profissional em ingles": "bio_summary_en",
        "resumo profissional em inglês": "bio_summary_en",
    }
    sections: Dict[str, list[str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        clean = line.strip().lstrip("#*-• ").strip()
        normalized = _normalize_label(clean)
        mapped = headings.get(normalized)
        if mapped:
            current = mapped
            sections.setdefault(current, [])
            # Support compact `RESUMO PROFISSIONAL: text` lines.
            if ":" in clean:
                body = clean.split(":", 1)[1].strip()
                if body:
                    sections[current].append(body)
            continue
        if current and (not clean or clean.isupper()):
            if clean and len(clean) < 80:
                current = None
            continue
        if current and clean:
            sections[current].append(clean)
    return {field_name: " ".join(lines).strip() for field_name, lines in sections.items() if lines}


def _extract_profile_data(text: str, pdf_path: str) -> tuple[Dict[str, Any], Dict[str, str]]:
    values: Dict[str, list[str]] = {}
    data: Dict[str, Any] = {
        "screening_defaults": {},
        "skill_ratings": {},
        "resume_pdf_path": pdf_path,
    }
    in_skills = False

    for line in text.splitlines():
        clean = line.strip().lstrip("-*• ").strip()
        if not clean:
            continue
        normalized_line = _normalize_label(clean)
        if normalized_line in {"competencias tecnicas", "technical skills", "skills"}:
            in_skills = True
            continue
        if normalized_line in {"experiencia profissional", "professional experience", "formacao academica", "education"}:
            in_skills = False
        if in_skills:
            rating_match = re.match(r"^([^:]{1,60})\s*:\s*(10|[1-9])\s*$", clean)
            if rating_match:
                data["skill_ratings"][rating_match.group(1).strip()] = int(rating_match.group(2))

        match = re.match(r"^([^:|]{2,70})\s*[:|]\s*(.+?)\s*$", clean)
        if not match:
            continue
        key = FIELD_LABEL_BY_NORMALIZED.get(_normalize_label(match.group(1)))
        if key:
            values.setdefault(key, []).append(match.group(2).strip())

    # Extract conventional contact tokens when a resume omits explicit labels.
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        for email in re.findall(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])", clean):
            key = "email_google" if re.search(r"google|gmail", clean, re.IGNORECASE) else "email_primary"
            values.setdefault(key, []).append(email)
        label_match = re.match(r"^([^:|]{2,70})\s*[:|]", clean)
        labeled_phone = bool(label_match and FIELD_LABEL_BY_NORMALIZED.get(_normalize_label(label_match.group(1))) in {"phone_formatted", "phone_digits"})
        if not labeled_phone:
            phones = re.finditer(r"(?<!\d)(?:\+?55\s*)?\(?\d{2}\)?[\s.-]*9?\d{4}[\s.-]?\d{4}(?!\d)", clean)
            values.setdefault("phone_formatted", []).extend(phone.group(0) for phone in phones)
        for site, field_name in (("linkedin.com/", "linkedin_url"), ("github.com/", "github_url")):
            if field_name not in values and site in clean.lower():
                match_url = re.search(r"https?://\S+", clean, re.IGNORECASE)
                if match_url:
                    values.setdefault(field_name, []).append(match_url.group(0).rstrip(".,);"))

    # Use only a single plausible header name; role headings and multiple candidates
    # are withheld for explicit completion instead of being selected silently.
    if "full_name" not in values:
        candidate_names = []
        role_terms = re.compile(r"\b(engineer|developer|desenvolvedor|desenvolvedora|software|senior|junior|pleno|staff|manager|gerente|analyst|analista|designer|architect|arquiteto|arquiteta|consultant|consultor|product|data scientist|devops|programmer|programador|specialist|especialista|coordinator|coordenador|coordenadora|intern|estagiario|estagiaria|estudante|full stack|frontend|backend|technical lead|tech lead)\b", re.I)
        generic_resume_labels = {"resume", "curriculo", "curriculum vitae", "curriculum", "cv"}
        for line in text.splitlines():
            clean = line.strip()
            if not clean:
                continue
            normalized = _normalize_label(clean)
            if normalized in {"resumo profissional", "professional summary", "experiencia profissional", "professional experience", "competencias tecnicas", "technical skills", "formacao academica", "education"}:
                break
            if (_normalize_label(clean) in generic_resume_labels or
                    re.match(r"^[^:|]{2,70}\s*[:|]", clean) or
                    re.search(r"[@/:\d]", clean) or role_terms.search(clean)):
                continue
            if len(clean.split()) >= 2:
                candidate_names.append(clean)
        if len(candidate_names) == 1:
            values.setdefault("full_name", []).append(candidate_names[0])
        elif len(candidate_names) > 1:
            values.setdefault("full_name", []).extend(candidate_names)

    section_values = _read_resume_sections(text)
    for key, value in section_values.items():
        values.setdefault(key, []).append(value)

    # Detect and withhold conflicting duplicate values for user confirmation.
    ambiguities: Dict[str, str] = {}
    for key, entries in values.items():
        unique = list(dict.fromkeys(item.strip() for item in entries if item.strip()))
        if len(unique) > 1:
            ambiguities[key] = "multiple_conflicting_values"
        elif unique:
            data[key] = unique[0]

    full_name = data.get("full_name")
    if full_name:
        parts = full_name.split()
        if len(parts) >= 2:
            if data.get("first_name") and data["first_name"].casefold() != parts[0].casefold():
                ambiguities["full_name"] = "conflicting_name_fields"
            if data.get("last_name") and data["last_name"].casefold() != parts[-1].casefold():
                ambiguities["full_name"] = "conflicting_name_fields"
            if "full_name" not in ambiguities:
                data.setdefault("first_name", parts[0])
                data.setdefault("last_name", parts[-1])
            else:
                data.pop("full_name", None)
                data.pop("first_name", None)
                data.pop("last_name", None)
        elif len(parts) > 2:
            ambiguities.setdefault("first_name", "name_requires_first_and_last_name_confirmation")
            ambiguities.setdefault("last_name", "name_requires_first_and_last_name_confirmation")

    raw_phone = data.get("phone_formatted")
    if raw_phone:
        try:
            formatted, digits = _normalize_phone(raw_phone)
            data["phone_formatted"] = formatted
            data["phone_digits"] = digits
        except ValueError:
            ambiguities["phone_formatted"] = "invalid_phone_format"
            data.pop("phone_formatted", None)
    if data.get("phone_digits") and not data.get("phone_formatted"):
        try:
            formatted, digits = _normalize_phone(data["phone_digits"])
            data["phone_formatted"] = formatted
            data["phone_digits"] = digits
        except ValueError:
            ambiguities["phone_digits"] = "invalid_phone_format"

    if data.get("birth_date"):
        try:
            value = data["birth_date"]
            parsed = date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else datetime.strptime(value, "%d/%m/%Y").date()
            data["birth_date"] = parsed.strftime("%d/%m/%Y")
        except ValueError:
            ambiguities["birth_date"] = "invalid_date_format_or_value"
            data.pop("birth_date", None)

    if data.get("cep"):
        cep_digits = re.sub(r"\D", "", data["cep"])
        if len(cep_digits) == 8:
            data["cep"] = f"{cep_digits[:5]}-{cep_digits[5:]}"
        else:
            ambiguities["cep"] = "invalid_cep_format"
            data.pop("cep", None)

    if data.get("state"):
        state = data["state"].strip().upper()
        if state in BRAZILIAN_UFS:
            data["state"] = state
        else:
            ambiguities["state"] = "invalid_brazilian_uf"
            data.pop("state", None)

    if data.get("email_primary") and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", data["email_primary"]):
        ambiguities["email_primary"] = "invalid_email_format"
        data.pop("email_primary", None)
    if data.get("email_google") and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", data["email_google"]):
        ambiguities["email_google"] = "invalid_email_format"
        data.pop("email_google", None)

    data["skill_ratings"] = {
        key: value for key, value in data["skill_ratings"].items()
        if isinstance(key, str) and 1 <= value <= 10
    }
    return data, ambiguities


def _validate_completion_value(field_name: str, value: Any) -> Any:
    content_check = _has_path_content if field_name == "resume_pdf_path" else _has_human_language_content
    if not isinstance(value, str) or not value.strip() or not content_check(value):
        raise ValueError("informe um valor de texto não vazio")
    value = value if field_name == "resume_pdf_path" else value.strip()
    if field_name in {"email_primary", "email_google"}:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("formato de e-mail inválido")
        local, domain = value.rsplit("@", 1)
        if not _has_identifier_content(local) or not _has_identifier_content(domain):
            raise ValueError("identificador e domínio do e-mail devem conter texto significativo")
    elif field_name == "birth_date":
        try:
            parsed = date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else datetime.strptime(value, "%d/%m/%Y").date()
        except ValueError as exc:
            raise ValueError("use uma data válida no formato DD/MM/AAAA ou AAAA-MM-DD") from exc
        value = parsed.strftime("%d/%m/%Y")
    elif field_name in {"phone_formatted", "phone_digits"}:
        try:
            formatted, digits = _normalize_phone(value)
        except ValueError as exc:
            raise ValueError("informe telefone brasileiro com DDD e 8 ou 9 dígitos") from exc
        return formatted if field_name == "phone_formatted" else digits
    elif field_name == "cep":
        digits = re.sub(r"\D", "", value)
        if len(digits) != 8:
            raise ValueError("CEP deve conter exatamente oito dígitos")
        value = f"{digits[:5]}-{digits[5:]}"
    elif field_name == "state":
        value = value.upper()
        if value not in BRAZILIAN_UFS:
            raise ValueError("informe uma das 27 UFs brasileiras")
    elif field_name in {"linkedin_url", "github_url"}:
        parsed = urlparse(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or not _has_identifier_content(parsed.hostname or "")):
            raise ValueError("informe URL completa iniciada por http:// ou https://")
    elif field_name in {"education_end_date", "education_start_date"}:
        if re.fullmatch(r"\d{2}/\d{4}", value):
            month, year = map(int, value.split("/"))
            if not 1 <= month <= 12 or year < 1:
                raise ValueError("informe uma data válida no formato MM/AAAA")
        elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
            try:
                datetime.strptime(value, "%d/%m/%Y")
            except ValueError as exc:
                raise ValueError("informe uma data válida no formato MM/AAAA ou DD/MM/AAAA") from exc
        else:
            raise ValueError("use o formato MM/AAAA ou DD/MM/AAAA")
    elif field_name not in REQUIRED_PROFILE_FIELDS:
        raise ValueError("campo não pode ser complementado por esta solicitação")
    return value


def _derive_name_fields(data: Dict[str, Any]) -> None:
    first = data.get("first_name")
    last = data.get("last_name")
    full = data.get("full_name")
    if first and last and not full:
        data["full_name"] = f"{first} {last}"
    elif full and not first and not last:
        parts = full.split()
        if len(parts) == 2:
            data["first_name"], data["last_name"] = parts


def _required_missing(data: Mapping[str, Any]) -> list[str]:
    return [field_name for field_name in REQUIRED_PROFILE_FIELDS if not data.get(field_name)]


def _request_fields(
    missing: Sequence[str],
    ambiguities: Mapping[str, str],
    conflicts: Sequence[str] = (),
) -> list[ProfileFieldRequest]:
    reasons = {field_name: "conflict" for field_name in conflicts}
    reasons.update({field_name: "ambiguous" for field_name in ambiguities})
    reasons.update({field_name: "missing" for field_name in missing if field_name not in reasons})
    name_parts = {"first_name", "last_name", "full_name"}
    if ambiguities.get("full_name") == "conflicting_name_fields":
        reasons["full_name"] = "conflict"
        reasons.pop("first_name", None)
        reasons.pop("last_name", None)
    if name_parts.issubset(reasons) and not any(name in ambiguities or name in conflicts for name in name_parts):
        # One complete-name answer is enough; _derive_name_fields validates and
        # splits it after submission, avoiding three redundant prompts.
        reasons.pop("first_name", None)
        reasons.pop("last_name", None)
    if "phone_formatted" in reasons or "phone_digits" in reasons:
        phone_reason = reasons.get("phone_formatted", reasons.get("phone_digits", "missing"))
        reasons.pop("phone_formatted", None)
        reasons.pop("phone_digits", None)
        reasons["phone_formatted"] = phone_reason
    ordered = [name for name in REQUIRED_PROFILE_FIELDS if name in reasons]
    ordered.extend(name for name in reasons if name not in ordered)
    if "phone_formatted" in reasons:
        ordered = [name for name in ordered if name not in {"phone_formatted", "phone_digits"}]
        ordered.append("phone_formatted")
    return [
        ProfileFieldRequest(
            field=name,
            label=FIELD_DISPLAY_LABELS.get(name, name),
            reason=reasons[name],
        )
        for name in ordered
    ]


def _source_fingerprint(txt_path: str, pdf_path: str) -> str:
    digest = hashlib.sha256()
    for path in (txt_path, pdf_path):
        with open(path, "rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
    return digest.hexdigest()


def _source_context_key(txt_path: str, pdf_path: str) -> str:
    """Return a non-reversible key for the resolved source-path context."""
    paths = []
    for value in (txt_path, pdf_path):
        resolved = str(Path(value).resolve())
        paths.append(resolved.casefold() if os.name == "nt" else resolved)
    material = "\0".join(paths).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _profile_version_identity(candidate_id: str, source_fingerprint: str) -> str:
    return ProfileCompletionStore.profile_version_key(candidate_id, source_fingerprint) or ""


def _file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def extract_candidate_profile(
    txt_path: Optional[str] = None,
    pdf_path: Optional[str] = None,
) -> CandidateProfilePartial:
    """Validate files and extract available profile data without requiring completeness."""
    resolved_txt = _resolve_existing_path(txt_path or "downloads/curriculo_texto.txt")
    resolved_pdf = _resolve_existing_path(pdf_path or "downloads/curriculo.pdf")
    text = verify_txt_file(resolved_txt)
    pdf_text = extract_pdf_text(resolved_pdf)
    data, ambiguities = _extract_profile_data(f"{text}\n{pdf_text}", resolved_pdf)

    _derive_name_fields(data)
    for field_name in list(data):
        if (field_name in REQUIRED_PROFILE_FIELDS and field_name not in {"resume_pdf_path"}) or field_name == "education_start_date":
            try:
                data[field_name] = _validate_completion_value(field_name, data[field_name])
            except ValueError:
                ambiguities[field_name] = "invalid_value_requires_correction"
                data.pop(field_name, None)
    # A phone is one user fact represented by two required contract fields.
    if data.get("phone_formatted"):
        data["phone_formatted"], data["phone_digits"] = _normalize_phone(data["phone_formatted"])
    if data.get("phone_digits") and not data.get("phone_formatted"):
        data["phone_formatted"], data["phone_digits"] = _normalize_phone(data["phone_digits"])

    return CandidateProfilePartial(
        data=data,
        missing_fields=_required_missing(data),
        ambiguous_fields=tuple(sorted(ambiguities)),
        source_txt_path=resolved_txt,
        source_pdf_path=resolved_pdf,
        source_fingerprint=_source_fingerprint(resolved_txt, resolved_pdf),
    )


def _profile_from_data(data: Mapping[str, Any]) -> CandidateProfile:
    safe_data = dict(data)
    try:
        return CandidateProfile.model_validate(safe_data)
    except ValidationError as exc:
        errors = {
            ".".join(str(part) for part in item.get("loc", ())): item.get("msg", "valor inválido")
            for item in exc.errors()
        }
        raise ProfileCompletionValidationError(errors) from None


def _raise_completion_request(
    store: ProfileCompletionStore,
    partial: CandidateProfilePartial,
    fields: Sequence[ProfileFieldRequest],
    request_id: Optional[str] = None,
    profile_identity: Optional[str] = None,
    intake_id: Optional[str] = None,
) -> None:
    source_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
    expected_identity = profile_identity or store.resolve_candidate_id(
        source_context, partial.source_fingerprint
    )
    existing = store.read_request(request_id) if request_id else store.find_pending(
        partial.source_fingerprint, expected_identity, source_context, intake_id
    )
    reusable = bool(
        existing
        and existing.get("status") == "awaiting_user"
        and existing.get("source_fingerprint") == partial.source_fingerprint
        and existing.get("profile_identity", expected_identity) == expected_identity
        and existing.get("source_context", source_context) == source_context
        and existing.get("intake_id") == intake_id
        and (request_id is None or existing.get("request_id") == request_id)
    )
    if not reusable:
        existing = None
    actual_id = existing.get("request_id") if existing else ""
    while not actual_id:
        candidate_id = str(uuid.uuid4())
        if store.read_request(candidate_id) is None:
            actual_id = candidate_id
    request = ProfileCompletionRequest(actual_id, "awaiting_user", tuple(fields))
    confirmed = []
    ignored = []
    validated_answers = {}
    if existing:
        confirmed = list(existing.get("confirmed_fields", ()))
        ignored = list(existing.get("ignored_fields", ()))
        validated_answers = dict(existing.get("validated_answers", {}))
    store.write_pending({
        "request_id": actual_id,
        "status": "awaiting_user",
        "txt_path": partial.source_txt_path,
        "pdf_path": partial.source_pdf_path,
        "source_fingerprint": partial.source_fingerprint,
        "profile_identity": expected_identity,
        "source_context": source_context,
        "intake_id": intake_id,
        "fields": request.to_dict()["fields"],
        "confirmed_fields": confirmed,
        "ignored_fields": ignored,
        "validated_answers": validated_answers,
    })
    raise ProfileCompletionRequired(request, intake_id=intake_id)


def _raise_candidate_association_request(
    store: ProfileCompletionStore,
    partial: CandidateProfilePartial,
    source_context: str,
    candidate_ids: Sequence[str],
) -> None:
    """Persist an explicit, resumable choice; contact/name never selects a candidate."""
    choices = tuple(sorted(set(candidate_ids)))
    existing = store.find_pending(partial.source_fingerprint, None, source_context)
    if existing and existing.get("request_kind") == "candidate_association":
        choices = tuple(existing.get("candidate_choices", choices))
        request_id = existing["request_id"]
    else:
        request_id = ""
    while not request_id:
        proposed = str(uuid.uuid4())
        if store.read_request(proposed) is None:
            request_id = proposed
    label = _candidate_association_label(choices)
    request = ProfileCompletionRequest(
        request_id, "awaiting_user",
        (ProfileFieldRequest("candidate_association", label, "identity_association"),),
    )
    store.write_pending({
        "request_id": request_id,
        "status": "awaiting_user",
        "request_kind": "candidate_association",
        "txt_path": partial.source_txt_path,
        "pdf_path": partial.source_pdf_path,
        "source_fingerprint": partial.source_fingerprint,
        "profile_identity": None,
        "source_context": source_context,
        "candidate_choices": list(choices),
        "fields": request.to_dict()["fields"],
        "confirmed_fields": [],
        "ignored_fields": [],
        "validated_answers": {},
    })
    raise ProfileCompletionRequired(request)


def _combine_partial_and_saved(
    partial: CandidateProfilePartial,
    saved: Mapping[str, Any],
    explicit: Optional[Mapping[str, Any]] = None,
) -> tuple[Dict[str, Any], list[str]]:
    explicit = dict(explicit or {})
    data = dict(partial.data)
    conflicts: list[str] = []
    for name, value in saved.items():
        if name in partial.ambiguous_fields and name not in explicit:
            conflicts.append(name)
        elif name in data and data[name] != value and name not in explicit:
            conflicts.append(name)
        elif name not in data or name in explicit:
            data[name] = value
    data.update(explicit)
    _derive_name_fields(data)
    if data.get("phone_formatted"):
        try:
            formatted, digits = _normalize_phone(data["phone_formatted"])
            data["phone_formatted"], data["phone_digits"] = formatted, digits
        except ValueError:
            pass
    elif data.get("phone_digits"):
        try:
            formatted, digits = _normalize_phone(data["phone_digits"])
            data["phone_formatted"], data["phone_digits"] = formatted, digits
        except ValueError:
            pass
    return data, sorted(set(conflicts))


def load_candidate_profile(
    txt_path: Optional[str] = None,
    pdf_path: Optional[str] = None,
    force_reload: bool = False,
    text_path: Optional[str] = None,
) -> CandidateProfile:
    """Load a complete profile or raise a structured, resumable user request."""
    store = ProfileCompletionStore()
    with store.transaction():
        return _load_candidate_profile_locked(store, txt_path, pdf_path, force_reload, text_path)


def start_candidate_intake(
    txt_path: Optional[str] = None,
    pdf_path: Optional[str] = None,
    *,
    candidate_id: Optional[str] = None,
) -> CandidateIntake:
    """Start an independent intake, optionally linking a verified candidate UUID.

    Each call creates and returns a fresh intake/candidate identity pair. The caller then uses
    load_candidate_intake() or resume_candidate_profile() to process that intake.
    Identical path/content never selects a candidate. Without an explicit
    candidate_id, the intake gets an isolated UUID.
    """
    partial = extract_candidate_profile(txt_path, pdf_path)
    source_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
    store = ProfileCompletionStore()
    with store.transaction():
        intake_id, created_candidate_id = store.create_intake(
            source_context, partial.source_fingerprint,
            partial.source_txt_path, partial.source_pdf_path, candidate_id,
        )
        return CandidateIntake(intake_id, created_candidate_id)


def get_candidate_intake(intake_id: str) -> CandidateIntake:
    """Return the stable candidate association for an existing intake after restart."""
    store = ProfileCompletionStore()
    intake = store.read_intake(intake_id)
    if not intake:
        raise ProfileCompletionContextError("unknown_intake")
    return CandidateIntake(intake_id, intake["candidate_id"])


def load_candidate_intake(intake_id: str) -> CandidateProfile:
    """Reload an existing intake by its opaque persisted ID; does not start a new one."""
    store = ProfileCompletionStore()
    with store.transaction():
        intake = store.read_intake(intake_id)
        if not intake:
            raise ProfileCompletionContextError("unknown_intake")
        return _load_candidate_profile_locked(
            store, intake["txt_path"], intake["pdf_path"], True, None,
            intake_id=intake_id,
        )


def _load_candidate_profile_locked(
    store: ProfileCompletionStore,
    txt_path: Optional[str],
    pdf_path: Optional[str],
    force_reload: bool,
    text_path: Optional[str],
    *,
    intake_id: Optional[str] = None,
) -> CandidateProfile:
    global _CACHED_PROFILE, _CACHED_PROFILE_KEY
    effective_txt = txt_path or text_path
    is_default_call = effective_txt is None and pdf_path is None
    resolved_txt = _resolve_existing_path(effective_txt or "downloads/curriculo_texto.txt")
    resolved_pdf = _resolve_existing_path(pdf_path or "downloads/curriculo.pdf")
    try:
        txt_stat, pdf_stat = os.stat(resolved_txt), os.stat(resolved_pdf)
    except OSError:
        # Preserve the ingestion layer's specific missing/unreadable file errors.
        partial = extract_candidate_profile(effective_txt, pdf_path)
        raise AssertionError("unreachable")
    partial_fingerprint = _source_fingerprint(resolved_txt, resolved_pdf)
    answers_fingerprint = _file_digest(str(store.answers_path)) if store.answers_path.exists() else None
    cache_key = (
        str(store.root.resolve()),
        resolved_txt, partial_fingerprint,
        resolved_pdf,
        answers_fingerprint,
    )
    if is_default_call and _CACHED_PROFILE is not None and not force_reload and _CACHED_PROFILE_KEY == cache_key:
        return _CACHED_PROFILE.model_copy(deep=True)

    partial = extract_candidate_profile(effective_txt, pdf_path)
    source_context = _source_context_key(resolved_txt, resolved_pdf)
    if intake_id is not None:
        intake = store.read_intake(intake_id)
        if (not intake or intake.get("source_context") != source_context
                or intake.get("resume_revision") != partial.source_fingerprint):
            raise ProfileCompletionContextError("intake_source_mismatch")
        expected_identity = intake["candidate_id"]
    else:
        try:
            expected_identity = store.resolve_candidate_id(source_context, partial.source_fingerprint)
        except _CandidateAssociationRequired as association:
            _raise_candidate_association_request(
                store, partial, source_context, association.candidate_ids
            )
    pending = store.find_pending(
        partial.source_fingerprint, expected_identity, source_context, intake_id
    )
    completion_identity = expected_identity
    saved = store.read_answers(completion_identity)
    decisions = store.read_decisions(completion_identity, partial.source_fingerprint)
    confirmed = set(pending.get("confirmed_fields", ())) if pending else set()
    explicit_for_conflict = {
        name: saved[name] for name in (confirmed | {
            field for field, state in decisions.items() if state == "corrected"
        }) if name in saved
    }
    data, conflicts = _combine_partial_and_saved(partial, saved, explicit_for_conflict)
    missing = _required_missing(data)
    ignored_fields = (set(pending.get("ignored_fields", ())) if pending else set()) | {
        field for field, state in decisions.items() if state == "ignored"
    }
    unresolved_ambiguities = set(partial.ambiguous_fields) - set(explicit_for_conflict) - ignored_fields
    if missing or conflicts or unresolved_ambiguities:
        fields = _request_fields(missing, {name: "ambiguous" for name in unresolved_ambiguities}, conflicts)
        _raise_completion_request(
            store, partial, fields, pending.get("request_id") if pending else None,
            expected_identity, intake_id,
        )

    profile = _profile_from_data(data)
    if pending:
        store.clear_pending(pending.get("request_id"))
    if is_default_call:
        _CACHED_PROFILE = profile.model_copy(deep=True)
        _CACHED_PROFILE_KEY = cache_key
    return profile


def resume_candidate_profile(
    request_id: str, answers: Mapping[str, Any], *, intake_id: Optional[str] = None
) -> CandidateProfile:
    """Validate supplied answers, persist them securely, and resume profile completion."""
    store = ProfileCompletionStore()
    with store.transaction():
        return _resume_candidate_profile_locked(store, request_id, answers, intake_id=intake_id)


def _resume_candidate_profile_locked(
    store: ProfileCompletionStore, request_id: str, answers: Mapping[str, Any],
    *, intake_id: Optional[str] = None,
) -> CandidateProfile:
    pending = store.read_request(request_id)
    if not pending or pending.get("request_id") != request_id:
        raise ProfileCompletionContextError("unknown_request")
    request_intake_id = pending.get("intake_id")
    if intake_id is not None and request_intake_id != intake_id:
        raise ProfileCompletionContextError("intake_identity_mismatch")
    if request_intake_id is not None:
        intake = store.read_intake(request_intake_id)
        if (not intake or intake.get("candidate_id") != pending.get("profile_identity")
                or intake.get("source_context") != pending.get("source_context")
                or intake.get("resume_revision") != pending.get("source_fingerprint")):
            raise ProfileCompletionContextError("intake_identity_mismatch")
    if pending.get("status") == "completed":
        txt_path, pdf_path = pending.get("txt_path"), pending.get("pdf_path")
        partial = extract_candidate_profile(txt_path, pdf_path)
        actual_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
        if pending.get("request_kind") == "candidate_association":
            if (partial.source_fingerprint != pending.get("source_fingerprint")
                    or actual_context != pending.get("source_context")):
                raise ProfileCompletionContextError("completed_association_source_changed")
            candidate_id = store.resolve_candidate_id(actual_context, partial.source_fingerprint)
            if candidate_id != pending.get("associated_candidate_id"):
                raise ProfileCompletionContextError("completed_association_identity_changed")
            return _load_candidate_profile_locked(store, txt_path, pdf_path, True, None)
        candidate_id = (
            intake["candidate_id"] if request_intake_id is not None
            else store.resolve_candidate_id(actual_context, partial.source_fingerprint)
        )
        if (partial.source_fingerprint != pending.get("source_fingerprint")
                or actual_context != pending.get("source_context")
                or candidate_id != pending.get("profile_identity")):
            raise ProfileCompletionContextError("completed_request_source_changed")
        # A client retry after a post-commit acknowledgement failure is read-only.
        return _load_candidate_profile_locked(
            store, txt_path, pdf_path, True, None, intake_id=request_intake_id
        )
    if pending.get("status") != "awaiting_user":
        raise ProfileCompletionContextError("request_not_pending")

    txt_path = pending.get("txt_path")
    pdf_path = pending.get("pdf_path")
    partial = extract_candidate_profile(txt_path, pdf_path)
    actual_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
    if (partial.source_fingerprint != pending.get("source_fingerprint")
            or pending.get("source_context", actual_context) != actual_context):
        # Expire the old capability. A changed source gets a new random profile identity.
        store.set_request_status(request_id, "expired")
        return _load_candidate_profile_locked(store, txt_path, pdf_path, True, None)
    if pending.get("request_kind") == "candidate_association":
        if set(answers) != {"candidate_association"}:
            raise ProfileCompletionValidationError({
                str(name): "campo não solicitado" for name in answers
                if name != "candidate_association"
            } or {"candidate_association": "associação explícita necessária"})
        selection = answers.get("candidate_association")
        candidate_choices = set(pending.get("candidate_choices", ()))
        if not isinstance(selection, str) or (
                selection != "__new_candidate__" and selection not in candidate_choices):
            raise ProfileCompletionValidationError({
                "candidate_association": "selecione um candidate_id listado ou __new_candidate__"
            })
        candidate_id = store.associate_candidate_revision(
            actual_context, partial.source_fingerprint,
            None if selection == "__new_candidate__" else selection,
        )
        store.bind_request_candidate(request_id, candidate_id)
        store.set_request_status(request_id, "completed")
        return _load_candidate_profile_locked(store, txt_path, pdf_path, True, None)
    expected_identity = (
        store.read_intake(request_intake_id)["candidate_id"] if request_intake_id is not None
        else store.resolve_candidate_id(actual_context, partial.source_fingerprint)
    )
    completion_identity = pending.get("profile_identity")
    if not completion_identity or completion_identity != expected_identity:
        store.set_request_status(request_id, "invalidated")
        raise ProfileCompletionContextError("profile_identity_mismatch")
    completion_storage_key = completion_identity
    saved = store.read_answers(completion_storage_key)
    validated_answers = dict(pending.get("validated_answers", {}))
    saved.update(validated_answers)
    conflicts_from_source = [
        name for name, value in saved.items()
        if name in partial.data and partial.data[name] != value
    ]

    requested_fields = {item.get("field") for item in pending.get("fields", ())}
    if "phone_formatted" in requested_fields:
        requested_fields.add("phone_digits")
    allowed = requested_fields
    errors: Dict[str, str] = {}
    validated: Dict[str, Any] = {}
    ignored_fields = set(pending.get("ignored_fields", ()))
    decision_updates: Dict[str, str] = {}
    for name, value in answers.items():
        if name not in allowed:
            errors[str(name)] = "campo não solicitado"
            continue
        if value == "__ignore__" and name not in REQUIRED_PROFILE_FIELDS:
            ignored_fields.add(name)
            decision_updates[name] = "ignored"
            continue
        try:
            validated[name] = _validate_completion_value(name, value)
            if name in partial.ambiguous_fields or name in conflicts_from_source:
                decision_updates[name] = "corrected"
        except ValueError as exc:
            errors[name] = str(exc)
    if errors:
        raise ProfileCompletionValidationError(errors)
    for name in ignored_fields:
        saved.pop(name, None)

    # A single phone answer satisfies both required phone representations.
    if "phone_formatted" in validated and "phone_digits" in validated:
        formatted_input = _normalize_phone(validated["phone_formatted"])[1]
        digits_input = _normalize_phone(validated["phone_digits"])[1]
        if formatted_input != digits_input:
            raise ProfileCompletionValidationError({"phone_formatted": "telefone informado em campos relacionados não corresponde"})
    phone_value = validated.get("phone_formatted", validated.get("phone_digits"))
    if phone_value:
        try:
            formatted, digits = _normalize_phone(phone_value)
            validated["phone_formatted"] = formatted
            validated["phone_digits"] = digits
        except ValueError as exc:
            raise ProfileCompletionValidationError({"phone_formatted": str(exc)}) from None

    # Responses explicitly supplied for conflicting/ambiguous fields are confirmations.
    for name in conflicts_from_source:
        if name not in validated:
            continue
    saved.update(validated)
    if "full_name" in validated:
        saved.pop("first_name", None)
        saved.pop("last_name", None)
        partial_data = dict(partial.data)
        partial_data.pop("first_name", None)
        partial_data.pop("last_name", None)
        partial = CandidateProfilePartial(
            data=partial_data, missing_fields=partial.missing_fields,
            ambiguous_fields=partial.ambiguous_fields,
            source_txt_path=partial.source_txt_path, source_pdf_path=partial.source_pdf_path,
            source_fingerprint=partial.source_fingerprint,
        )
    data, conflicts = _combine_partial_and_saved(partial, saved, explicit=validated)

    full = data.get("full_name", "").split()
    if full and ((data.get("first_name") and data["first_name"].casefold() != full[0].casefold()) or
                 (data.get("last_name") and data["last_name"].casefold() != full[-1].casefold())):
        raise ProfileCompletionValidationError({"full_name": "nome completo diverge dos campos de nome; informe o nome correto"})

    # Invalid curriculum values remain questions; explicit user answers replace them.
    confirmed_fields = set(pending.get("confirmed_fields", ()))
    confirmed_fields.update(validated)
    confirmed_fields.update(ignored_fields)
    ambiguities = {name: "ambiguous" for name in partial.ambiguous_fields if name not in confirmed_fields}
    missing = _required_missing(data)
    fields = _request_fields(missing, ambiguities, [name for name in conflicts if name not in validated])

    if fields:
        # Values are stored in encrypted answer and request records; they never enter logs.
        store.set_request_status(request_id, "resumed")
        store.write_answers(saved, completion_storage_key)
        if decision_updates:
            store.write_decisions(completion_storage_key, partial.source_fingerprint, decision_updates)
        validated_answers.update(validated)
        current_pending = dict(pending)
        current_pending["confirmed_fields"] = sorted(confirmed_fields)
        current_pending["ignored_fields"] = sorted(ignored_fields)
        current_pending["source_fingerprint"] = partial.source_fingerprint
        current_pending["source_context"] = actual_context
        current_pending["profile_identity"] = completion_identity
        current_pending["validated_answers"] = validated_answers
        current_pending["fields"] = ProfileCompletionRequest(
            request_id, "awaiting_user", tuple(fields)
        ).to_dict()["fields"]
        store.write_pending(current_pending)
        _raise_completion_request(
            store, partial, fields, request_id, completion_identity,
            intake_id=request_intake_id,
        )

    profile = _profile_from_data(data)
    store.write_answers(saved, completion_storage_key)
    store.write_decisions(completion_storage_key, partial.source_fingerprint, decision_updates)
    store.clear_pending(request_id)
    clear_cache()
    return profile


def get_profile_decisions(
    txt_path: Optional[str] = None, pdf_path: Optional[str] = None
) -> Dict[str, str]:
    """Return durable decision states for this source without exposing stored values."""
    partial = extract_candidate_profile(txt_path, pdf_path)
    store = ProfileCompletionStore()
    with store.transaction():
        source_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
        try:
            candidate_id = store.resolve_candidate_id(source_context, partial.source_fingerprint)
        except _CandidateAssociationRequired as association:
            _raise_candidate_association_request(store, partial, source_context, association.candidate_ids)
        decisions = store.read_decisions(candidate_id, partial.source_fingerprint)
        pending = store.find_pending(partial.source_fingerprint, candidate_id, source_context)
    if pending:
        for item in pending.get("fields", ()):
            decisions.setdefault(item.get("field"), "pending")
    return decisions


def review_profile_decision(
    field_name: str, txt_path: Optional[str] = None, pdf_path: Optional[str] = None
) -> CandidateProfile:
    """Explicitly reopen a resolved field so the user can review or change it."""
    partial = extract_candidate_profile(txt_path, pdf_path)
    store = ProfileCompletionStore()
    source_context = _source_context_key(partial.source_txt_path, partial.source_pdf_path)
    with store.transaction():
        try:
            candidate_id = store.resolve_candidate_id(source_context, partial.source_fingerprint)
        except _CandidateAssociationRequired as association:
            _raise_candidate_association_request(store, partial, source_context, association.candidate_ids)
        store.clear_decision(candidate_id, field_name)
        store.clear_answer(candidate_id, field_name)
        pending = store.find_pending(partial.source_fingerprint, candidate_id, source_context)
        if pending:
            pending["confirmed_fields"] = [
                name for name in pending.get("confirmed_fields", ()) if name != field_name
            ]
            pending["ignored_fields"] = [
                name for name in pending.get("ignored_fields", ()) if name != field_name
            ]
            store.write_pending(pending)
        clear_cache()
        return _load_candidate_profile_locked(store, txt_path, pdf_path, True, None)


def _current_pending_request(request_id: Optional[str] = None) -> ProfileCompletionRequest:
    store = ProfileCompletionStore()
    pending = store.read_request(request_id) if request_id else store.read_pending()
    if not pending:
        raise ProfileValidationError("Pending completion request is unavailable")
    return ProfileCompletionRequest(
        pending["request_id"], pending["status"],
        tuple(ProfileFieldRequest(**item) for item in pending.get("fields", ())),
    )


def load_candidate_profile_interactively(
    txt_path: Optional[str] = None,
    pdf_path: Optional[str] = None,
    *,
    input_fn=input,
    output_fn=print,
) -> CandidateProfile:
    """Prompt for structured missing fields; cancellation keeps the request resumable."""
    try:
        return load_candidate_profile(txt_path, pdf_path)
    except ProfileCompletionRequired as pending:
        request = pending.request

    while True:
        output_fn("Informações necessárias para completar o perfil:")
        answers: Dict[str, Any] = {}
        for field in request.fields:
            while True:
                try:
                    choices = ":ignore, :cancel" if field.field not in REQUIRED_PROFILE_FIELDS else ":cancel"
                    raw = input_fn(f"{field.label} (ou {choices}): ")
                except (EOFError, KeyboardInterrupt):
                    raise ProfileCompletionCancelled(request.request_id) from None
                if raw.strip().casefold() in {":cancel", ":cancelar", ":q"}:
                    raise ProfileCompletionCancelled(request.request_id)
                if field.field == "candidate_association":
                    answers[field.field] = raw.strip()
                    break
                try:
                    if field.field not in REQUIRED_PROFILE_FIELDS and raw.strip().casefold() in {":ignore", ":ignorar"}:
                        answers[field.field] = "__ignore__"
                        break
                    answers[field.field] = _validate_completion_value(field.field, raw)
                    break
                except ValueError as exc:
                    output_fn(f"Valor inválido para {field.label}: {exc}")
        try:
            return resume_candidate_profile(request.request_id, answers)
        except ProfileCompletionRequired as pending:
            request = pending.request
        except ProfileCompletionValidationError:
            output_fn("As informações relacionadas não são consistentes. Revise os campos solicitados.")
            request = _current_pending_request(request.request_id)


def main() -> int:
    """Run local profile completion; this entry point never contacts external services."""
    try:
        profile = load_candidate_profile_interactively()
    except ProfileCompletionCancelled:
        print("Complementação pausada; a solicitação pode ser retomada.")
        return 2
    except CandidateProfileError:
        print("Não foi possível carregar o perfil. Verifique os arquivos e tente novamente.")
        return 1
    print("Perfil completo e validado.")
    return 0


# ==============================================================================
# Screening Questions Resolution Engine
# ==============================================================================

def _normalize_text(text: str) -> str:
    """Normaliza texto removendo acentos, caracteres especiais e espaços repetidos."""
    if not isinstance(text, str):
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_text = nfkd.encode("ASCII", "ignore").decode("utf-8").lower()
    clean = re.sub(r"[^a-z0-9\s]", " ", ascii_text)
    return " ".join(clean.split())


def _is_legal_screening_key(key: str) -> bool:
    return (key.startswith("work_auth_") or key in {
        "criminal_record", "employment_lawsuit", "compliance"
    })


def _classify_legal_response(value: Any, key: Optional[str] = None) -> str:
    """Classify only explicit, whole-answer legal declarations; never infer."""
    if not isinstance(value, str) or not _has_human_language_content(value):
        return "invalid"
    normalized = _normalize_text(value)
    if not normalized:
        return "invalid"
    tokens = set(normalized.split())
    positive = tokens.intersection({"yes", "sim"})
    negative = tokens.intersection({"no", "nao"})
    if positive and negative:
        return "contradictory"
    if normalized in {"yes", "sim"}:
        return "positive"
    if normalized in {"no", "nao"}:
        return "negative"
    if normalized in {
        "i dont know", "dont know", "unknown", "unsure", "not sure",
        "nao sei", "desconheco", "nao tenho certeza", "prefiro nao informar",
    }:
        return "unknown"

    # A direct first-person declaration is usable only when the keyed fact and
    # jurisdiction/category agree exactly. Generic prose is insufficient.
    positive_phrases = {
        "work_auth_br": {
            "i am authorized to work in brazil", "i am legally authorized to work in brazil",
            "sou autorizado a trabalhar no brasil", "sou legalmente autorizado a trabalhar no brasil",
            "tenho autorizacao para trabalhar no brasil",
        },
        "work_auth_us": {"i am authorized to work in the united states", "i am legally authorized to work in the united states"},
        "work_auth_uk": {"i am authorized to work in the united kingdom", "i am legally authorized to work in the united kingdom"},
        "work_auth_ca": {"i am authorized to work in canada", "i am legally authorized to work in canada"},
        "work_auth_au": {"i am authorized to work in australia", "i am legally authorized to work in australia"},
        "criminal_record": {"i have a criminal record", "i have a criminal conviction", "tenho antecedentes criminais"},
        "employment_lawsuit": {"i have an employment lawsuit", "i have a labor lawsuit", "tenho processo trabalhista"},
        "compliance": {"i comply with the policy", "i am compliant with the policy", "estou em conformidade com a politica"},
    }
    negative_phrases = {
        "work_auth_br": {
            "i am not authorized to work in brazil", "i am not legally authorized to work in brazil",
            "nao sou autorizado a trabalhar no brasil", "nao tenho autorizacao para trabalhar no brasil",
        },
        "work_auth_us": {"i am not authorized to work in the united states"},
        "work_auth_uk": {"i am not authorized to work in the united kingdom"},
        "work_auth_ca": {"i am not authorized to work in canada"},
        "work_auth_au": {"i am not authorized to work in australia"},
        "criminal_record": {"i do not have a criminal record", "i have no criminal record", "nao tenho antecedentes criminais"},
        "employment_lawsuit": {"i do not have an employment lawsuit", "i have no employment lawsuit", "nao tenho processo trabalhista"},
        "compliance": {"i do not comply with the policy", "i am not compliant with the policy", "nao estou em conformidade com a politica"},
    }
    if key and normalized in positive_phrases.get(key, set()):
        return "positive"
    if key and normalized in negative_phrases.get(key, set()):
        return "negative"
    return "insufficient"


def _screening_value_or_default(value: Any, default: str, *, legal_key: Optional[str] = None) -> str:
    """Return only a meaningful textual answer; invalid persisted values fail closed."""
    if legal_key is not None:
        return value if _classify_legal_response(value, legal_key) in {"positive", "negative"} else default
    if isinstance(value, str) and value.strip() and _has_human_language_content(value):
        return value
    return default


def get_screening_answer(question_text: str, default: str = "") -> str:
    """
    Resolve respostas determinísticas para perguntas eliminatórias (screening questions).
    Aplica ordem estrita de precedência para evitar falso-positivos por sobreposição de termos.
    """
    if not isinstance(question_text, str) or not question_text.strip():
        return default

    q = _normalize_text(question_text)
    if not q:
        return default

    # Legal answers use closed, whole-question templates. Unrecognized tokens,
    # subquestions, jurisdictions, negation and conditions cannot reach lookup.
    legal_signal = re.search(
        r"\b(authorized|authorization|authorisation|right to work|work permit|"
        r"legal(?:ly)? permitted|autorizac\w*|autorizad\w*|permiss\w* de trabalho|"
        r"criminal|conviction|convicted|antecedent\w*|"
        r"condenac\w*|processo trabalhista|acao trabalhista|reclamac\w* trabalhista|"
        r"employment lawsuit|labor lawsuit|labor claim|compliance|conformidade|"
        r"comply|lawsuit|criminal history|criminal record)\b",
        q,
    )
    if legal_signal:
        legal_answer_key = None
        work_auth_patterns = {
            "work_auth_br": (
                r"(are you (legally )?authorized to work in (the )?(brazil|brasil)|"
                r"do you have (the )?(legal )?right to work in (the )?(brazil|brasil)|"
                r"do you have (legal )?authorization to work in (the )?(brazil|brasil)|"
                r"voce (esta )?(legalmente )?autorizado a trabalhar no brasil|"
                r"voce tem (autorizacao legal|autorizacao|permissao de trabalho) para trabalhar no brasil|"
                r"voce possui permissao de trabalho no brasil)"
            ),
            "work_auth_us": (
                r"(are you (legally )?authorized to work in (the )?(united states|usa|u s a)|"
                r"do you have (the )?(legal )?right to work in (the )?(united states|usa|u s a)|"
                r"do you have (legal )?authorization to work in (the )?(united states|usa|u s a))"
            ),
            "work_auth_uk": (
                r"(are you (legally )?authorized to work in (the )?(united kingdom|uk)|"
                r"do you have (the )?(legal )?right to work in (the )?(united kingdom|uk))"
            ),
            "work_auth_ca": (
                r"(are you (legally )?authorized to work in canada|"
                r"do you have (the )?(legal )?right to work in canada)"
            ),
            "work_auth_au": (
                r"(are you (legally )?authorized to work in australia|"
                r"do you have (the )?(legal )?right to work in australia)"
            ),
        }
        for key, pattern in work_auth_patterns.items():
            if re.fullmatch(pattern, q):
                legal_answer_key = key
                break

        exact_templates = (
            (r"(have you ever had a criminal conviction|do you have (a )?(criminal record|criminal history)|"
             r"have you ever been convicted of a crime|voce (tem|possui) antecedentes criminais|"
             r"voce tem condenacoes criminais)", "criminal_record"),
            (r"(do you have (an )?(employment|labor) lawsuit|do you have any employment claims|"
             r"voce tem processo trabalhista|voce tem acao trabalhista|voce possui reclamacao trabalhista)",
             "employment_lawsuit"),
            (r"(any compliance declaration|are you compliant with policy|do you comply with policy|"
             r"any compliance issues|alguma declaracao de conformidade|voce declara conformidade|"
             r"voce esta em conformidade com a politica)", "compliance"),
        )
        if legal_answer_key is None:
            for pattern, key in exact_templates:
                if re.fullmatch(pattern, q):
                    legal_answer_key = key
                    break
        if legal_answer_key is None:
            return default
        try:
            legal_profile = load_candidate_profile()
        except (ProfileCompletionRequired, ProfileValidationError):
            return default
        legal_value = legal_profile.screening_defaults.get(legal_answer_key)
        return _screening_value_or_default(legal_value, default, legal_key=legal_answer_key)

    # Resolve declarations by both fact type and explicit jurisdiction.
    selected = None
    if re.search(r"\b(criminal record|criminal history|criminal conviction|convicted|anteced\w* crim\w*|condenacao criminal|condenado criminalmente)\b", q):
        selected = "criminal_record"
    elif re.search(r"\b(employment lawsuit|labor lawsuit|labor claim|employment claim|processo trabalhista|acao trabalhista|reclamacao trabalhista)\b", q):
        selected = "employment_lawsuit"
    elif re.search(r"\b(work authorization|authorization to work|right to work|authorized to work|legally authorized|autorizacao\w*|legalmente autorizado a trabalhar|permissao de trabalho)\b", q):
        if re.search(r"\b(brazil|brasil)\b", q):
            selected = "work_auth_br"
        elif re.search(r"\b(united states|usa|u s a|united kingdom|uk|canada|australia)\b", q):
            jurisdictions = {
                "us": ("united states", "usa", "u s a"),
                "uk": ("united kingdom", "uk"), "ca": ("canada",), "au": ("australia",),
            }
            selected = next((f"work_auth_{code}" for code, words in jurisdictions.items()
                             if any(word in q for word in words)), None)
    if (re.search(r"\b(work authorization|authorization to work|right to work|authorized to work|legally authorized|autorizacao\w*|autorizado a trabalhar|legalmente autorizado a trabalhar|permissao de trabalho)\b", q)
            and selected is None):
        return default

    remote_terms = re.search(r"\b(remote|remotely|home office|remoto|remota)\b", q)
    availability_terms = re.search(r"\b(available|availability|start|disponibilidade|inicio|days|dias)\b", q)
    explicit_remote_acceptance = re.search(r"\b(open to|can you work|willing to|aceita trabalhar|pode trabalhar|disposto a trabalhar)\b", q)
    if remote_terms and availability_terms and not explicit_remote_acceptance:
        return default

    # Ordered categories prevent generic availability matches from shadowing work mode,
    # notice-period, relocation, or legal authorization questions. Answers are facts:
    # only explicit values in the validated profile may answer them.
    patterns = (
        ("relocation", r"\b(muda\w*|mudanca\w*|relocat\w*|residir fora|transferenc\w*)\b"),
        ("notice_period_serving", r"\b(cumprindo aviso previo|currently on notice|currently serving notice|serving notice|working notice)\b"),
        ("availability_days", r"\b(how many days|quantos dias|dias para inicio|days notice)\b"),
        ("availability", r"\b(disponibilidade imediata|inicio imediato|available to start|availability to start|when can you start)\b"),
        ("work_model", r"\b(remoto|remota|home office|teletrabalho|modalidade|modelo de trabalho|remote|remotely|work model)\b"),
        ("work_auth_br", r"\b(autorizacao para trabalhar|autorizado a trabalhar|permissao de trabalho|work authorization|legally authorized|right to work)\b"),
        ("compliance", r"\b(compliance|conformidade)\b"),
        ("travel", r"\b(viag\w*|travel\w*|deslocament\w*)\b"),
        ("salary_usd_monthly", r"\b(usd|dolar\w*|dollar\w*|monthly rate|annual rate)\b"),
        ("salary_pj_hourly", r"\b(hourly|por hora|taxa horaria)\b"),
        ("salary", r"\b(salari\w*|salary|pretens\w*|remuner\w*|ganhar|earn|compensation|hourly|valor hora)\b"),
        ("has_company_registration", r"\b(cnpj|empresa aberta|company registered|registered company)\b"),
        ("contract_type", r"\b(clt|pj|cnpj|contract type|employment type)\b"),
        ("english_level", r"\b(ingles|english|idioma\w*|cefr)\b"),
        ("cnh", r"\b(cnh|habilitac\w*|carteira de motorista|driver license|driver s license|driving license)\b"),
        ("pcd", r"\b(pcd|deficienc\w*|disability|disabled)\b"),
        ("job_source", r"\b(onde viu|onde encontrou|como soube|job source|how did you hear|where did you find)\b"),
    )
    if selected is None:
        selected = next((key for key, pattern in patterns if re.search(pattern, q)), None)
    if selected is None and "notice period" in q and "days" in q:
        selected = "availability_days"
    if selected is None and "disponibilidade" in q and ("inicio" in q or "start" in q):
        selected = "availability"
    if not selected:
        return default
    try:
        profile = load_candidate_profile()
        defaults = profile.screening_defaults
    except (ProfileCompletionRequired, ProfileValidationError):
        return default
    if selected == "work_model" and re.search(r"\b(are you open|can you work|aceita trabalhar|pode trabalhar)\b", q):
        selected = "remote_work_acceptance"
    if selected == "english_level" and re.search(r"\b(leitur\w*|reading)\b", q):
        selected = "english_reading"
    if selected == "english_level" and "cefr" in q:
        selected = "english_cefr"
    answer = defaults.get(selected)
    if selected == "work_model" and _screening_value_or_default(answer, "") == "":
        answer = profile.work_model_preference
    return _screening_value_or_default(answer, default)


# ==============================================================================
# Technology Rating Matrix Engine
# ==============================================================================

def _normalize_tech_name(name: str) -> str:
    """Normaliza nome de tecnologia para lookup consistente."""
    if not isinstance(name, str):
        return ""
    nfkd = unicodedata.normalize("NFKD", name)
    cleaned = "".join(c for c in nfkd if not unicodedata.combining(c))
    cleaned = cleaned.lower().strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def get_technology_rating(tech_name: str) -> int:
    """
    Retorna avaliação de proficiência técnica na escala 1 a 10 (1 <= rating <= 10).
    Aplica resolução de aliases, insensibilidade a caixa/espaços e fallback seguro.
    """
    if not isinstance(tech_name, str):
        return 1
    t = _normalize_tech_name(tech_name)
    if not t:
        return 1

    try:
        profile = load_candidate_profile()
    except ProfileCompletionRequired:
        return 1
    ratings = profile.skill_ratings

    # 1. Direct lookup in ratings dictionary
    normalized_ratings = {_normalize_tech_name(key): value for key, value in ratings.items()}
    if t in normalized_ratings:
        return max(1, min(10, int(normalized_ratings[t])))

    # 2. Canonical alias lookup (explicit normalized keys only).
    if t in TECH_ALIASES:
        canonical = TECH_ALIASES[t]
        if canonical in normalized_ratings:
            return max(1, min(10, int(normalized_ratings[canonical])))

    # 3. Tokenize words (alphanumeric plus # + .)
    if t in {"java script", "javascript"}:
        for key in ("javascript", "js"):
            if key in normalized_ratings:
                return max(1, min(10, int(normalized_ratings[key])))

    # 5. Default score for unknown / unlisted technology
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
