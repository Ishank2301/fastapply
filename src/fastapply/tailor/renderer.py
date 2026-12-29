from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from typing import TYPE_CHECKING

import yaml

from fastapply.models import CareerLedger, RawOpportunity

if TYPE_CHECKING:
    from fastapply.tailor.ats_tuner import TunedResumePlan


def build_rendercv_yaml(
    ledger: CareerLedger,
    opp: RawOpportunity,
    tailored_summary: str,
    selected_experience_ids: list[str],
    *,
    tuned_plan: TunedResumePlan | None = None,
) -> str:
    exp_by_id = {exp.id: exp for exp in ledger.experiences}
    if selected_experience_ids:
        ordered_exps = [exp_by_id[eid] for eid in selected_experience_ids if eid in exp_by_id]
    else:
        ordered_exps = list(ledger.experiences)

    experiences = []
    for exp in ordered_exps:
        highlights = (
            tuned_plan.ordered_experience_highlights.get(exp.id, exp.highlights)
            if tuned_plan is not None
            else exp.highlights
        )
        experiences.append(
            {
                "company": exp.company,
                "position": exp.title,
                "location": exp.location,
                "start_date": exp.start_date,
                "end_date": exp.end_date,
                "highlights": highlights,
            }
        )

    proj_by_id = {p.id: p for p in ledger.projects}
    if tuned_plan is not None and tuned_plan.selected_project_ids:
        ordered_projs = [proj_by_id[pid] for pid in tuned_plan.selected_project_ids if pid in proj_by_id]
    else:
        ordered_projs = list(ledger.projects)

    projects = []
    for proj in ordered_projs:
        highlights = (
            tuned_plan.ordered_project_highlights.get(proj.id, proj.highlights)
            if tuned_plan is not None
            else proj.highlights
        )
        title_str = f"[{proj.name}]({proj.url})" if proj.url else proj.name
        entry: dict[str, object] = {"name": title_str, "highlights": highlights}
        date_str = f"{proj.start_date or ''} - {proj.end_date or ''}".strip(" -")
        if date_str:
            entry["date"] = date_str
        projects.append(entry)

    education = [
        {
            "institution": edu.institution,
            "area": edu.field,
            "degree": edu.degree,
            "start_date": edu.start_date,
            "end_date": edu.end_date,
            "highlights": [f"GPA: {edu.gpa}"] if edu.gpa else [],
        }
        for edu in ledger.education
    ]
    social = []
    if ledger.linkedin_url:
        social.append({"network": "LinkedIn", "username": ledger.linkedin_url.rstrip("/").split("/")[-1]})
    if ledger.github_url:
        social.append({"network": "GitHub", "username": ledger.github_url.rstrip("/").split("/")[-1]})

    custom_connections = []
    if ledger.kaggle_url:
        custom_connections.append(
            {"fontawesome_icon": "chart-simple", "placeholder": "Kaggle", "url": ledger.kaggle_url}
        )

    if tuned_plan is not None and tuned_plan.grouped_skills:
        skills_section = [
            {"label": cat, "details": ", ".join(items)}
            for cat, items in tuned_plan.grouped_skills
        ]
    else:
        skills_section = [
            {"label": "Verified Skills", "details": ", ".join(sorted(ledger.verified_skills))}
        ]

    sections: dict[str, object] = {
        "summary": [tailored_summary],
        "skills": skills_section,
        "experience": experiences,
        "projects": projects,
        "education": education,
    }
    if ledger.certifications:
        sections["certifications"] = [{"bullet": c} for c in ledger.certifications]
    if ledger.achievements:
        max_ach = 4 if tuned_plan is not None else len(ledger.achievements)
        sections["achievements"] = [{"bullet": a} for a in ledger.achievements[:max_ach]]

    cv: dict[str, object] = {
        "name": ledger.full_name,
        "location": ledger.location,
        "email": ledger.email,
        "social_networks": social,
        "sections": sections,
    }
    if ledger.phone:
        cv["phone"] = ledger.phone
    if ledger.website_url:
        cv["website"] = ledger.website_url
    if custom_connections:
        cv["custom_connections"] = custom_connections

    # Single-column, icon-free, ATS-parseable RenderCV v2 classic layout tuned for 1-page New Grad / Intern resumes.
    design: dict[str, object] = {
        "theme": "classic",
        "page": {
            "size": "us-letter",
            "top_margin": "0.32in",
            "bottom_margin": "0.32in",
            "left_margin": "0.38in",
            "right_margin": "0.38in",
            "show_footer": False,
            "show_top_note": False,
        },
        "header": {
            "space_below_name": "0.2cm",
            "space_below_connections": "0.25cm",
            "connections": {
                "show_icons": False,
                "separator": " | ",
                "space_between_connections": "0.18cm",
            },
        },
        "typography": {
            "line_spacing": "0.45em",
            "font_size": {
                "body": "8.3pt",
                "name": "20pt",
                "headline": "9pt",
                "connections": "8.2pt",
                "section_titles": "1.12em",
            },
        },
        "sections": {
            "allow_page_break": False,
            "space_between_regular_entries": "0.42em",
            "space_between_text_based_entries": "0.15em",
            "show_time_spans_in": [],
        },
    }

    # RenderCV v2 disallows unknown top-level keys (only cv, design, locale, settings).
    cv_doc = {"cv": cv, "design": design}
    header = f"# target_company: {opp.company_name}\n# target_role: {opp.title}\n"
    return header + yaml.safe_dump(cv_doc, sort_keys=False, allow_unicode=True)


def compile_resume_pdf(
    yaml_content: str, output_pdf: Path
) -> tuple[Path | None, str | None]:
    binary = shutil.which("rendercv")
    if not binary:
        return None, "rendercv binary not installed (install optional extra: pip install '.[pdf]')."

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fastapply_rcv_") as tmpdir:
        tmp_path = Path(tmpdir)
        yaml_tmp = tmp_path / "resume.yaml"
        yaml_tmp.write_text(yaml_content, encoding="utf-8")
        try:
            proc = subprocess.run(
                [
                    binary,
                    "render",
                    str(yaml_tmp),
                    "--pdf-path",
                    str(output_pdf),
                    "--output-folder",
                    str(tmp_path / "out"),
                    "--dont-generate-html",
                    "--dont-generate-png",
                    "--dont-generate-markdown",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0 or not output_pdf.exists():
                output_pdf.unlink(missing_ok=True)
                return None, f"rendercv exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        except (OSError, subprocess.SubprocessError) as exc:
            output_pdf.unlink(missing_ok=True)
            return None, f"rendercv failed: {exc}"

    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        smoke = subprocess.run(
            [pdftotext, str(output_pdf), "-"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if smoke.returncode != 0 or len(smoke.stdout.strip()) < 50:
            output_pdf.unlink(missing_ok=True)
            return None, "pdftotext smoke check failed or produced near-empty text."
    return output_pdf, None
