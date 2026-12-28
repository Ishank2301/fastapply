from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapply.discovery.http_client import HttpFetchError, PoliteHttpClient
from fastapply.models import CompanySlug, FetchResult, RawOpportunity


def _infer_work_mode(location_raw: str | None, workplace_type: str | None = None) -> str | None:
    text = f"{location_raw or ''} {workplace_type or ''}".lower()
    if any(p in text for p in ("us only", "u.s. only", "united states only", "usa only", "north america only", "eu only", "uk only")):
        return "onsite_restricted"
    if "remote" in text and "india" in text:
        return "remote_in"
    if "remote" in text or "anywhere" in text or "worldwide" in text:
        return "remote_global"
    if "hybrid" in text:
        return "hybrid"
    if location_raw:
        return "onsite"
    return None


def _ms_to_iso(value: Any) -> str | None:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).isoformat()
    return None


def _parse_greenhouse(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug.token}/jobs?content=true"
    data = client.get_json(url)
    if not isinstance(data, dict) or "jobs" not in data:
        raise HttpFetchError(None, f"Unexpected Greenhouse schema for {slug.token}")
    out: list[RawOpportunity] = []
    for item in data["jobs"] or []:
        loc = (item.get("location") or {}).get("name")
        apply_url = item.get("absolute_url") or ""
        if not apply_url:
            continue
        out.append(
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("title", ""),
                external_req_id=str(item["id"]) if item.get("id") is not None else None,
                ats_platform="greenhouse",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[url],
                location_raw=loc,
                work_mode=_infer_work_mode(loc),
                jd_text=item.get("content") or "",
                posted_at=item.get("updated_at"),
            )
        )
    return out


def _parse_ashby(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug.token}?includeCompensation=true"
    data = client.get_json(url)
    if not isinstance(data, dict) or "jobs" not in data:
        raise HttpFetchError(None, f"Unexpected Ashby schema for {slug.token}")
    out: list[RawOpportunity] = []
    for item in data["jobs"] or []:
        if item.get("isListed") is False:
            continue
        loc = item.get("location")
        comp_obj = item.get("compensation") or {}
        apply_url = item.get("applyUrl") or item.get("jobUrl") or ""
        if not apply_url:
            continue
        out.append(
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("title", ""),
                external_req_id=str(item["id"]) if item.get("id") is not None else None,
                ats_platform="ashby",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[url],
                location_raw=loc,
                work_mode=_infer_work_mode(loc, item.get("workplaceType")),
                comp_summary=comp_obj.get("compensationTierSummary"),
                jd_text=item.get("descriptionPlain") or item.get("descriptionHtml") or "",
                posted_at=item.get("publishedAt"),
            )
        )
    return out


def _parse_lever(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    us_url = f"https://api.lever.co/v0/postings/{slug.token}?mode=json"
    eu_url = f"https://api.eu.lever.co/v0/postings/{slug.token}?mode=json"
    used_url = us_url
    try:
        data = client.get_json(us_url)
    except HttpFetchError as exc:
        if exc.status_code != 404:
            raise
        used_url = eu_url
        data = client.get_json(eu_url)
    if not isinstance(data, list):
        raise HttpFetchError(None, f"Unexpected Lever payload for {slug.token}")
    out: list[RawOpportunity] = []
    for item in data:
        cats = item.get("categories") or {}
        all_locs = [str(x) for x in (cats.get("allLocations") or []) if x]
        primary_loc = cats.get("location")
        if primary_loc and primary_loc not in all_locs:
            all_locs.insert(0, str(primary_loc))
        loc = "; ".join(all_locs) or None
        apply_url = item.get("hostedUrl") or item.get("applyUrl") or ""
        if not apply_url:
            continue
        sections = [item.get("descriptionPlain") or item.get("description") or ""]
        for lst in item.get("lists") or []:
            if isinstance(lst, dict):
                sections.append(f"{lst.get('text', '')}\n{lst.get('content', '')}")
        if item.get("additionalPlain") or item.get("additional"):
            sections.append(str(item.get("additionalPlain") or item.get("additional")))
        out.append(
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("text", ""),
                external_req_id=str(item["id"]) if item.get("id") is not None else None,
                ats_platform="lever",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[used_url],
                location_raw=loc,
                work_mode=_infer_work_mode(loc, item.get("workplaceType")),
                jd_text="\n".join(s for s in sections if s),
                posted_at=_ms_to_iso(item.get("createdAt")),
            )
        )
    return out


