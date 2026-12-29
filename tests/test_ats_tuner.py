from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from fastapply.cli import app
from fastapply.config import load_config
from fastapply.models import (
    CareerLedger,
    EducationEntry,
    ExperienceEntry,
    LockedAnswers,
    ProjectEntry,
    RawOpportunity,
)
from fastapply.pipeline.scorer import score_opportunity
from fastapply.tailor.ats_tuner import tune_resume_for_jd
from fastapply.tailor.fact_linter import lint_generated_text
from fastapply.tailor.packet import build_packet
from fastapply.tailor.renderer import build_rendercv_yaml

runner = CliRunner()


def _synthetic_ai_ledger() -> CareerLedger:
    return CareerLedger(
        full_name="Sam Learner",
        email="sam@example.dev",
        github_url="https://github.com/sam-example",
        linkedin_url="https://linkedin.com/in/sam-example",
        kaggle_url="https://kaggle.com/sam-example",
        location="Jaipur, India",
        summary="AI/ML Engineer focused on PyTorch, LLMs, and FastAPI.",
        experiences=[
            ExperienceEntry(
                id="exp_cv",
                company="VisionLab",
                title="ML Intern",
                location="Remote",
                start_date="2026-05",
                end_date="2026-07",
                highlights=[
                    "Collaborated in Agile sprints using Git for model delivery.",
                    "Trained ResNet CNN computer vision models with PyTorch DDP cutting latency 30ms.",
                ],
            ),
            ExperienceEntry(
                id="exp_data",
                company="MetricsCo",
                title="Data Intern",
                location="Remote",
                start_date="2026-01",
                end_date="2026-03",
                highlights=[
                    "Built SQL and Python ETL pipelines aggregating 20GB+ of analytics datasets.",
                    "Wrote unit tests for data checks.",
                ],
            ),
        ],
        projects=[
            ProjectEntry(
                id="p_rag",
                name="RagBot",
                url="https://github.com/sam-example/ragbot",
                highlights=["Built a multi-agent RAG system with LangChain, FAISS, and FastAPI."],
            ),
            ProjectEntry(
                id="p_cv",
                name="CamDetect",
                highlights=["Deployed real-time OpenCV and TensorFlow Lite edge detection app."],
            ),
            ProjectEntry(
                id="p_sql",
                name="SalesPulse",
                highlights=["Built PostgreSQL and SQL analytics dashboards with Streamlit."],
            ),
            ProjectEntry(
                id="p_misc",
                name="NotePad",
                highlights=["Simple React note app with Tailwind CSS."],
            ),
        ],
        education=[
            EducationEntry(
                id="edu_1",
                institution="Demo Tech",
                degree="B.Tech",
                field="Computer Science",
                start_date="2023-08",
                end_date="2027-07",
            )
        ],
        certifications=["ML Foundations — Coursera"],
        achievements=["Top 10 national hackathon finish"],
        verified_skills={
            "Python",
            "SQL",
            "PyTorch",
            "TensorFlow Lite",
            "OpenCV",
            "LangChain",
            "RAG",
            "FAISS",
            "FastAPI",
            "PostgreSQL",
            "Streamlit",
            "ETL",
            "React",
            "Tailwind CSS",
            "Git",
            "Multi-Agent Systems",
        },
        locked_answers=LockedAnswers(
            work_auth_india=True,
            requires_us_sponsorship=True,
            notice_period_days=0,
            current_ctc_lpa="ASK_OR_FILL",
            expected_ctc_lpa="ASK_OR_FILL",
            willing_to_relocate_india=True,
        ),
        prohibited_claims=["Senior Engineer", "PhD", "US Citizen"],
    )


def test_tuner_reorders_experiences_bullets_projects_and_reports_gaps_honestly():
    ledger = _synthetic_ai_ledger()
    jd = (
        "Hiring New Grad AI Engineer! Must know Retrieval-Augmented Generation, "
        "LangChain, FAISS, FastAPI, Python, and Kubernetes / MLflow."
    )
    plan = tune_resume_for_jd(ledger, jd, role_title="AI Engineer (New Grad)", max_projects=3)

    # RAG project & CV/Python exp rank first; unrelated NotePad dropped for 1-page budget
    assert plan.selected_project_ids[0] == "p_rag"
    assert len(plan.selected_project_ids) == 3
    assert "p_misc" not in plan.selected_project_ids

    # Quantified PyTorch bullet moves ahead of generic Agile bullet inside exp_cv
    assert "30ms" in plan.ordered_experience_highlights["exp_cv"][0]

    # Matched verified skills include synonym match "Retrieval-Augmented Generation" -> "RAG"
    assert "RAG" in plan.matched_verified_skills
    assert "LangChain" in plan.matched_verified_skills
    assert "FAISS" in plan.matched_verified_skills

    # Missing JD skills are reported honestly in gap list, NEVER injected into resume summary/skills
    assert "Kubernetes" in plan.missing_jd_keywords
    assert "MLflow" in plan.missing_jd_keywords
    assert "Kubernetes" not in plan.tailored_summary
    assert "MLflow" not in plan.tailored_summary

    # Zero-hallucination fact-lint check passes strictly
    lint = lint_generated_text(plan.tailored_summary, ledger)
    assert lint.passed, lint.violations

    # Coverage % bounded 0..100
    assert 0.0 < plan.keyword_coverage_pct < 100.0
    assert plan.ats_checks["single_column"] is True
    assert plan.ats_checks["target_pages"] == 1


