from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapply.config import load_config
from fastapply.models import RawOpportunity
from fastapply.pipeline.scorer import extract_min_required_years, score_opportunity


def _cfg(max_yoe: int | None = 3):
    base = load_config(Path("config/fastapply_config.example.yaml"))
    return base.model_copy(
        update={
            "candidate_profile": base.candidate_profile.model_copy(
                update={
                    "seniority_track": "intern_new_grad",
                    "target_roles": ["AI Engineer", "ML Engineer", "Data Analyst"],
                    "include_keywords": ["Python", "SQL", "PyTorch"],
                    "strict_seniority_knockout": True,
                    "max_years_experience": max_yoe,
                }
            )
        }
    )


def _opp(jd_text: str, title: str = "AI Engineer") -> RawOpportunity:
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc).isoformat()
    return RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title=title,
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/1",
        source_url="https://jobs.ashbyhq.com/acme/1",
        location_raw="Bengaluru, India",
        jd_text=jd_text,
        posted_at=now,
    )


def test_extract_min_required_years_distinguishes_reqs_from_boilerplate():
    assert extract_min_required_years("0-2 years of experience in Python.") == 0
    assert extract_min_required_years("1-3 years of ML experience.") == 1
    assert extract_min_required_years("2-4 years of software engineering experience.") == 2
    assert extract_min_required_years("3+ years of hands-on experience with PyTorch.") == 3
    assert extract_min_required_years("4+ years of experience building production ML systems.") == 4
    assert extract_min_required_years("Minimum of 5 years of relevant experience.") == 5
    assert extract_min_required_years("At least 6-8 yrs of engineering experience.") == 6
    assert extract_min_required_years("Requires 7 years experience in data science.") == 7
    # Company history / non-candidate boilerplate must NOT trigger false knockouts.
    assert extract_min_required_years("For over 20 years, Acme has led the industry. Python SQL PyTorch.") is None
    assert extract_min_required_years("Founded 12 years ago, serving customers worldwide.") is None
    assert extract_min_required_years("Join our 10+ years of innovation serving 500 enterprises.") is None


def test_scorer_knocks_out_roles_requiring_over_3_years():
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    cfg = _cfg(max_yoe=3)

    for ok_jd in (
        "Python SQL PyTorch. 0-3 years of experience preferred.",
        "Python SQL PyTorch. 2-4 years of engineering experience.",
        "Python SQL PyTorch. 3+ years of experience building AI apps.",
        "Python SQL PyTorch. New grad / recent graduate role.",
        "Python SQL PyTorch. Founded 15 years ago, we hire fresh graduates.",
    ):
        res = score_opportunity(_opp(ok_jd), cfg, now_utc=now)
        assert res.knockout_reason is None, ok_jd

    for too_senior_jd in (
        "Python SQL PyTorch. 4+ years of experience building production systems.",
        "Python SQL PyTorch. 5-7 years of relevant software engineering experience.",
        "Python SQL PyTorch. Minimum of 6 years of experience in machine learning.",
        "Python SQL PyTorch. At least 4 yrs of professional experience required.",
    ):
        res = score_opportunity(_opp(too_senior_jd), cfg, now_utc=now)
        assert res.band == "SKIP", too_senior_jd
        assert res.knockout_reason and res.knockout_reason.startswith("experience_required:"), too_senior_jd

    # Disabled when max_years_experience is None (backwards-compatible default).
    res_off = score_opportunity(_opp("Python SQL PyTorch. 6+ years of experience."), _cfg(max_yoe=None), now_utc=now)
    assert res_off.knockout_reason is None
