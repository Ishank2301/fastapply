from pathlib import Path

import pytest
from pydantic import ValidationError

from fastapply.config import load_config, load_ledger, load_slugs


def test_loads_example_config_with_india_defaults():
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    assert cfg.candidate_profile.min_match_score == 72
    assert cfg.notifications.timezone == "Asia/Kolkata"
    assert cfg.autonomy.require_hitl_submit is True
    assert cfg.identity.never_store_linkedin_creds is True
    assert cfg.targeting.skip_germany_cold_email is True


def test_loads_example_ledger_and_locks_answers():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    assert ledger.verified_skills
    with pytest.raises(ValidationError):
        ledger.locked_answers.notice_period_days = 0  # frozen=True


def test_rejects_disallowed_ats_platform_in_slugs(tmp_path: Path):
    bad = tmp_path / "slugs.yaml"
    bad.write_text(
        "companies:\n"
        "  - company_name: X\n"
        "    company_domain: x.com\n"
        "    ats_platform: freshteam\n"
        "    token: x\n"
    )
    with pytest.raises(ValidationError):
        load_slugs(bad)
