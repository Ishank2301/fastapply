from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import feedparser
from bs4 import BeautifulSoup

from fastapply.discovery.http_client import HttpFetchError, PoliteHttpClient
from fastapply.models import FetchResult, RawOpportunity

_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")
_URL_RE = re.compile(r"(https?://[^\s<>\"')]+)")
_FREEMAIL_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "proton.me", "protonmail.com", "icloud.com"}
_AGGREGATOR_HOSTS = {
    "weworkremotely.com",
    "remoteok.com",
    "himalayas.app",
    "news.ycombinator.com",
    "jobs.ashbyhq.com",
    "jobs.lever.co",
    "job-boards.greenhouse.io",
    "boards.greenhouse.io",
}


def _domain_from_url_or_name(url: str | None, name: str) -> str:
    if url:
        host = urlsplit(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host and host not in _AGGREGATOR_HOSTS and host not in _FREEMAIL_DOMAINS:
            return host
    slug = re.sub(r"[^a-z0-9]+", "", name.lower()) or "unknown"
    return f"{slug}.unknown"


def _slug_domain_from_email_or_name(email: str | None, name: str) -> str:
    if email and "@" in email:
        dom = email.split("@", 1)[1].lower()
        if dom not in _FREEMAIL_DOMAINS:
            return dom
    return _domain_from_url_or_name(None, name)


def _extract_hn_plain_and_urls(raw_html: str) -> tuple[str, list[str]]:
    soup = BeautifulSoup(raw_html, "html.parser")
    hrefs = [str(a["href"]) for a in soup.find_all("a", href=True) if str(a["href"]).startswith(("http://", "https://"))]
    text = re.sub(r"\s+", " ", html.unescape(soup.get_text(" "))).strip()
    if hrefs:
        text = f"{text} {' '.join(hrefs)}".strip()
    urls = list(dict.fromkeys([*hrefs, *_URL_RE.findall(text)]))
    return text, urls


def fetch_hn_who_is_hiring(
    client: PoliteHttpClient, thread_id: str | None = None
) -> FetchResult:
    label = f"hn:{thread_id or 'latest'}"
    try:
        tid = thread_id
        if not tid:
            search = client.get_json(
                "https://hn.algolia.com/api/v1/search_by_date?query=%22Ask%20HN:%20Who%20is%20hiring%22&tags=story,author_whoishiring&hitsPerPage=5"
            )
            hits = [
                h
                for h in (search.get("hits") or [])
                if str(h.get("title", "")).startswith("Ask HN: Who is hiring?")
            ]
            if not hits:
                return FetchResult(ok=False, error="No Who is hiring thread found", source_label=label)
            tid = str(hits[0]["objectID"])
        item = client.get_json(f"https://hn.algolia.com/api/v1/items/{tid}")
        if not isinstance(item, dict):
            return FetchResult(ok=False, error="Unexpected HN payload", source_label=label)
        opps: list[RawOpportunity] = []
        for child in item.get("children") or []:
            if child.get("deleted") or child.get("dead"):
                continue
            raw_text = child.get("text") or ""
            if not raw_text:
                continue
            plain, urls = _extract_hn_plain_and_urls(raw_text)
            header = plain.split("|")
            company = header[0].strip() if header else "HN Startup"
            title = header[1].strip() if len(header) >= 2 else "Software Engineer"
            location = header[2].strip() if len(header) >= 3 else None
            emails = _EMAIL_RE.findall(plain)
            email = emails[0] if emails else None
            ats_url = next(
                (
                    u
                    for u in urls
                    if any(k in u for k in ("ashbyhq.com", "greenhouse.io", "lever.co", "dover.com", "workatastartup.com"))
                ),
                urls[0] if urls else None,
            )
            hn_url = f"https://news.ycombinator.com/item?id={child.get('id', tid)}"
            if email:
                tier = 1
                apply_url = f"mailto:{email}"
                domain = _slug_domain_from_email_or_name(email, company)
            else:
                tier = 2 if ats_url else 3
                apply_url = ats_url or hn_url
                domain = _domain_from_url_or_name(ats_url, company)
            opps.append(
                RawOpportunity(
                    company_name=company[:100],
                    company_domain=domain,
                    title=title[:140],
                    external_req_id=str(child.get("id")) if child.get("id") else None,
                    ats_platform="hn_direct" if tier == 1 else "hn_link",
                    channel_tier=tier,
                    apply_url=apply_url,
                    source_url=hn_url,
                    location_raw=location,
                    work_mode="remote_global" if (location and "remote" in location.lower()) else None,
                    jd_text=plain,
                    posted_at=child.get("created_at"),
                    contact_email=email,
                )
            )
        return FetchResult(opportunities=opps, ok=True, source_label=label)
    except HttpFetchError as exc:
        return FetchResult(ok=False, error=str(exc), source_label=label)
    except Exception as exc:  # pragma: no cover
        return FetchResult(ok=False, error=f"HN parse error: {exc}", source_label=label)


def fetch_himalayas(
    client: PoliteHttpClient,
    *,
    country: str = "IN",
    hide_ai_training: bool = True,
    max_pages: int = 5,
) -> FetchResult:
    try:
        opps: list[RawOpportunity] = []
        for page in range(1, max_pages + 1):
            params = f"country={country}&page={page}"
            if hide_ai_training:
                params += "&ai_training=hide"
            url = f"https://himalayas.app/jobs/api/search?{params}"
            data = client.get_json(url)
            if not isinstance(data, dict) or "jobs" not in data:
                return FetchResult(ok=False, error="Unexpected Himalayas schema", source_label="himalayas")
            jobs = data["jobs"] or []
            if not jobs:
                break
            for item in jobs:
                company = item.get("companyName") or "Unknown"
                apply_url = item.get("applicationLink") or ""
                if not apply_url:
                    continue
                loc_list = item.get("locationRestrictions") or []
                loc_raw = ", ".join(loc_list) if loc_list else "Worldwide"
                pub = item.get("pubDate")
                if isinstance(pub, (int, float)):
                    posted_at = datetime.fromtimestamp(pub, tz=timezone.utc).isoformat()
                elif isinstance(pub, str) and pub.strip():
                    posted_at = pub.strip()
                else:
                    posted_at = None
                min_s, max_s, cur = item.get("minSalary"), item.get("maxSalary"), item.get("currency")
                comp = f"{cur or ''} {min_s}-{max_s}".strip() if (min_s or max_s) else None
                opps.append(
                    RawOpportunity(
                        company_name=company,
                        company_domain=_domain_from_url_or_name(apply_url, item.get("companySlug") or company),
                        title=item.get("title", ""),
                        external_req_id=item.get("slug"),
                        ats_platform="himalayas",
                        channel_tier=2,
                        apply_url=apply_url,
                        source_url=f"https://himalayas.app/companies/{item.get('companySlug', '')}/jobs/{item.get('slug', '')}",
                        location_raw=loc_raw,
                        work_mode="remote_in" if "india" in loc_raw.lower() else "remote_global",
                        comp_summary=comp,
                        comp_currency=cur,
                        jd_text=item.get("description") or "",
                        posted_at=posted_at,
                    )
                )
        return FetchResult(opportunities=opps, ok=True, source_label="himalayas")
    except HttpFetchError as exc:
        return FetchResult(ok=False, error=str(exc), source_label="himalayas")
    except Exception as exc:  # pragma: no cover
        return FetchResult(ok=False, error=f"Himalayas parse error: {exc}", source_label="himalayas")


def fetch_wwr_rss(client: PoliteHttpClient) -> FetchResult:
    url = "https://weworkremotely.com/remote-jobs.rss"
    try:
        xml_text = client.get_text(url)
        feed = feedparser.parse(xml_text)
        if (getattr(feed, "bozo", False) or not getattr(feed, "version", "")) and not feed.entries:
            return FetchResult(ok=False, error="Malformed or non-RSS WWR response", source_label="wwr_rss")
        opps: list[RawOpportunity] = []
        for entry in feed.entries:
            raw_title = getattr(entry, "title", "")
            if ":" in raw_title:
                company, title = [p.strip() for p in raw_title.split(":", 1)]
            else:
                company, title = "WWR Employer", raw_title.strip()
            link = getattr(entry, "link", "")
            if not link:
                continue
            posted_at = None
            raw_date = getattr(entry, "published", None)
            if raw_date:
                try:
                    posted_at = parsedate_to_datetime(raw_date).astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError):
                    posted_at = None
            region = getattr(entry, "region", None) or "Remote"
            opps.append(
                RawOpportunity(
                    company_name=company,
                    company_domain=_domain_from_url_or_name(None, company),
                    title=title,
                    external_req_id=getattr(entry, "id", None),
                    ats_platform="wwr",
                    channel_tier=2,
                    apply_url=link,
                    source_url=link,
                    location_raw=str(region),
                    work_mode="remote_global",
                    jd_text=getattr(entry, "summary", "") or "",
                    posted_at=posted_at,
                )
            )
        return FetchResult(opportunities=opps, ok=True, source_label="wwr_rss")
    except HttpFetchError as exc:
        return FetchResult(ok=False, error=str(exc), source_label="wwr_rss")
    except Exception as exc:  # pragma: no cover
        return FetchResult(ok=False, error=f"WWR parse error: {exc}", source_label="wwr_rss")


