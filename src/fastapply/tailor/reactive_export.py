from __future__ import annotations

from typing import Any

from fastapply.models import CareerLedger


def _format_date_range(start: str | None, end: str | None) -> str:
    s = (start or "").strip()
    e = (end or "").strip()
    if s and e:
        return f"{s} – {e}"
    return s or e


def export_reactive_resume_json(ledger: CareerLedger) -> dict[str, Any]:
    """Export CareerLedger to Reactive Resume v6 JSON, explicitly omitting private answers and prohibited claims."""
    profiles: list[dict[str, str]] = []
    if ledger.github_url:
        profiles.append({"network": "GitHub", "url": ledger.github_url})
    if ledger.linkedin_url:
        profiles.append({"network": "LinkedIn", "url": ledger.linkedin_url})

    experience_items = [
        {
            "id": exp.id,
            "company": exp.company,
            "position": exp.title,
            "location": exp.location,
            "date": _format_date_range(exp.start_date, exp.end_date),
            "summary": "\n".join(f"- {h}" for h in exp.highlights),
            "highlights": list(exp.highlights),
        }
        for exp in ledger.experiences
    ]

    project_items = [
        {
            "id": proj.id,
            "name": proj.name,
            "url": proj.url or "",
            "date": _format_date_range(proj.start_date, proj.end_date),
            "summary": "\n".join(f"- {h}" for h in proj.highlights),
            "highlights": list(proj.highlights),
        }
        for proj in ledger.projects
    ]

    education_items = [
        {
            "id": edu.id,
            "institution": edu.institution,
            "studyType": edu.degree,
            "area": edu.field,
            "date": _format_date_range(edu.start_date, edu.end_date),
            "score": edu.gpa or "",
        }
        for edu in ledger.education
    ]

    skill_items = [{"name": skill} for skill in sorted(ledger.verified_skills)]

    return {
        "schema": "reactive-resume-v6",
        "basics": {
            "name": ledger.full_name,
            "email": ledger.email,
            "phone": ledger.phone or "",
            "url": ledger.website_url or "",
            "summary": ledger.summary,
            "location": {"address": ledger.location},
            "profiles": profiles,
        },
        "sections": {
            "experience": experience_items,
            "projects": project_items,
            "education": education_items,
            "skills": skill_items,
        },
        "metadata": {
            "template": "azurill",
            "exported_from": "fastapply",
        },
    }
