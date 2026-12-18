"""Compatibility boundary for the M1 profile implementation used by M2.

Keep all M1 implementation details behind these functions. M1's public v3
storage format and APIs remain owned by candidate_profile.py and are untouched.
"""

from __future__ import annotations

from typing import Any

import candidate_profile as _m1


REQUIRED_FIELDS = frozenset(_m1.REQUIRED_PROFILE_FIELDS)


def protect_local_data(payload: bytes) -> bytes:
    return _m1._protect_local_data(payload)


def unprotect_local_data(payload: bytes) -> bytes:
    return _m1._unprotect_local_data(payload)


def extract_resume_pdf(pdf_path: str, source_name: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Return candidate facts and extraction ambiguities using the M1 parser."""
    text = _m1.extract_pdf_text(pdf_path)
    data, ambiguities = _m1._extract_profile_data(text, source_name)
    _m1._derive_name_fields(data)
    return data, ambiguities


def validate_skill_ratings(value: Any) -> dict[str, int]:
    return _m1.CandidateProfile.validate_skill_ratings(value)


def validate_required_field(field: str, value: str) -> str:
    return _m1._validate_completion_value(field, value)


def has_readable_text(value: str) -> bool:
    return _m1._has_human_language_content(value)