def fetch_remoteok(client: PoliteHttpClient) -> FetchResult:
    url = "https://remoteok.com/api"
    try:
        data = client.get_json(url)
        if not isinstance(data, list):
            return FetchResult(ok=False, error="Unexpected RemoteOK payload", source_label="remoteok")
        opps: list[RawOpportunity] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("position") or not item.get("url"):
                continue
            company = item.get("company") or "RemoteOK Employer"
            apply_url = item.get("apply_url") or item["url"]
            opps.append(
                RawOpportunity(
                    company_name=company,
                    company_domain=_domain_from_url_or_name(apply_url, company),
                    title=item["position"],
                    external_req_id=str(item["id"]) if item.get("id") is not None else None,
                    ats_platform="remoteok",
                    channel_tier=2,
                    apply_url=apply_url,
                    source_url=item["url"],
                    location_raw=item.get("location") or "Worldwide",
                    work_mode="remote_global",
                    jd_text=item.get("description") or "",
                    posted_at=item.get("date"),
                )
            )
        return FetchResult(opportunities=opps, ok=True, source_label="remoteok")
    except HttpFetchError as exc:
        return FetchResult(ok=False, error=str(exc), source_label="remoteok")
    except Exception as exc:  # pragma: no cover
        return FetchResult(ok=False, error=f"RemoteOK parse error: {exc}", source_label="remoteok")
