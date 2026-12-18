"""Explainable, evidence-aware job matching and conservative application drafts."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from experimental.mvp.job_discovery import DiscoveredJob


@dataclass(frozen=True, slots=True)
class RequirementCheck:
    category: str
    requirement: str
    state: str  # met, unmet, unknown
    evidence: str | None = None


@dataclass(frozen=True, slots=True)
class MatchEvaluation:
    score: int
    eligible: bool
    checks: tuple[RequirementCheck, ...]
    exclusions: tuple[str, ...]
    summary: str


_REQUIRED = re.compile(r"\b(required|must have|must|required qualifications|minimum requirements|mandatory|requisit[oa]s? obrigat[oó]ri[oa]s?|necess[aá]ri[oa]s?|indispens[aá]vel|obrigat[oó]ri[oa])\b", re.I)
_PREFERRED = re.compile(r"\b(preferred|nice to have|desirable|diferencial|desej[aá]vel|ser[aá] um diferencial)\b", re.I)
_YEARS = re.compile(r"\b(\d{1,2})\+?\s*(?:years?|anos?)\b", re.I)
_KNOWN_TECH = ("python", "sql", "aws", "azure", "gcp", "java", "javascript", "typescript", "react",
               "node.js", "c#", "c++", ".net", "go", "rust", "docker", "kubernetes", "rest", "api",
               "apis", "git", "linux", "excel", "power bi", "tableau", "machine learning", "data analysis")


def evaluate_opportunity(job: DiscoveredJob, profile: object, *, location: str = "",
                         work_modes: tuple[str, ...] = (), minimum_score: int = 0) -> MatchEvaluation:
    """Score only explicitly validated profile fields; missing facts remain unknown."""
    if type(job) is not DiscoveredJob:
        raise ValueError("normalized job required")
    ratings = getattr(profile, "skill_ratings", None)
    if type(ratings) is not dict or any(type(k) is not str or type(v) is not int or not 1 <= v <= 10 for k, v in ratings.items()):
        raise ValueError("validated profile skill ratings are required")
    skill_map = {k.casefold(): (k, v) for k, v in ratings.items()}
    text = "\n".join(x for x in (job.title, job.description or "") if x)
    required_labels: list[tuple[str, str]] = []
    preferred_labels: list[tuple[str, str]] = []
    mentioned: set[str] = set()
    for skill in set(_KNOWN_TECH) | set(skill_map):
        found = re.search(r"(?<![\w])" + re.escape(skill) + r"(?![\w])", text, re.I)
        if not found:
            continue
        mentioned.add(skill)
        prefix = text[max(0, found.start() - 120):found.start()]
        markers = [(match.start(), "required") for match in _REQUIRED.finditer(prefix)]
        markers += [(match.start(), "desirable") for match in _PREFERRED.finditer(prefix)]
        category = max(markers, default=(-1, "technology"), key=lambda item: item[0])[1]
        if category == "required":
            required_labels.append((skill, text[max(0, found.start()-100):min(len(text), found.end()+100)]))
        elif category == "desirable":
            preferred_labels.append((skill, text[max(0, found.start()-100):min(len(text), found.end()+100)]))

    checks: list[RequirementCheck] = []
    seen: set[tuple[str, str]] = set()
    def add_skill(category: str, skill: str, evidence: str | None = None) -> None:
        key = category, skill.casefold()
        if key in seen:
            return
        seen.add(key)
        data = skill_map.get(skill.casefold())
        state = "unknown" if data is None else "met" if data[1] >= 5 else "unmet"
        proof = f"Perfil validado: avaliação {data[1]}/10" if data else None
        checks.append(RequirementCheck(category, skill, state, proof or evidence))

    for skill, line in required_labels:
        add_skill("required", skill, f"Anúncio: {line}")
    for skill, line in preferred_labels:
        add_skill("desirable", skill, f"Anúncio: {line}")
    # Skills visibly mentioned outside a labeled requirement are technology signals,
    # not silently promoted to mandatory criteria.
    for skill in sorted(mentioned):
        if skill not in {name for name, _ in required_labels} and skill not in {name for name, _ in preferred_labels}:
            add_skill("technology", skill, "Tecnologia mencionada na descrição")

    years = [int(value) for value in _YEARS.findall(text)]
    experience_text = " ".join(str(getattr(profile, name, "") or "") for name in
                                ("experience_role", "experience_period", "experience_description"))
    exp_requirement = max(years, default=None)
    if exp_requirement is not None:
        candidate_years = _YEARS.findall(experience_text)
        if candidate_years:
            candidate = max(map(int, candidate_years))
            checks.append(RequirementCheck("experience", f"{exp_requirement}+ anos", "met" if candidate >= exp_requirement else "unmet",
                                           f"Perfil validado informa {candidate} anos"))
        else:
            checks.append(RequirementCheck("experience", f"{exp_requirement}+ anos", "unknown", "Experiência validada sem duração verificável"))
    else:
        checks.append(RequirementCheck("experience", "Experiência exigida", "unknown", "O anúncio não informa duração mínima verificável"))

    location_observed = bool(job.location and job.confidence.location == "observed")
    loc_ok = bool(location_observed and location and (location.casefold() in job.location.casefold() or
                    any(word in job.location.casefold() for word in ("worldwide", "anywhere", "global"))))
    location_state = "met" if loc_ok else "unmet" if location_observed else "unknown"
    checks.append(RequirementCheck("location", location or "Localização compatível", location_state,
                                   job.location if job.location else None))
    mode_observed = bool(job.work_mode and job.confidence.work_mode == "observed")
    mode_ok = bool(mode_observed and job.work_mode in work_modes)
    mode_state = "met" if mode_ok else "unmet" if mode_observed else "unknown"
    checks.append(RequirementCheck("modality", job.work_mode or "Modalidade", mode_state,
                                   "Modalidade observada na vaga" if job.work_mode else None))

    weights = {"required": 40, "desirable": 20, "technology": 20, "experience": 10, "location": 5, "modality": 5}
    scores = []
    for category, weight in weights.items():
        group = [item for item in checks if item.category == category]
        if group:
            points = sum(1 if item.state == "met" else 0 for item in group) / len(group)
            scores.append((weight, points))
    score = round(sum(weight * points for weight, points in scores) / sum(weight for weight, _ in scores)) if scores else 0
    exclusions = []
    if any(c.category == "required" and c.state == "unmet" for c in checks):
        exclusions.append("Requisito obrigatório não atendido")
    if any(c.category == "required" and c.state == "unknown" for c in checks):
        exclusions.append("Requisito obrigatório sem comprovação no perfil")
    if job.availability == "expired":
        exclusions.append("Vaga explicitamente encerrada")
    if not loc_ok:
        exclusions.append("Localização não confirmada como compatível")
    if not mode_ok:
        exclusions.append("Modalidade não confirmada como compatível")
    eligible = not exclusions and score >= minimum_score
    summary = f"{score}/100; {sum(c.state == 'met' for c in checks)} atendidos, {sum(c.state == 'unmet' for c in checks)} não atendidos, {sum(c.state == 'unknown' for c in checks)} desconhecidos"
    return MatchEvaluation(score, eligible, tuple(checks), tuple(exclusions), summary)


def prepare_application_draft(job: DiscoveredJob, profile: object, *, profile_revision: str | None = None) -> dict[str, Any]:
    """Build a review-only draft from exact verified profile statements."""
    skills = getattr(profile, "skill_ratings", None)
    if type(skills) is not dict or any(type(k) is not str or type(v) is not int or not 1 <= v <= 10 for k, v in skills.items()):
        raise ValueError("validated profile skill ratings are required")
    role = str(getattr(profile, "experience_role", "") or "").strip()
    period = str(getattr(profile, "experience_period", "") or "").strip()
    experience = str(getattr(profile, "experience_description", "") or "").strip()
    summary = str(getattr(profile, "bio_summary_en", "") or getattr(profile, "bio_summary_pt", "") or "").strip()
    education = " — ".join(str(getattr(profile, field, "") or "").strip() for field in
                            ("education_degree", "education_institution") if str(getattr(profile, field, "") or "").strip())
    verified = []
    if role:
        verified.append(f"Experiência informada: {role}" + (f" ({period})" if period else ""))
    if experience:
        verified.append(experience)
    if education:
        verified.append(f"Formação informada: {education}")
    verified.extend(f"Competência registrada: {name} (nível {rating}/10)" for name, rating in sorted(skills.items()) if rating >= 5)
    if summary:
        verified.append(f"Resumo do perfil: {summary}")
    if not verified:
        raise ValueError("perfil validado não contém fatos suficientes para preparar rascunho")
    bullet_points = "\n".join(f"• {claim}" for claim in verified)
    letter = (f"Olá, equipe de {job.company or 'recrutamento'},\n\n"
              f"Tenho interesse na oportunidade de {job.title}. Abaixo estão informações do meu perfil validado relevantes para revisão:\n\n"
              f"{bullet_points}\n\nAtenciosamente,\n[revisar e inserir assinatura]")
    resume = (f"Rascunho de destaques para revisão — {job.title}\n\n{bullet_points}\n\n"
              "Use somente após conferir no currículo original. Nenhum dado foi inferido ou alterado.")
    profile_states = getattr(profile, "field_states", {}) or {}
    needed = ("email_primary", "phone_formatted", "city", "state", "work_model_preference")
    missing = [field for field in needed if profile_states.get(field) != "confirmed"]
    if not any(profile_states.get(field) == "confirmed" and getattr(profile, field, None)
               for field in ("bio_summary_pt", "bio_summary_en")):
        missing.append("professional_summary")
    for field in ("experience_role", "experience_description"):
        if profile_states.get(field) != "confirmed" or not getattr(profile, field, None):
            missing.append(field)
    if profile_states.get("skill_ratings") != "confirmed" or not skills:
        missing.append("skill_ratings")
    if not any(profile_states.get(field) == "confirmed" and getattr(profile, field, None)
               for field in ("education_degree", "education_institution")):
        missing.append("education")
    return {"state": "preparing", "source": job.source, "source_job_id": job.source_job_id,
            "url": job.url, "captured_at": job.evidence.captured_at, "resume_highlights": resume,
            "cover_letter": letter, "verified_claims": verified,
            "profile_revision": profile_revision or getattr(profile, "revision_id", None),
            "missing_information": missing,
            "warning": "Rascunho local para revisão. Não enviar automaticamente."}
