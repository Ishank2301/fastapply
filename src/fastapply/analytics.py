from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapply.db import Database

_ACTIVE_FUNNEL_STATES: frozenset[str] = frozenset(
    {
        "APPLIED",
        "IN_PROCESS",
        "OA",
        "INTERVIEW",
        "OFFER",
        "REJECTED",
        "GHOSTED",
    }
)


def _pct(num: int, den: int) -> float:
    return round((num / den) * 100.0, 1) if den > 0 else 0.0


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _bucket_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    applied = len(rows)
    replies = sum(
        1
        for r in rows
        if r.get("has_reply") or r.get("state") in ("IN_PROCESS", "OA", "INTERVIEW", "OFFER")
    )
    rejections = sum(
        1 for r in rows if r.get("has_rejection") or r.get("state") == "REJECTED"
    )
    interviews = sum(
        1
        for r in rows
        if r.get("has_interview_event") or r.get("state") in ("INTERVIEW", "OFFER")
    )
    offers = sum(1 for r in rows if r.get("has_offer_event") or r.get("state") == "OFFER")
    return {
        "applied": applied,
        "replies": replies,
        "rejections": rejections,
        "interviews": interviews,
        "offers": offers,
        "reply_rate_pct": _pct(replies, applied),
        "interview_rate_pct": _pct(interviews, applied),
        "offer_rate_pct": _pct(offers, applied),
    }


def _group_breakdown(
    rows: list[dict[str, Any]], key_fn: Any
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[str(key_fn(row))].append(row)
    return {k: _bucket_stats(buckets[k]) for k in sorted(buckets)}


def compute_conversion_report(
    db: Database,
    *,
    now_utc: datetime,
    window_days: int = 15,
) -> dict[str, Any]:
    """Compute a windowed funnel report and re-targeting recommendations (zero-division & TZ safe)."""
    ref_now = now_utc.replace(tzinfo=timezone.utc) if now_utc.tzinfo is None else now_utc.astimezone(timezone.utc)
    cutoff_dt = ref_now - timedelta(days=window_days)
    # Query with a 1-day SQL slack so mixed-offset ISO strings are filtered accurately in UTC below.
    sql_since = (cutoff_dt - timedelta(days=1)).isoformat()
    all_rows_raw = db.analytics_rows(sql_since)

    all_rows: list[dict[str, Any]] = []
    for r in all_rows_raw:
        anchor = _parse_utc(r.get("submitted_at") or r.get("updated_at"))
        if anchor is not None and anchor >= cutoff_dt:
            all_rows.append(r)

    funnel_rows = [
        r
        for r in all_rows
        if r.get("state") in _ACTIVE_FUNNEL_STATES
        or (
            r.get("state") == "WITHDRAWN"
            and (r.get("has_interview_event") or r.get("has_offer_event"))
        )
    ]

    overall = _bucket_stats(funnel_rows)
    by_ats = _group_breakdown(funnel_rows, lambda r: (r.get("ats_platform") or "unknown").lower())
    by_tier = _group_breakdown(funnel_rows, lambda r: f"tier_{r.get('channel_tier')}")
    by_timing = _group_breakdown(funnel_rows, lambda r: r.get("timing_strategy") or "unknown")
    by_outreach_mode = _group_breakdown(
        funnel_rows, lambda r: "referral" if r.get("has_referral_outreach") else "cold"
    )
    by_outreach_mode.setdefault("referral", _bucket_stats([]))
    by_outreach_mode.setdefault("cold", _bucket_stats([]))

    recommendations: list[str] = []
    ref = by_outreach_mode["referral"]
    cold = by_outreach_mode["cold"]
    if ref["applied"] >= 3 and cold["applied"] >= 1:
        if ref["interview_rate_pct"] > cold["interview_rate_pct"]:
            recommendations.append(
                f"Prioritize referral_first: referral apps converted at {ref['interview_rate_pct']}% interviews "
                f"vs {cold['interview_rate_pct']}% cold."
            )
        elif ref["reply_rate_pct"] > cold["reply_rate_pct"]:
            recommendations.append(
                f"Prioritize referral_first: referral apps drew {ref['reply_rate_pct']}% positive replies "
                f"vs {cold['reply_rate_pct']}% cold."
            )
    tier3 = by_tier.get("tier_3")
    if tier3 and tier3["applied"] >= 5 and tier3["interview_rate_pct"] < 5.0:
        recommendations.append(
            f"Reduce Tier 3 aggregator share: {tier3['applied']} apps yielded "
            f"{tier3['interview_rate_pct']}% interviews."
        )
    for ats, stats in by_ats.items():
        if ats == "unknown":
            continue
        if stats["applied"] >= 3 and stats["interview_rate_pct"] >= 15.0:
            recommendations.append(
                f"Double down on {ats}: {stats['interviews']}/{stats['applied']} "
                f"({stats['interview_rate_pct']}%) converted to interviews."
            )
        elif stats["applied"] >= 5 and stats["interview_rate_pct"] < 5.0:
            recommendations.append(
                f"Review targeting on {ats}: {stats['applied']} apps yielded only "
                f"{stats['interview_rate_pct']}% interviews."
            )
    if not recommendations and funnel_rows:
        recommendations.append("Keep current channel mix until sample size reaches >= 5 applications per channel.")
    elif not funnel_rows:
        recommendations.append("No submitted applications in the selected window yet.")

    return {
        "window_days": window_days,
        "since_utc": cutoff_dt.isoformat(),
        "total_staged": len(all_rows),
        "overall": overall,
        "by_ats": by_ats,
        "by_tier": by_tier,
        "by_timing": by_timing,
        "by_outreach_mode": by_outreach_mode,
        "recommendations": recommendations,
    }


def _render_table(title: str, data: dict[str, dict[str, Any]]) -> list[str]:
    lines = [
        f"## {title}",
        "| Segment | Applied | Replies | Interviews | Offers | Interview Rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if not data:
        lines.append("| (none) | 0 | 0 | 0 | 0 | 0.0% |")
        return lines
    for name, s in data.items():
        lines.append(
            f"| {name} | {s['applied']} | {s['replies']} | {s['interviews']} | {s['offers']} | {s['interview_rate_pct']:.1f}% |"
        )
    return lines


def format_analytics_markdown(report: dict[str, Any]) -> str:
    """Render a conversion analytics report dict as readable Markdown."""
    ov = report["overall"]
    lines = [
        f"# FastApply {report['window_days']}-Day Conversion Report",
        "",
        f"- **Staged (window):** {report['total_staged']}",
        f"- **Applied:** {ov['applied']}",
        f"- **Reply Rate:** {ov['reply_rate_pct']:.1f}% ({ov['replies']}/{ov['applied']})",
        f"- **Interview Rate:** {ov['interview_rate_pct']:.1f}% ({ov['interviews']}/{ov['applied']})",
        f"- **Offer Rate:** {ov['offer_rate_pct']:.1f}% ({ov['offers']}/{ov['applied']})",
        "",
        *_render_table("By ATS Platform", report["by_ats"]),
        "",
        *_render_table("By Channel Tier", report["by_tier"]),
        "",
        *_render_table("By Timing Strategy", report["by_timing"]),
        "",
        *_render_table("Referral vs Cold", report["by_outreach_mode"]),
        "",
        "## Recommendations",
    ]
    for rec in report["recommendations"]:
        lines.append(f"- {rec}")
    return "\n".join(lines)
