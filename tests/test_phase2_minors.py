from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from fastapply.apply.assist import is_local_residential_runtime
from fastapply.config import load_config, load_ledger
from fastapply.db import Database
from fastapply.env_loader import load_dotenv_safe
from fastapply.models import CompanySlug, ContactRecord, RawOpportunity
from fastapply.notify.pushover import PushoverClient
from fastapply.notify.router import evaluate_health
from fastapply.pipeline.scorer import score_opportunity
from fastapply.referral.enrichment import EnrichmentClient
from fastapply.referral.outreach import draft_referral_sequence


def test_company_slug_rejects_trailing_newline():
    with pytest.raises(ValidationError):
        CompanySlug(company_name="Acme", company_domain="acme.io", ats_platform="ashby", token="acme\n")


def test_env_loader_rejects_invalid_key_names(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("VALID_KEY=ok\n1BAD=no\nbad-key=no\n", encoding="utf-8")
    monkeypatch.delenv("VALID_KEY", raising=False)
    monkeypatch.delenv("1BAD", raising=False)
    assert load_dotenv_safe(env_file) == 1
    assert os.environ["VALID_KEY"] == "ok"
    assert "1BAD" not in os.environ


def test_outreach_strips_subject_crlf_and_avoids_hardcoded_india():
    ledger = load_ledger(Path("data/career_ledger.example.yaml")).model_copy(update={"location": "Toronto, Canada"})
    contact = ContactRecord(company_domain="nova.ai", full_name="Priya", role_persona="founder", email="priya@nova.ai", verification="valid", country_code="CA")
    opp = {"company_name": "Nova", "title": "Backend\r\nBcc:evil@x.com", "external_req_id": "1"}
    seq = draft_referral_sequence(contact, ledger, opp, resume_public_url="https://example.dev/r.pdf", now_utc=datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc))
    assert "\r" not in seq[0].subject and "\n" not in seq[0].subject
    assert "India" not in seq[0].body_plain
    assert "Toronto" in seq[0].body_plain


@respx.mock
def test_enrichment_handles_non_json_200_and_checks_public_contact_domain():
    respx.get("https://api.hunter.io/v2/email-verifier").mock(return_value=httpx.Response(200, text="<html>oops</html>"))
    c = EnrichmentClient(hunter_api_key="k")
    with pytest.raises(RuntimeError, match="Invalid JSON|verification failed"):
        c.verify_email("a@b.io")

    # Public contact from wrong domain must NOT short-circuit!
    respx.post("https://api.apollo.io/api/v1/mixed_people/search").mock(return_value=httpx.Response(200, json={"people": []}))
    c2 = EnrichmentClient(apollo_api_key="ap")
    wrong = ContactRecord(company_domain="other.io", full_name="Wrong", email="w@other.io", verification="valid", source_type="hn")
    assert c2.enrich_company_contacts("target.io", ["founder"], public_contacts=[wrong]) == []


def test_scorer_clause_local_negation_and_comp_floor():
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    mixed = RawOpportunity(
        company_name="X",
        company_domain="x.io",
        title="Backend Engineer",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/x/1",
        source_url="https://jobs.ashbyhq.com/x/1",
        jd_text="Not PHP. Requires 5 years PHP.",
        posted_at=now.isoformat(),
    )
    assert score_opportunity(mixed, cfg, now_utc=now).knockout_reason == "exclude_keyword:PHP"

    floor_cfg = cfg.model_copy(
        update={
            "targeting": cfg.targeting.model_copy(
                update={"comp_currency_floor": cfg.targeting.comp_currency_floor.model_copy(update={"global_usd_min": 100000.0})}
            )
        }
    )
    low_usd = mixed.model_copy(update={"jd_text": "Python Go Postgres.", "comp_currency": "USD", "comp_summary": "USD 60000-80000"})
    assert "below_comp_floor" in score_opportunity(low_usd, floor_cfg, now_utc=now).flags


def test_pushover_clamps_expire_ge_retry():
    po = PushoverClient(app_token=None, user_key=None)
    res = po.send_alarm("T", "M", priority=2, retry_s=600, expire_s=120)
    assert res["payload"]["expire"] >= res["payload"]["retry"]


def test_health_warns_when_inbox_never_synced(tmp_path: Path):
    db = Database(tmp_path / "ns.db")
    db.migrate()
    st = evaluate_health(db, now_utc=datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc), oauth_ok=True)
    assert st.healthy is False
    assert any("never synced" in a.lower() for a in st.alerts)
    db.close()


def test_assist_blocks_extra_cloud_env_flags():
    for flag in ("RAILWAY_ENVIRONMENT", "RENDER", "VERCEL", "KUBERNETES_SERVICE_HOST", "DYNO", "GOOGLE_CLOUD_PROJECT"):
        assert is_local_residential_runtime({flag: "1"}) is False
