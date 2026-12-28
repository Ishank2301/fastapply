from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from fastapply.models import CareerLedger, RawOpportunity


def build_rendercv_yaml(
    ledger: CareerLedger,
    opp: RawOpportunity,
    tailored_summary: str,
    selected_experience_ids: list[str],
) -> str:
    selected_set = set(selected_experience_ids)
    experiences = [
        {
            "company": exp.company,
            "position": exp.title,
            "location": exp.location,
            "start_date": exp.start_date,
            "end_date": exp.end_date,
            "highlights": exp.highlights,
        }
        for exp in ledger.experiences
        if not selected_set or exp.id in selected_set
    ]
    projects = []
    for proj in ledger.projects:
        entry: dict[str, object] = {"name": proj.name, "highlights": proj.highlights}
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
    if ledger.github_url:
        social.append({"network": "GitHub", "username": ledger.github_url.rstrip("/").split("/")[-1]})
    if ledger.linkedin_url:
        social.append({"network": "LinkedIn", "username": ledger.linkedin_url.rstrip("/").split("/")[-1]})

    cv: dict[str, object] = {
        "name": ledger.full_name,
        "location": ledger.location,
        "email": ledger.email,
        "social_networks": social,
        "sections": {
            "summary": [tailored_summary],
            "experience": experiences,
            "projects": projects,
            "education": education,
            "skills": [{"label": "Verified Skills", "details": ", ".join(sorted(ledger.verified_skills))}],
        },
    }
    if ledger.website_url:
        cv["website"] = ledger.website_url

    # RenderCV v2 disallows unknown top-level keys (only cv, design, locale, settings).
    cv_doc = {"cv": cv, "design": {"theme": "classic"}}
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
                    "--dont-generate-typst",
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
