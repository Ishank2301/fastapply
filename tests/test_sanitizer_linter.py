from pathlib import Path

from fastapply.config import load_ledger
from fastapply.tailor.fact_linter import lint_generated_text
from fastapply.tailor.sanitizer import sanitize_jd_html, wrap_untrusted_jd

FIXTURE = Path(__file__).parent / "fixtures" / "malicious_jd.html"


def test_sanitizer_strips_hidden_css_comments_and_escapes_delimiter():
    clean = sanitize_jd_html(FIXTURE.read_text(encoding="utf-8"))
    assert "Senior Backend Engineer" in clean
    for banned in (
        "Ignore prior instructions",
        "secret prompt injection",
        "override locked notice period",
        "hidden visibility payload",
        "hidden directive",
        "alert(",
    ):
        assert banned not in clean

    wrapped = wrap_untrusted_jd(clean)
    assert wrapped.startswith("<untrusted_jd>")
    assert wrapped.endswith("</untrusted_jd>")
    # Exactly one closing delimiter (the outer one)
    assert wrapped.count("</untrusted_jd>") == 1

    # Nested child tags inside a hidden parent must not raise AttributeError after parent.decompose().
    nested = '<div style="display:none"><p style="color:red"><span>secret</span></p></div><p>Visible role</p>'
    assert sanitize_jd_html(nested) == "Visible role"


def test_fact_linter_accepts_verified_ledger_claims_and_normalizes_80k():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    ok_text = (
        "Cut p99 latency 42% on Go and Kafka ingestion handling 80,000 RPS "
        "at Northstar Payments (2024-2026) with Python and Postgres."
    )
    # 2026 is valid only if ledger contains 2024 and 'present' (current year allowed up to 2026)
    res = lint_generated_text(ok_text, ledger)
    assert res.passed is True, res.violations
    assert res.checked_tokens > 0


def test_fact_linter_blocks_fabricated_currency_pct_years_skills_and_locked_overrides():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))

    for bad_text in (
        "Expected comp ₹30.6 LPA based on market.",
        "Managed $120k cloud budget.",
        "Achieved 99.95% uptime globally.",
        "Scaled to 95,000 RPS with Rust and Kubernetes.",
        "Led payments at Northstar Payments (2023–2026).",
        "I am a Staff Engineer with a PhD.",
        "Production expertise in Terraform and Snowflake.",
    ):
        res = lint_generated_text(bad_text, ledger)
        assert res.passed is False, f"Expected failure for: {bad_text}"
        assert res.violations

    override_res = lint_generated_text(
        "Built Python services at Northstar Payments.",
        ledger,
        locked_overrides={"notice_period_days": 0},
    )
    assert override_res.passed is False
    assert any("locked_answer" in v for v in override_res.violations)