def _parse_rippling(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{slug.token}/jobs"
    data = client.get_json(url)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and ("items" in data or "jobs" in data):
        items = data.get("items") or data.get("jobs") or []
    else:
        raise HttpFetchError(None, f"Unexpected Rippling schema for {slug.token}")
    by_uuid: dict[str, tuple[RawOpportunity, list[str]]] = {}
    for item in items:
        uid = str(item.get("uuid") or "")
        if not uid:
            continue
        loc_obj = item.get("workLocation")
        if isinstance(loc_obj, str):
            label = loc_obj
        elif isinstance(loc_obj, dict):
            label = str(loc_obj.get("label") or "")
        else:
            label = ""
        if uid in by_uuid:
            opp, locs = by_uuid[uid]
            if label and label not in locs:
                locs.append(label)
                opp.location_raw = "; ".join(locs)
                opp.work_mode = _infer_work_mode(opp.location_raw)
            continue
        apply_url = item.get("url") or ""
        if not apply_url:
            continue
        locs = [label] if label else []
        by_uuid[uid] = (
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("name", ""),
                external_req_id=uid,
                ats_platform="rippling",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[url],
                location_raw=label or None,
                work_mode=_infer_work_mode(label),
                jd_text=item.get("description") or "",
            ),
            locs,
        )
    return [pair[0] for pair in by_uuid.values()]


def _parse_workable(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    url = f"https://www.workable.com/api/accounts/{slug.token}?details=true"
    data = client.get_json(url)
    if not isinstance(data, dict) or "jobs" not in data:
        raise HttpFetchError(None, f"Unexpected Workable schema for {slug.token}")
    out: list[RawOpportunity] = []
    for item in data["jobs"] or []:
        loc = ", ".join(p for p in [item.get("city"), item.get("country")] if p) or None
        apply_url = item.get("url") or item.get("application_url") or ""
        if not apply_url:
            continue
        if item.get("telecommuting"):
            wm = "remote_in" if (loc and "india" in loc.lower()) else _infer_work_mode(loc, "remote")
            if wm == "onsite":
                wm = "onsite_restricted" if (loc and "united states" in loc.lower()) else "remote_global"
        else:
            wm = _infer_work_mode(loc)
        out.append(
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("title", ""),
                external_req_id=item.get("shortcode"),
                ats_platform="workable",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[url],
                location_raw=loc,
                work_mode=wm,
                jd_text=item.get("description") or "",
                posted_at=item.get("published_on"),
            )
        )
    return out


def _parse_keka(slug: CompanySlug, client: PoliteHttpClient) -> list[RawOpportunity]:
    if not slug.portal_id:
        raise HttpFetchError(None, f"Keka slug '{slug.token}' requires portal_id")
    url = f"https://{slug.token}.keka.com/careers/api/embedjobs/default/active/{slug.portal_id}"
    data = client.get_json(url)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and "data" in data:
        items = data["data"] or []
    else:
        raise HttpFetchError(None, f"Unexpected Keka schema for {slug.token}")
    out: list[RawOpportunity] = []
    for item in items:
        locs = [
            ", ".join(p for p in [l.get("cityName"), l.get("countryName")] if p)
            for l in (item.get("jobLocations") or [])
        ]
        loc = "; ".join(l for l in locs if l) or None
        job_id = str(item.get("id") or "")
        apply_url = f"https://{slug.token}.keka.com/careers/jobdetails/{job_id}" if job_id else f"https://{slug.token}.keka.com/careers"
        skills = ", ".join(item.get("skills") or [])
        desc = f"{item.get('description') or ''}\nSkills: {skills}".strip()
        out.append(
            RawOpportunity(
                company_name=slug.company_name,
                company_domain=slug.company_domain,
                title=item.get("title", ""),
                external_req_id=job_id or None,
                ats_platform="keka",
                channel_tier=2,
                apply_url=apply_url,
                source_url=apply_url,
                extra_source_urls=[url],
                location_raw=loc,
                work_mode=_infer_work_mode(loc),
                jd_text=desc,
            )
        )
    return out


_PARSERS = {
    "greenhouse": _parse_greenhouse,
    "ashby": _parse_ashby,
    "lever": _parse_lever,
    "rippling": _parse_rippling,
    "workable": _parse_workable,
    "keka": _parse_keka,
}


def fetch_company_board(slug: CompanySlug, client: PoliteHttpClient) -> FetchResult:
    label = f"{slug.ats_platform}:{slug.token}"
    parser = _PARSERS[slug.ats_platform]
    try:
        opps = parser(slug, client)
        return FetchResult(opportunities=opps, ok=True, source_label=label)
    except HttpFetchError as exc:
        return FetchResult(opportunities=[], ok=False, error=str(exc), source_label=label)
    except Exception as exc:  # pragma: no cover - defensive guard for malformed external JSON
        return FetchResult(opportunities=[], ok=False, error=f"Parse error: {exc}", source_label=label)
