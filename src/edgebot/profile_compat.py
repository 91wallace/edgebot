"""Compatibility boundary for profile parsing, validation, and local storage."""

from __future__ import annotations

from typing import Any

from edgebot import profile_engine as _profile_engine


REQUIRED_FIELDS = frozenset(_profile_engine.REQUIRED_PROFILE_FIELDS)


def protect_local_data(payload: bytes) -> bytes:
    return _profile_engine._protect_local_data(payload)


def unprotect_local_data(payload: bytes) -> bytes:
    return _profile_engine._unprotect_local_data(payload)


def extract_resume_pdf(pdf_path: str, source_name: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Return candidate facts and extraction ambiguities from a PDF resume."""
    text = _profile_engine.extract_pdf_text(pdf_path)
    data, ambiguities = _profile_engine._extract_profile_data(text, source_name)
    _profile_engine._derive_name_fields(data)
    return data, ambiguities


def validate_skill_ratings(value: Any) -> dict[str, int]:
    return _profile_engine.CandidateProfile.validate_skill_ratings(value)


def validate_required_field(field: str, value: str) -> str:
    return _profile_engine._validate_completion_value(field, value)


def has_readable_text(value: str) -> bool:
    return _profile_engine._has_human_language_content(value)