def test_rendercv_yaml_includes_tuned_sections_and_stays_ats_clean():
    ledger = _synthetic_ai_ledger()
    opp = RawOpportunity(
        company_name="NovaAI",
        company_domain="nova.ai",
        title="Data Analyst - New Grad",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/nova/1",
        source_url="https://jobs.ashbyhq.com/nova/1",
        jd_text="Seeking Data Analyst with SQL, ETL, PostgreSQL, Streamlit, Python, and Tableau.",
    )
    plan = tune_resume_for_jd(ledger, opp.jd_text, role_title=opp.title, max_projects=3)
    yml = build_rendercv_yaml(ledger, opp, plan.tailored_summary, plan.selected_experience_ids, tuned_plan=plan)
    assert "SalesPulse" in yml
    assert "certifications:" in yml
    assert "achievements:" in yml
    assert "Tableau" not in yml  # NEVER hallucinated!
    assert "kaggle" in yml.lower()
    assert "margin" in yml.lower() or "page:" in yml.lower()


def test_packet_writes_ats_report_and_cli_tune_command(tmp_path: Path):
    ledger = _synthetic_ai_ledger()
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    opp = RawOpportunity(
        company_name="VectorLabs",
        company_domain="vectorlabs.ai",
        title="GenAI Engineer - New Grad",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/vectorlabs/42",
        source_url="https://jobs.ashbyhq.com/vectorlabs/42",
        jd_text="Python, LangChain, RAG, FAISS, FastAPI, Docker, Snowflake.",
    )
    score = score_opportunity(opp, cfg, now_utc=datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc))
    pkt = build_packet(opp, score, ledger, cfg, tmp_path / "pkts", render_pdf=False)
    assert pkt.ats_report_path is not None
    report = json.loads(Path(pkt.ats_report_path).read_text(encoding="utf-8"))
    assert "RAG" in report["matched_verified_skills"]
    assert "Snowflake" in report["missing_jd_keywords"]
    assert report["keyword_coverage_pct"] == pkt.ats_keyword_coverage_pct

    # CLI tune command works standalone from a JD text file
    jd_file = tmp_path / "jd.txt"
    jd_file.write_text("Data Analyst Intern — SQL, Python, ETL, PostgreSQL, Power BI.", encoding="utf-8")
    ledger_file = tmp_path / "ledger.yaml"
    import yaml

    data = ledger.model_dump(mode="json")
    data["verified_skills"] = sorted(ledger.verified_skills)
    ledger_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    res = runner.invoke(
        app,
        [
            "tune",
            "--jd-file",
            str(jd_file),
            "--company",
            "AnalyticsCo",
            "--title",
            "Data Analyst Intern",
            "--ledger",
            str(ledger_file),
            "--config",
            "config/fastapply_config.example.yaml",
            "--out-dir",
            str(tmp_path / "tuned"),
            "--no-pdf",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "ATS Keyword Coverage" in res.output
    assert "Power BI" in res.output


def test_scorer_intern_new_grad_prefers_new_grad_over_intern_and_penalizes_senior():
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    ig_cfg = cfg.model_copy(
        update={
            "candidate_profile": cfg.candidate_profile.model_copy(
                update={
                    "seniority_track": "intern_new_grad",
                    "target_roles": ["AI Engineer", "ML Engineer", "Data Analyst"],
                }
            )
        }
    )
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    base = dict(
        company_name="Acme",
        company_domain="acme.io",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/1",
        source_url="https://jobs.ashbyhq.com/acme/1",
        jd_text="Python SQL PyTorch",
        posted_at=now.isoformat(),
    )
    new_grad = score_opportunity(RawOpportunity(title="AI Engineer - New Grad", **base), ig_cfg, now_utc=now)
    intern = score_opportunity(RawOpportunity(title="AI Engineer Intern", **base), ig_cfg, now_utc=now)
    senior = score_opportunity(RawOpportunity(title="Senior AI Engineer", **base), ig_cfg, now_utc=now)
    level_iii = score_opportunity(RawOpportunity(title="Data Scientist III", **base), ig_cfg, now_utc=now)
    assert new_grad.breakdown["experience_alignment"] >= intern.breakdown["experience_alignment"]
    assert new_grad.total > senior.total
    assert new_grad.total > level_iii.total

    broad_cfg = ig_cfg.model_copy(
        update={
            "candidate_profile": ig_cfg.candidate_profile.model_copy(
                update={
                    "include_keywords": [
                        "Python", "SQL", "PyTorch", "TensorFlow", "RAG", "LLM", "FastAPI",
                        "Docker", "AWS", "FAISS", "ChromaDB", "Pinecone", "Keras", "OpenCV",
                    ]
                }
            )
        }
    )
    hit8 = score_opportunity(
        RawOpportunity(
            title="AI Engineer - New Grad",
            **{**base, "jd_text": "Python SQL PyTorch TensorFlow RAG LLM FastAPI Docker"},
        ),
        broad_cfg,
        now_utc=now,
    )
    assert hit8.breakdown["skills_fit"] == 35.0
