from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapply.config import load_config
from fastapply.models import RawOpportunity
from fastapply.pipeline.dedup import compute_canonical_key, deduplicate_batch
from fastapply.pipeline.scorer import score_opportunity


def _cfg():
    return load_config(Path("config/fastapply_config.example.yaml"))


def _opp(**kwargs) -> RawOpportunity:
    base = dict(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        external_req_id="req-1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/req-1",
        source_url="https://jobs.ashbyhq.com/acme/req-1",
        location_raw="Remote - India",
        work_mode="remote_in",
        jd_text="We build Python, Go, Postgres, TypeScript, Node, and Distributed Systems at scale.",
        posted_at="2026-12-27T08:00:00Z",
    )
    base.update(kwargs)
    return RawOpportunity(**base)


def test_knockouts_exclude_keywords_and_us_only():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    cfg = _cfg()
    unpaid = score_opportunity(_opp(jd_text="Unpaid internship in Python"), cfg, now_utc=now)
    assert unpaid.band == "SKIP" and unpaid.total == 0.0 and unpaid.knockout_reason

    us_only = score_opportunity(
        _opp(jd_text="US citizens only. No visa sponsorship available."), cfg, now_utc=now
    )
    assert us_only.band == "SKIP" and us_only.total == 0.0 and us_only.knockout_reason


def test_scoring_weights_bands_and_stale_flag():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    cfg = _cfg()
    fresh_hn = score_opportunity(
        _opp(ats_platform="hn_direct", channel_tier=1, posted_at=now.isoformat()),
        cfg,
        now_utc=now,
    )
    assert fresh_hn.band == "A"
    assert fresh_hn.total >= 82.0
    assert fresh_hn.breakdown["freshness"] == 15.0
    assert fresh_hn.breakdown["channel_signal"] == 20.0
    assert sum(fresh_hn.breakdown.values()) == fresh_hn.total

    stale = score_opportunity(
        _opp(posted_at=(now - timedelta(days=40)).isoformat(), channel_tier=3, ats_platform="linkedin"),
        cfg,
        now_utc=now,
    )
    assert stale.breakdown["freshness"] == 0.0
    assert "stale_posting_gt_30d" in stale.flags


def test_deduplicate_prefers_lowest_tier_and_keeps_all_urls():
    agg = _opp(
        ats_platform="remoteok",
        channel_tier=2,
        external_req_id="rok-9",
        apply_url="https://remoteok.com/remote-jobs/acme-be",
        source_url="https://remoteok.com/remote-jobs/acme-be",
    )
    hn = _opp(
        ats_platform="hn_direct",
        channel_tier=1,
        external_req_id="hn-99",
        apply_url="mailto:founders@acme.io",
        source_url="https://news.ycombinator.com/item?id=99",
    )
    k_agg = compute_canonical_key(agg)
    k_hn = compute_canonical_key(hn)
    assert k_agg != k_hn  # different req IDs collapsed via fuzzy JD match

    deduped = deduplicate_batch([agg, hn])
    assert len(deduped) == 1
    winner = deduped[0]
    assert winner.channel_tier == 1
    assert winner.apply_url == "mailto:founders@acme.io"
    assert "https://remoteok.com/remote-jobs/acme-be" in winner.extra_source_urls
