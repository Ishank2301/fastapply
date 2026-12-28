import json
from pathlib import Path

import pytest

from fastapply.config import load_config, load_ledger
from fastapply.models import RawOpportunity, ScoreResult
from fastapply.tailor.packet import build_packet, choose_timing_strategy
from fastapply.tailor.renderer import build_rendercv_yaml, compile_resume_pdf


def _opp(**kwargs) -> RawOpportunity:
    base = dict(
        company_name="Nova Labs",
        company_domain="nova.ai",
        title="Backend Engineer",
        external_req_id="ash-1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/nova/ash-1",
        source_url="https://jobs.ashbyhq.com/nova/ash-1",
        location_raw="Remote - India",
        jd_text="<p>Python, Go, Postgres, Kafka.</p>",
    )
    base.update(kwargs)
    return RawOpportunity(**base)


def test_packet_creates_verified_artifacts_and_sanitizes_path(tmp_path: Path):
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    opp = _opp(company_name="../../etc/passwd", title="Backend/Lead Engineer")
    score = ScoreResult(total=88.0, band="A", breakdown={"skills_fit": 35.0})

    artifact = build_packet(opp, score, ledger, cfg, tmp_path, render_pdf=False)
    pkt_dir = Path(artifact.packet_dir)
    assert tmp_path in pkt_dir.parents
    assert ".." not in pkt_dir.name
    assert artifact.fact_lint_passed is True
    assert artifact.timing_strategy == "apply_plus_note"
    assert Path(artifact.resume_yaml_path).exists()
    assert Path(artifact.cover_note_path).exists()
    assert Path(artifact.referral_draft_path).exists()
    qa = json.loads(Path(artifact.qa_answers_path).read_text(encoding="utf-8"))
    assert qa["notice_period_days"] == 30
    assert qa["work_auth_india"] is True
    assert qa["requires_us_sponsorship"] is True


def test_packet_blocks_output_when_tailored_summary_fails_lint(tmp_path: Path):
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    with pytest.raises(ValueError, match="Fact lint failed"):
        build_packet(
            _opp(),
            ScoreResult(total=85.0, band="A"),
            ledger,
            cfg,
            tmp_path,
            render_pdf=False,
            summary_override="Staff Engineer who achieved 99.99% uptime using Rust.",
        )
    assert list(tmp_path.iterdir()) == []


def test_timing_strategy_rules():
    assert choose_timing_strategy(_opp(company_domain="google.com", ats_platform="direct")) == "referral_first"
    assert choose_timing_strategy(_opp(company_domain="amazon.com", ats_platform="direct")) == "referral_first"
    assert choose_timing_strategy(_opp(company_domain="bigbank.com", ats_platform="workday")) == "referral_first"
    assert choose_timing_strategy(_opp(company_domain="nova.ai", ats_platform="ashby")) == "apply_plus_note"
    assert choose_timing_strategy(_opp(company_domain="ycstart.io", ats_platform="hn_direct", channel_tier=1)) == "apply_plus_note"


def test_compile_resume_pdf_handles_missing_rendercv(tmp_path: Path, monkeypatch):
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    yaml_str = build_rendercv_yaml(ledger, _opp(), ledger.summary, ["exp_01"])
    assert "Ada Example" in yaml_str
    assert "Northstar Payments" in yaml_str

    monkeypatch.setattr("fastapply.tailor.renderer.shutil.which", lambda _: None)
    pdf_path, warning = compile_resume_pdf(yaml_str, tmp_path / "AdaExample_Nova_Backend_2026.pdf")
    assert pdf_path is None
    assert warning and "rendercv" in warning.lower()


def test_packet_lints_candidate_claims_not_employer_title(tmp_path: Path):
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    opp = _opp(title="Staff Rust Engineer", jd_text="<p>Rust, Python, Postgres.</p>")
    artifact = build_packet(opp, ScoreResult(total=78.0, band="B"), ledger, cfg, tmp_path, render_pdf=False)
    assert artifact.fact_lint_passed is True

