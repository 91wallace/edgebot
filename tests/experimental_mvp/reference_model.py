"""Independent black-box expected behavior for synthetic application decisions.

This module intentionally imports no production validator or coordinator.
The rules are transcribed from the M1/M2–M5 approved safety requirements and
the explicit user authorization bounds, not from the implementation code.
"""


def expected_score(candidate_skills, job_skills, policy_skills):
    required = job_skills or policy_skills
    if not required:
        return 0
    return 100 * len(candidate_skills.intersection(required)) // len(required)


def expected_application_status(
    *,
    score,
    threshold,
    category_allowed,
    location_allowed,
    mode_allowed,
    salary_min,
    salary_max,
    salary_floor,
    salary_ceiling,
    required_fields,
    supported_fields,
):
    if score < threshold:
        return "rejected"
    if not (category_allowed and location_allowed and mode_allowed):
        return "rejected"
    if salary_max is None or salary_max < salary_floor or salary_min is None or salary_min > salary_ceiling:
        return "rejected"
    if not required_fields.issubset(supported_fields):
        return "needs_human"
    return "submitted"
