from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapply.models import AppConfig, RawOpportunity, ScoreResult
from fastapply.tailor.sanitizer import sanitize_jd_html

_US_ONLY_PATTERNS = (
    "us citizens only",
    "u.s. citizens only",
    "no visa sponsorship",
    "unable to sponsor",
    "must be authorized to work in the united states without sponsorship",
    "must be located in the us",
    "must be located in the u.s",
    "located in the united states",
    "remote (us only)",
    "us only",
    "u.s. only",
    "usa only",
    "north america only",
    "eu only",
    "uk only",
)
_DIRECT_ATS_SET = {"ashby", "greenhouse", "lever", "rippling", "workable", "keka"}


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


_CASE_SENSITIVE_KWS = {"Go", "REST", "Node"}


def _keyword_present(text: str, kw: str, *, raw_text: str | None = None) -> bool:
    k = kw.strip()
    if not k:
        return False
    if k in _CASE_SENSITIVE_KWS and raw_text is not None:
        return bool(re.search(rf"(?<![A-Za-z0-9-]){re.escape(k)}(?![A-Za-z0-9-])", raw_text))
    escaped = re.escape(k.lower())
    return bool(re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", text))


def _is_negated(text: str, kw: str, *, raw_text: str | None = None) -> bool:
    """Return True only when every occurrence of kw is immediately negated in its own clause."""
    k = kw.strip()
    if k in _CASE_SENSITIVE_KWS and raw_text is not None:
        target = raw_text
        pat = rf"(?<![A-Za-z0-9-]){re.escape(k)}(?![A-Za-z0-9-])"
    else:
        target = text
        pat = rf"(?<![a-z0-9]){re.escape(k.lower())}(?![a-z0-9])"
    matches = list(re.finditer(pat, target))
    if not matches:
        return False
    for m in matches:
        clause_start = max(
            target.rfind(".", 0, m.start()),
            target.rfind(";", 0, m.start()),
            target.rfind("\n", 0, m.start()),
        ) + 1
        prefix = target[clause_start:m.start()].lower()
        if not re.search(r"\b(?:not|no|non)[\s-]+$", prefix):
            return False
    return True


def _extract_comp_max(summary: str | None) -> float | None:
    if not summary:
        return None
    nums: list[float] = []
    # Match optional trailing unit word boundaries so "minimum"/"monthly" never trigger "m".
    for raw, mult in re.findall(
        r"(\d+(?:,\d+)*(?:\.\d+)?)\s*(k|m|cr|crore)?(?![A-Za-z])",
        summary,
        flags=re.IGNORECASE,
    ):
        val = float(raw.replace(",", ""))
        unit = (mult or "").lower()
        if unit == "k":
            val *= 1_000.0
        elif unit == "m":
            val *= 1_000_000.0
        elif unit in ("cr", "crore"):
            # Normalize Crore to LPA units (1 Cr = 100 LPA).
            val *= 100.0
        elif val in range(1990, 2101) and "," not in raw:
            # Skip standalone 4-digit calendar years (e.g., "(2026)").
            continue
        nums.append(val)
    return max(nums) if nums else None


_INDIA_LOC_RE = re.compile(
    r"\b(india|bengaluru|bangalore|jaipur|hyderabad|pune|mumbai|delhi|ncr|gurgaon|gurugram|noida|chennai|kolkata|ahmedabad|indore|kochi|coimbatore|karnataka|maharashtra|telangana)\b",
    re.IGNORECASE,
)
_FOREIGN_RESTRICTED_REMOTE_RE = re.compile(
    r"(?:\b(?:us|usa|uk|eu|emea|americas|latam|canada)[- ]remote\b"
    r"|\bremote[- ]?(?:only)?\s*[-–,(:]?\s*(?:us|usa|united states|uk|united kingdom|eu|europe|emea|americas|latam|canada|brazil|france|germany|israel|japan|australia)\b"
    r"|\bnorth america\b)",
    re.IGNORECASE,
)
_FOREIGN_LOC_RE = re.compile(
    r"\b(united states|usa|u\.s\.|san francisco|new york|nyc|seattle|boston|austin|denver|chicago|maryland|virginia|washington|san mateo|mountain view|palo alto|sunnyvale|california|los angeles|miami|atlanta|dallas|colorado|honolulu|florida|texas|london|uk|united kingdom|paris|france|berlin|germany|munich|amsterdam|netherlands|dublin|ireland|zurich|switzerland|toronto|vancouver|montreal|canada|seoul|south korea|korea|tokyo|japan|singapore|sydney|melbourne|australia|dubai|uae|poland|warsaw|spain|madrid|barcelona|stockholm|sweden|tel aviv|israel|brazil|mexico|costa rica|romania|bucharest|belgrade|serbia|manila|philippines|taiwan|taipei|china|beijing|shanghai|hong kong|europe|emea|americas|latam|,\s*(?:ca|ny|wa|ma|tx|il|co|va|md|fl|ga|dc|nj|pa|oh|nc|hi))\b",
    re.IGNORECASE,
)
_GLOBAL_REMOTE_RE = re.compile(
    r"\b(worldwide|anywhere|global remote|remote\s*[-–,]\s*global|remote\s*[-–,]\s*worldwide|work from home|wfh|distributed|remote-friendly)\b",
    re.IGNORECASE,
)
_RELOCATION_OFFER_RE = re.compile(
    r"\b(relocation assistance|relocation package|relocation support|relocation provided|paid relocation|relocation benefits|relocation bonus|relocation budget|offer relocation|provides? relocation|full relocation|relocation allowance|assistance with relocation)\b",
    re.IGNORECASE,
)
_RELOCATION_NEG_RE = re.compile(
    r"\b(?:no|not|unable to|without|do not offer|does not offer|cannot provide|don't offer)\s+(?:provide\s+|offer\s+)?relocation\b",
    re.IGNORECASE,
)
_SENIOR_TITLE_RE = re.compile(
    r"(?:\b(?:senior|sr\.?|lead|staff|principal|director|vp|head of|manager|architect|iii|iv|l5|l6)\b|\b(?:sde|swe|software development engineer|engineer|scientist|analyst)\s*[- ]?(?:2|ii|3|iii|4|iv)\b)",
    re.IGNORECASE,
)


def _offers_paid_relocation(clean_jd: str) -> bool:
    if not clean_jd:
        return False
    for m in _RELOCATION_OFFER_RE.finditer(clean_jd):
        prefix = clean_jd[max(0, m.start() - 40):m.start()]
        if _RELOCATION_NEG_RE.search(prefix + m.group(0)):
            continue
        return True
    return False


def _is_remote_location(loc_raw: str) -> bool:
    if not loc_raw:
        return False
    if _FOREIGN_RESTRICTED_REMOTE_RE.search(loc_raw):
        return False
    return bool(re.search(r"\b(remote|work from home|wfh|worldwide|anywhere|distributed)\b", loc_raw, re.IGNORECASE))


_YOE_REQ_RE = re.compile(
    r"\b(\d{1,2})\s*(?:\+|plus)?(?:\s*(?:-|–|—|to)\s*(\d{1,2}))?\s*(?:years?|yrs?)\s+"
    r"(?:of\s+)?(?:[a-z0-9+.#/-]+\s+){0,4}(?:experience|exp\b)",
    re.IGNORECASE,
)
_YOE_SKIP_CTX_RE = re.compile(
    r"\b(?:founded|history|serving|innovation|master'?s|ph\.?d|m\.?tech|m\.?s\.?\s+with|nice to have|bonus)\b",
    re.IGNORECASE,
)


def extract_min_required_years(clean_jd: str) -> int | None:
    """Return the highest minimum required years-of-experience across candidate requirement clauses."""
    if not clean_jd:
        return None
    mins: list[int] = []
    for m in _YOE_REQ_RE.finditer(clean_jd):
        low = int(m.group(1))
        if low > 20:
            continue
        clause_start = max(
            clean_jd.rfind(".", 0, m.start()),
            clean_jd.rfind(";", 0, m.start()),
            clean_jd.rfind("\n", 0, m.start()),
        ) + 1
        prefix = clean_jd[clause_start:m.start()]
        if _YOE_SKIP_CTX_RE.search(prefix):
            continue
        # Handle "0-3 years", "2-4 years", "5+ years", "6-8 yrs".
        mins.append(low)
    return max(mins) if mins else None


def score_opportunity(
    opp: RawOpportunity,
    cfg: AppConfig,
    *,
    now_utc: datetime,
    has_warm_signal: bool = False,
) -> ScoreResult:
    clean_jd = sanitize_jd_html(opp.jd_text)
    raw_haystack = f"{opp.title}\n{opp.location_raw or ''}\n{clean_jd}"
    haystack = raw_haystack.lower()
    loc_raw = (opp.location_raw or "").strip()
    flags: list[str] = []

    for bad in cfg.candidate_profile.exclude_keywords:
        if bad.strip() and _keyword_present(haystack, bad, raw_text=raw_haystack):
            if not _is_negated(haystack, bad, raw_text=raw_haystack):
                return ScoreResult(
                    total=0.0,
                    band="SKIP",
                    knockout_reason=f"exclude_keyword:{bad}",
                    breakdown={},
                )

    title_l = opp.title.lower()
    track = cfg.candidate_profile.seniority_track
    is_intern_title = bool(re.search(r"\b(intern|internship|trainee|apprentice)\b", title_l))
    is_senior_title = bool(_SENIOR_TITLE_RE.search(opp.title))
    if track == "intern_new_grad" and is_senior_title and cfg.candidate_profile.strict_seniority_knockout:
        return ScoreResult(
            total=0.0,
            band="SKIP",
            knockout_reason="seniority_mismatch:senior_title",
            breakdown={},
        )

    max_yoe = cfg.candidate_profile.max_years_experience
    if max_yoe is not None:
        min_req_yoe = extract_min_required_years(clean_jd)
        if min_req_yoe is not None and min_req_yoe > max_yoe:
            return ScoreResult(
                total=0.0,
                band="SKIP",
                knockout_reason=f"experience_required:{min_req_yoe}y>{max_yoe}y",
                breakdown={},
            )

    is_india = bool(_INDIA_LOC_RE.search(loc_raw)) or opp.work_mode == "remote_in"
    is_foreign_restricted_remote = bool(_FOREIGN_RESTRICTED_REMOTE_RE.search(loc_raw))
    is_foreign_loc = bool(_FOREIGN_LOC_RE.search(loc_raw))
    explicit_global_remote = bool(_GLOBAL_REMOTE_RE.search(loc_raw))
    is_global_remote = (
        not is_foreign_restricted_remote
        and (
            explicit_global_remote
            or (opp.work_mode == "remote_global" and not is_foreign_loc)
            or (_is_remote_location(loc_raw) and not is_foreign_loc)
        )
    )
    has_relocation = _offers_paid_relocation(clean_jd)

    if cfg.targeting.require_eor_or_contractor_ok:
        if opp.work_mode == "onsite_restricted" and not (is_india or (cfg.targeting.allow_foreign_onsite_with_relocation and has_relocation)):
            return ScoreResult(
                total=0.0,
                band="SKIP",
                knockout_reason="work_auth_lock:restricted_region",
                breakdown={},
            )
        for pat in _US_ONLY_PATTERNS:
            if pat in haystack:
                return ScoreResult(
                    total=0.0,
                    band="SKIP",
                    knockout_reason=f"work_auth_lock:{pat}",
                    breakdown={},
                )
        if not is_india and not is_global_remote:
            if is_foreign_restricted_remote:
                return ScoreResult(
                    total=0.0,
                    band="SKIP",
                    knockout_reason="work_auth_lock:foreign_remote_restricted",
                    breakdown={},
                )
            if is_foreign_loc:
                if cfg.targeting.allow_foreign_onsite_with_relocation and has_relocation:
                    flags.append("foreign_with_relocation")
                else:
                    return ScoreResult(
                        total=0.0,
                        band="SKIP",
                        knockout_reason="work_auth_lock:foreign_onsite_no_relocation",
                        breakdown={},
                    )

    if is_india:
        flags.append("india_eligible")
        if _is_remote_location(loc_raw) or opp.work_mode == "remote_in":
            flags.append("wfh_or_remote")
    elif is_global_remote:
        flags.append("remote_global")

    kws = [k for k in cfg.candidate_profile.include_keywords if k.strip()]
    matched_kws = [k for k in kws if _keyword_present(haystack, k, raw_text=raw_haystack)]
    # Matching 8+ distinct keywords from a broad domain list indicates full stack alignment.
    denom = min(len(kws), 8)
    skills_fit = round(min(35.0, 35.0 * (len(matched_kws) / denom)), 2) if denom else 17.5

    role_match = any(r.lower() in title_l for r in cfg.candidate_profile.target_roles)
    if not role_match:
        tokens = {t for r in cfg.candidate_profile.target_roles for t in r.lower().split() if len(t) > 2}
        title_hits = sum(1 for t in tokens if t in title_l)
        exp_align = min(14.0, title_hits * 7.0)
    else:
        exp_align = 20.0

    # Adjust alignment using candidate_profile.seniority_track.
    if track == "mid_senior" and is_intern_title:
        exp_align = max(0.0, exp_align - 12.0)
    elif track == "intern_new_grad":
        if is_senior_title:
            exp_align = max(0.0, exp_align - 12.0)
        elif is_intern_title and exp_align > 3.0:
            # Slightly prefer New Grad / FTE roles over internships while keeping strong internships high.
            exp_align = round(exp_align - 2.0, 2)

    posted_dt = _parse_iso(opp.posted_at)
    if posted_dt is None:
        freshness = 6.0
    else:
        age_hours = max(0.0, (now_utc - posted_dt).total_seconds() / 3600.0)
        age_days = age_hours / 24.0
        if age_hours <= 24.0:
            freshness = 15.0
        elif age_hours <= 48.0:
            freshness = 11.0
        elif age_days <= 7.0:
            freshness = 6.0
        elif age_days <= 14.0:
            freshness = 3.0
        else:
            freshness = 0.0
            if age_days > 30.0:
                flags.append("stale_posting_gt_30d")

    if has_warm_signal or opp.channel_tier == 1:
        channel_signal = 20.0
    elif opp.ats_platform in _DIRECT_ATS_SET:
        channel_signal = 17.0
    elif opp.channel_tier == 2:
        channel_signal = 14.0
    elif opp.channel_tier == 3:
        channel_signal = 6.0
    else:
        channel_signal = 2.0

    loc_text = f"{loc_raw} {opp.work_mode or ''}".lower()
    geo_hit = any(g.lower() in loc_text for g in cfg.targeting.geography_allowed)
    if is_india or is_global_remote or geo_hit:
        comp_remote = 10.0
    elif "foreign_with_relocation" in flags:
        comp_remote = 7.0
    elif "remote" in loc_text or "india" in loc_text:
        comp_remote = 8.0
    else:
        comp_remote = 3.0

    max_comp = _extract_comp_max(opp.comp_summary)
    floor = cfg.targeting.comp_currency_floor
    curr = (opp.comp_currency or "").strip().upper()
    if max_comp is not None:
        if curr == "USD" and floor.global_usd_min is not None and max_comp < floor.global_usd_min:
            flags.append("below_comp_floor")
        elif curr == "INR" and floor.india_lpa_min is not None:
            summary_l = (opp.comp_summary or "").lower()
            comp_lpa = max_comp if ("lpa" in summary_l or "lakh" in summary_l or max_comp < 500.0) else (max_comp / 100_000.0)
            if comp_lpa < floor.india_lpa_min:
                flags.append("below_comp_floor")

    breakdown = {
        "skills_fit": skills_fit,
        "experience_alignment": exp_align,
        "freshness": freshness,
        "channel_signal": channel_signal,
        "comp_remote_fit": comp_remote,
    }
    total = round(sum(breakdown.values()), 2)
    if total >= 82.0:
        band = "A"
    elif total >= cfg.candidate_profile.min_match_score:
        band = "B"
    elif total >= 58.0:
        band = "C"
    else:
        band = "SKIP"

    return ScoreResult(total=total, band=band, breakdown=breakdown, flags=flags)
