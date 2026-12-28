from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from fastapply.db import Database
from fastapply.models import ContactRecord
from fastapply.referral.enrichment import EnrichmentClient


def test_public_first_short_circuits_api_calls():
    def _boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not hit paid enrichment APIs when public contact verified")

    client = EnrichmentClient(
        apollo_api_key="ap-secret-123",
        hunter_api_key="hu-secret-456",
        client=httpx.Client(transport=httpx.MockTransport(_boom)),
    )
    pub = ContactRecord(
        company_domain="acme.io",
        full_name="Jane Founder",
        role_persona="founder",
        email="jane@acme.io",
        verification="valid",
        source_type="hn",
        source_url="https://news.ycombinator.com/item?id=1",
    )
    out = client.enrich_company_contacts("acme.io", ["founder"], public_contacts=[pub])
    assert len(out) == 1
    assert out[0].email == "jane@acme.io"
    assert out[0].source_type == "hn"


@respx.mock
def test_apollo_hunter_millionverifier_waterfall_and_persona_ranking():
    respx.post("https://api.apollo.io/api/v1/mixed_people/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "people": [
                    {"name": "Bob Rec", "title": "Technical Recruiter", "email": "bob@acme.io"},
                    {"name": "Alice CTO", "title": "Co-founder & CTO", "email": "alice@acme.io"},
                    {"name": "Bad Addr", "title": "Engineer", "email": "bad@acme.io"},
                ]
            },
        )
    )
    respx.get("https://api.hunter.io/v2/email-verifier").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "data": {
                    "result": (
                        "deliverable"
                        if req.url.params["email"] == "alice@acme.io"
                        else "risky"
                        if req.url.params["email"] == "bob@acme.io"
                        else "undeliverable"
                    )
                }
            },
        )
    )
    respx.get("https://api.millionverifier.com/api/v3/").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={"result": "catch_all" if req.url.params["email"] == "bob@acme.io" else "invalid"},
        )
    )
    client = EnrichmentClient(
        apollo_api_key="ap-key",
        hunter_api_key="hu-key",
        millionverifier_api_key="mv-key",
    )
    contacts = client.enrich_company_contacts("acme.io", ["engineering"], country_code="US")
    # Undeliverable dropped; founder ranked before recruiter; catch_all preserved as non-auto-sendable
    assert [c.email for c in contacts] == ["alice@acme.io", "bob@acme.io"]
    assert contacts[0].role_persona == "founder"
    assert contacts[0].verification == "valid"
    assert contacts[0].source_type == "apollo"
    assert contacts[0].country_code == "US"
    assert contacts[1].verification == "catch_all"


@respx.mock
def test_enrichment_redacts_api_keys_on_http_errors():
    ap_secret = "APOLLO_SECRET_TOKEN_XYZ"
    hu_secret = "HUNTER_SECRET_TOKEN_ABC"
    mv_secret = "MV_SECRET_TOKEN_999"

    respx.post("https://api.apollo.io/api/v1/mixed_people/search").mock(return_value=httpx.Response(401))
    respx.get("https://api.hunter.io/v2/domain-search").mock(return_value=httpx.Response(429))
    respx.get("https://api.hunter.io/v2/email-verifier").mock(return_value=httpx.Response(401))
    respx.get("https://api.millionverifier.com/api/v3/").mock(return_value=httpx.Response(401))

    client = EnrichmentClient(
        apollo_api_key=ap_secret,
        hunter_api_key=hu_secret,
        millionverifier_api_key=mv_secret,
    )
    with pytest.raises(RuntimeError) as exc1:
        client.enrich_company_contacts("acme.io", ["backend"])
    assert ap_secret not in str(exc1.value) and hu_secret not in str(exc1.value)

    with pytest.raises(RuntimeError) as exc2:
        client.verify_email("someone@acme.io")
    assert hu_secret not in str(exc2.value) and mv_secret not in str(exc2.value)


def test_db_contact_upsert_and_dnc_persistence(tmp_path: Path):
    db = Database(tmp_path / "c.db")
    db.migrate()
    c = ContactRecord(
        company_domain="acme.io",
        full_name="Alice CTO",
        role_persona="founder",
        email="alice@acme.io",
        verification="valid",
        source_type="self_published_github",
        source_url="https://github.com/alice",
        country_code="IN",
    )
    cid1 = db.upsert_contact(c)
    cid2 = db.upsert_contact(c.model_copy(update={"full_name": "Alice Updated"}))
    assert cid1 == cid2
    rows = db.list_contacts_for_company("acme.io")
    assert len(rows) == 1
    assert rows[0]["source_type"] == "self_published_github"
    assert rows[0]["full_name"] == "Alice Updated"

    db.set_contact_dnc("alice@acme.io", "opt_out")
    rows2 = db.list_contacts_for_company("acme.io")
    assert rows2[0]["do_not_contact"] == 1
    assert rows2[0]["dnc_reason"] == "opt_out"
    db.close()
