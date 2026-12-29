from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapply.config import load_config
from fastapply.models import RawOpportunity
from fastapply.pipeline.scorer import score_opportunity


def _cfg(*, strict_seniority: bool = True):
    base = load_config(Path("config/fastapply_config.example.yaml"))
    return base.model_copy(
        update={
            "candidate_profile": base.candidate_profile.model_copy(
                update={
                    "seniority_track": "intern_new_grad",
                    "target_roles": ["AI Engineer", "ML Engineer", "Data Analyst"],
                    "include_keywords": ["Python", "SQL", "PyTorch", "RAG"],
                    "strict_seniority_knockout": strict_seniority,
                }
            ),
            "targeting": base.targeting.model_copy(
                update={
                    "geography_allowed": ["India", "Bengaluru", "Jaipur", "Remote - India", "Remote - Worldwide"],
                    "require_eor_or_contractor_ok": True,
                    "allow_foreign_onsite_with_relocation": True,
                }
            ),
        }
    )


def _opp(**kwargs) -> RawOpportunity:
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc).isoformat()
    base = dict(
        company_name="Acme",
        company_domain="acme.io",
        title="AI Engineer - New Grad",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/1",
        source_url="https://jobs.ashbyhq.com/acme/1",
        jd_text="Build Python, SQL, PyTorch, and RAG systems.",
        posted_at=now,
    )
    base.update(kwargs)
    return RawOpportunity(**base)


def test_india_onsite_and_global_remote_allowed():
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    cfg = _cfg()

    in_onsite = score_opportunity(_opp(location_raw="Bengaluru, India", work_mode="onsite"), cfg, now_utc=now)
    assert in_onsite.knockout_reason is None
    assert "india_eligible" in in_onsite.flags

    wfh_global = score_opportunity(
        _opp(location_raw="Remote - Worldwide", work_mode="remote_global"),
        cfg,
        now_utc=now,
    )
    assert wfh_global.knockout_reason is None
    assert "remote_global" in wfh_global.flags


def test_foreign_onsite_blocked_without_relocation_and_allowed_with_relocation():
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    cfg = _cfg()

    london_no_reloc = score_opportunity(
        _opp(location_raw="London, UK", work_mode="onsite", jd_text="Python SQL PyTorch RAG. Office in London."),
        cfg,
        now_utc=now,
    )
    assert london_no_reloc.band == "SKIP"
    assert london_no_reloc.knockout_reason == "work_auth_lock:foreign_onsite_no_relocation"

    london_neg_reloc = score_opportunity(
        _opp(
            location_raw="San Francisco, CA",
            work_mode="onsite",
            jd_text="Python SQL PyTorch RAG. No relocation assistance provided.",
        ),
        cfg,
        now_utc=now,
    )
    assert london_neg_reloc.band == "SKIP"
    assert london_neg_reloc.knockout_reason == "work_auth_lock:foreign_onsite_no_relocation"

    seoul_with_reloc = score_opportunity(
        _opp(
            location_raw="Seoul, South Korea",
            work_mode="onsite",
            jd_text="Python SQL PyTorch RAG. Full relocation package and visa sponsorship provided.",
        ),
        cfg,
        now_utc=now,
    )
    assert seoul_with_reloc.knockout_reason is None
    assert "foreign_with_relocation" in seoul_with_reloc.flags


def test_foreign_remote_restricted_is_knocked_out():
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    cfg = _cfg()
    for loc in (
        "US-Remote, Chicago, Atlanta",
        "Remote - Brazil",
        "Remote, United Kingdom",
        "Remote - United States",
        "Remote (US)",
        "USA - Remote",
    ):
        res = score_opportunity(
            _opp(location_raw=loc, work_mode="remote_global"),
            cfg,
            now_utc=now,
        )
        assert res.band == "SKIP", loc
        assert res.knockout_reason and "foreign" in res.knockout_reason, loc


def test_strict_seniority_knockout_blocks_senior_sde2_iii_and_architect():
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    cfg = _cfg(strict_seniority=True)
    for title in (
        "Sr. Data Engineer",
        "Senior Analyst - Finance",
        "Applied Scientist III",
        "Software Development Engineer 2",
        "Specialist Solutions Architect - AI/ML",
    ):
        res = score_opportunity(_opp(title=title, location_raw="Bengaluru, India"), cfg, now_utc=now)
        assert res.band == "SKIP"
        assert res.knockout_reason and res.knockout_reason.startswith("seniority_mismatch:"), title

    for ok_title in ("AI Engineer - New Grad", "Machine Learning Engineer - Internship", "Machine Learning Engineer I"):
        res = score_opportunity(_opp(title=ok_title, location_raw="India"), cfg, now_utc=now)
        assert res.knockout_reason is None, ok_title
