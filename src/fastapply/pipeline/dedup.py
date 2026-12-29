from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

from fastapply.models import RawOpportunity
from fastapply.tailor.sanitizer import sanitize_jd_html

_DIRECT_ATS_PRIORITY = {
    "hn_direct": 0,
    "ashby": 1,
    "greenhouse": 1,
    "lever": 1,
    "rippling": 2,
    "workable": 2,
    "keka": 2,
    "hn_link": 3,
    "himalayas": 4,
    "wwr": 5,
    "remoteok": 6,
}


def normalize_title(title: str) -> str:
    cleaned = title.lower()
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\b(remote|india|bengaluru|bangalore|hyderabad|pune|worldwide|apac)\b", " ", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def compute_canonical_key(opp: RawOpportunity) -> str:
    domain = opp.company_domain.lower().strip()
    title_norm = normalize_title(opp.title)
    req_part = (opp.external_req_id or "").strip().lower()
    if not req_part:
        clean = sanitize_jd_html(opp.jd_text).lower()
        req_part = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
    raw = f"{domain}|{title_norm}|{req_part}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _rank_key(opp: RawOpportunity) -> tuple[int, int]:
    return (opp.channel_tier, _DIRECT_ATS_PRIORITY.get(opp.ats_platform, 9))


def _is_fuzzy_duplicate(a: RawOpportunity, b: RawOpportunity) -> bool:
    if a.company_domain.lower() != b.company_domain.lower():
        return False
    if normalize_title(a.title) != normalize_title(b.title):
        return False
    ja = sanitize_jd_html(a.jd_text).lower()
    jb = sanitize_jd_html(b.jd_text).lower()
    if not ja or not jb:
        return False
    return SequenceMatcher(None, ja, jb).ratio() >= 0.88


def _merge(primary: RawOpportunity, other: RawOpportunity) -> RawOpportunity:
    merged_urls = list(primary.extra_source_urls)
    for url in [other.source_url, other.apply_url, *other.extra_source_urls]:
        if url and url != primary.source_url and url not in merged_urls:
            merged_urls.append(url)
    clean_p = sanitize_jd_html(primary.jd_text)
    clean_o = sanitize_jd_html(other.jd_text)
    return primary.model_copy(
        update={
            "extra_source_urls": merged_urls,
            "comp_summary": primary.comp_summary or other.comp_summary,
            "comp_currency": primary.comp_currency or other.comp_currency,
            "posted_at": primary.posted_at or other.posted_at,
            "location_raw": primary.location_raw or other.location_raw,
            "work_mode": primary.work_mode or other.work_mode,
            "jd_text": primary.jd_text if len(clean_p) >= len(clean_o) else other.jd_text,
        }
    )


def deduplicate_batch(opps: list[RawOpportunity]) -> list[RawOpportunity]:
    groups: list[tuple[str, RawOpportunity]] = []
    by_key: dict[str, int] = {}
    by_bucket: dict[tuple[str, str], list[int]] = {}
    clean_cache: dict[int, str] = {}

    for opp in opps:
        key = compute_canonical_key(opp)
        bucket_key = (opp.company_domain.lower(), normalize_title(opp.title))
        matched_idx: int | None = by_key.get(key)
        opp_clean: str | None = None
        if matched_idx is None:
            candidates = by_bucket.get(bucket_key, [])
            if candidates:
                opp_clean = sanitize_jd_html(opp.jd_text).lower()
                if opp_clean:
                    for idx in candidates:
                        existing_clean = clean_cache[idx]
                        if existing_clean and SequenceMatcher(None, existing_clean, opp_clean).ratio() >= 0.88:
                            matched_idx = idx
                            break
        if matched_idx is None:
            new_idx = len(groups)
            groups.append((key, opp.model_copy(deep=True)))
            by_key[key] = new_idx
            by_bucket.setdefault(bucket_key, []).append(new_idx)
            clean_cache[new_idx] = (
                opp_clean if opp_clean is not None else sanitize_jd_html(opp.jd_text).lower()
            )
            continue
        existing_key, existing_opp = groups[matched_idx]
        if _rank_key(opp) < _rank_key(existing_opp):
            merged = _merge(opp, existing_opp)
            groups[matched_idx] = (key, merged)
            by_key[key] = matched_idx
        else:
            merged = _merge(existing_opp, opp)
            groups[matched_idx] = (existing_key, merged)
            by_key[key] = matched_idx
        clean_cache[matched_idx] = sanitize_jd_html(merged.jd_text).lower()
    return [pair[1] for pair in groups]
