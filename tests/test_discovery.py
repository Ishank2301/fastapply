import json
from pathlib import Path

import httpx
import respx

from fastapply.discovery.ats_public import fetch_company_board
from fastapply.discovery.feeds import (
    fetch_himalayas,
    fetch_hn_who_is_hiring,
    fetch_remoteok,
    fetch_wwr_rss,
)
from fastapply.discovery.http_client import PoliteHttpClient, check_url_live
from fastapply.models import CompanySlug

FIXTURES = Path(__file__).parent / "fixtures"


def _client() -> PoliteHttpClient:
    return PoliteHttpClient(user_agent="FastApplyTest/0.1 (+mailto:test@example.dev)")


@respx.mock
def test_greenhouse_and_ashby_filters_unlisted():
    respx.get(url__regex=r".*/robots\.txt$").mock(return_value=httpx.Response(404))
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "greenhouse.json").read_text()))
    )
    respx.get("https://api.ashbyhq.com/posting-api/job-board/nova?includeCompensation=true").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ashby.json").read_text()))
    )
    c = _client()
    gh = fetch_company_board(
        CompanySlug(company_name="Acme", company_domain="acme.com", ats_platform="greenhouse", token="acme"),
        c,
    )
    assert gh.ok and len(gh.opportunities) == 1
    assert gh.opportunities[0].channel_tier == 2
    ash = fetch_company_board(
        CompanySlug(company_name="Nova", company_domain="nova.ai", ats_platform="ashby", token="nova"),
        c,
    )
    assert ash.ok and len(ash.opportunities) == 1
    assert ash.opportunities[0].external_req_id == "ash-1"
    assert ash.opportunities[0].comp_summary == "$80k - $110k"


@respx.mock
def test_lever_us_404_falls_back_to_eu():
    respx.get(url__regex=r".*/robots\.txt$").mock(return_value=httpx.Response(404))
    respx.get("https://api.lever.co/v0/postings/euroco?mode=json").mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://api.eu.lever.co/v0/postings/euroco?mode=json").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "lev-eu-1",
                    "text": "Backend Engineer",
                    "hostedUrl": "https://jobs.eu.lever.co/euroco/lev-eu-1",
                    "categories": {"location": "Remote"},
                    "descriptionPlain": "Go, Postgres",
                    "createdAt": 1798339200000,
                }
            ],
        )
    )
    res = fetch_company_board(
        CompanySlug(company_name="EuroCo", company_domain="euroco.eu", ats_platform="lever", token="euroco"),
        _client(),
    )
    assert res.ok and len(res.opportunities) == 1
    assert "eu.lever.co" in res.opportunities[0].apply_url


@respx.mock
def test_rippling_dedupes_multi_city_same_uuid():
    respx.get(url__regex=r".*/robots\.txt$").mock(return_value=httpx.Response(404))
    respx.get("https://api.rippling.com/platform/api/ats/v1/board/orbit/jobs").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "rippling.json").read_text()))
    )
    res = fetch_company_board(
        CompanySlug(company_name="Orbit", company_domain="orbit.io", ats_platform="rippling", token="orbit"),
        _client(),
    )
    assert res.ok and len(res.opportunities) == 1
    assert "Bengaluru" in (res.opportunities[0].location_raw or "")
    assert "Hyderabad" in (res.opportunities[0].location_raw or "")


@respx.mock
def test_workable_and_keka_and_robots_disallow():
    respx.get("https://www.workable.com/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://www.workable.com/api/accounts/wkco?details=true").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "shortcode": "WK1",
                        "title": "Software Engineer",
                        "url": "https://apply.workable.com/wkco/j/WK1/",
                        "city": "Pune",
                        "country": "India",
                        "description": "Python",
                    }
                ]
            },
        )
    )
    respx.get("https://indk.keka.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\nAllow: /careers\n")
    )
    respx.get("https://indk.keka.com/careers/api/embedjobs/default/active/pid-1").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 99,
                    "title": "SDE II",
                    "jobLocations": [{"cityName": "Bengaluru", "countryName": "India"}],
                    "description": "Node Postgres",
                    "skills": ["Node", "Postgres"],
                }
            ],
        )
    )
    respx.get("https://blocked.keka.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /\n")
    )
    c = _client()
    wk = fetch_company_board(
        CompanySlug(company_name="WkCo", company_domain="wkco.com", ats_platform="workable", token="wkco"),
        c,
    )
    assert wk.ok and len(wk.opportunities) == 1
    kk = fetch_company_board(
        CompanySlug(company_name="IndK", company_domain="indk.in", ats_platform="keka", token="indk", portal_id="pid-1"),
        c,
    )
    assert kk.ok and len(kk.opportunities) == 1
    blk = fetch_company_board(
        CompanySlug(company_name="Blocked", company_domain="blocked.in", ats_platform="keka", token="blocked", portal_id="pid-2"),
        c,
    )
    assert not blk.ok and "robots.txt" in (blk.error or "")


@respx.mock
def test_http_500_returns_ok_false_and_feeds_parse():
    respx.get(url__regex=r".*/robots\.txt$").mock(return_value=httpx.Response(404))
    respx.get("https://boards-api.greenhouse.io/v1/boards/broken/jobs?content=true").mock(
        return_value=httpx.Response(500)
    )
    respx.get("https://hn.algolia.com/api/v1/items/50716606").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "hn_algolia.json").read_text()))
    )
    him_route = respx.get("https://himalayas.app/jobs/api/search?country=IN&page=1&ai_training=hide").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "himalayas.json").read_text()))
    )
    respx.get("https://himalayas.app/jobs/api/search?country=IN&page=2&ai_training=hide").mock(
        return_value=httpx.Response(200, json={"jobs": []})
    )
    respx.get("https://weworkremotely.com/remote-jobs.rss").mock(
        return_value=httpx.Response(200, text=(FIXTURES / "wwr.rss").read_text())
    )
    respx.get("https://remoteok.com/api").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "remoteok.json").read_text()))
    )
    respx.get("https://dead.example/job/1").mock(return_value=httpx.Response(410))
    respx.get("https://timeout.example/job/2").mock(side_effect=httpx.ReadTimeout("timeout"))

    c = _client()
    bad = fetch_company_board(
        CompanySlug(company_name="Broken", company_domain="broken.com", ats_platform="greenhouse", token="broken"),
        c,
    )
    assert bad.ok is False and bad.opportunities == []

    hn = fetch_hn_who_is_hiring(c, thread_id="50716606")
    assert hn.ok and len(hn.opportunities) == 2
    assert hn.opportunities[0].channel_tier == 1
    assert hn.opportunities[0].contact_email == "founders@foundryai.dev"
    assert hn.opportunities[1].channel_tier == 2
    assert "ashbyhq.com" in hn.opportunities[1].apply_url

    him = fetch_himalayas(c, country="IN", hide_ai_training=True)
    assert him.ok and len(him.opportunities) == 1
    assert "ai_training=hide" in str(him_route.calls[0].request.url)

    wwr = fetch_wwr_rss(c)
    assert wwr.ok and len(wwr.opportunities) == 1

    rok = fetch_remoteok(c)
    assert rok.ok and len(rok.opportunities) == 1
    assert rok.opportunities[0].company_name == "VectorPulse"

    assert check_url_live("https://dead.example/job/1", c) is False
    assert check_url_live("https://timeout.example/job/2", c) is True
