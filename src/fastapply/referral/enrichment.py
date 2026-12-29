from __future__ import annotations

import logging
import re

import httpx

from fastapply.models import ContactRecord, RolePersona, VerificationStatus

_QUERY_SECRET_RE = re.compile(r"([?&](?:api_key|api|token|key)=)[^&\s]+", re.IGNORECASE)


class _QuerySecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if _QUERY_SECRET_RE.search(msg):
            record.msg = _QUERY_SECRET_RE.sub(r"\1REDACTED", msg)
            record.args = ()
        return True


def _install_redaction_filter() -> None:
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _QuerySecretRedactionFilter) for f in logger.filters):
            logger.addFilter(_QuerySecretRedactionFilter())


_install_redaction_filter()

_PERSONA_RANK: dict[str, int] = {
    "founder": 0,
    "hm": 1,
    "alumni": 2,
    "team_ic": 3,
    "recruiter": 4,
}


def classify_persona(title: str) -> RolePersona:
    t = (title or "").lower()
    if any(k in t for k in ("founder", "co-founder", "cofounder", "cto", "ceo")):
        return "founder"
    if any(k in t for k in ("engineering manager", "head of", "vp ", "director", "tech lead", "staff engineer")):
        return "hm"
    if any(k in t for k in ("recruiter", "talent", "people ops", "hr ")):
        return "recruiter"
    return "team_ic"


class EnrichmentClient:
    """Public-first referral enrichment waterfall: Public -> Apollo -> Hunter -> MillionVerifier.

    Zero DIY SMTP probing (Spamhaus risk). All HTTP errors redact API keys.
    """

    def __init__(
        self,
        apollo_api_key: str | None = None,
        hunter_api_key: str | None = None,
        millionverifier_api_key: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.apollo_api_key = apollo_api_key or None
        self.hunter_api_key = hunter_api_key or None
        self.millionverifier_api_key = millionverifier_api_key or None
        self._client = client

    def _http(self) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        return httpx.Client(timeout=15.0), True

    def verify_email(self, email: str) -> VerificationStatus:
        """Verify deliverability via Hunter or MillionVerifier API (never raw SMTP sockets)."""
        errors: list[str] = []
        http, own = self._http()
        try:
            if self.hunter_api_key:
                try:
                    resp = http.get(
                        "https://api.hunter.io/v2/email-verifier",
                        params={"email": email, "api_key": self.hunter_api_key},
                    )
                    if resp.status_code >= 400:
                        errors.append(f"Hunter verify HTTP {resp.status_code}")
                    else:
                        try:
                            data = resp.json()
                        except ValueError:
                            errors.append("Hunter verify invalid JSON")
                            data = None
                        if isinstance(data, dict):
                            result = str(((data.get("data") or {}).get("result") or "")).lower()
                            if result == "deliverable":
                                return "valid"
                            if result == "undeliverable":
                                return "invalid"
                            if result == "risky" and not self.millionverifier_api_key:
                                return "catch_all"
                except httpx.HTTPError as exc:
                    errors.append(f"Hunter verify network error ({type(exc).__name__})")

            if self.millionverifier_api_key:
                try:
                    resp = http.get(
                        "https://api.millionverifier.com/api/v3/",
                        params={"api": self.millionverifier_api_key, "email": email, "timeout": 10},
                    )
                    if resp.status_code >= 400:
                        errors.append(f"MillionVerifier HTTP {resp.status_code}")
                    else:
                        try:
                            data = resp.json()
                        except ValueError:
                            errors.append("MillionVerifier invalid JSON")
                            data = None
                        if isinstance(data, dict):
                            result = str(data.get("result") or "").lower()
                            if result == "ok":
                                return "valid"
                            if result == "catch_all":
                                return "catch_all"
                            if result in ("invalid", "disposable"):
                                return "invalid"
                            return "unverified"
                except httpx.HTTPError as exc:
                    errors.append(f"MillionVerifier network error ({type(exc).__name__})")
        finally:
            if own:
                http.close()

        if errors:
            raise RuntimeError(f"Email verification failed: {'; '.join(errors)}")
        return "unverified"

    def _search_apollo(
        self, company_domain: str, role_keywords: list[str], country_code: str | None
    ) -> list[ContactRecord]:
        if not self.apollo_api_key:
            return []
        http, own = self._http()
        try:
            resp = http.post(
                "https://api.apollo.io/api/v1/mixed_people/search",
                headers={"X-Api-Key": self.apollo_api_key, "Content-Type": "application/json"},
                json={
                    "q_organization_domains": company_domain,
                    "person_titles": role_keywords,
                    "per_page": 10,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Apollo search failed (status={resp.status_code})")
            people = resp.json().get("people") or []
            out: list[ContactRecord] = []
            for p in people:
                email = (p.get("email") or "").strip().lower()
                if not email or "@" not in email:
                    continue
                out.append(
                    ContactRecord(
                        company_domain=company_domain.lower(),
                        full_name=str(p.get("name") or email.split("@")[0]),
                        role_persona=classify_persona(str(p.get("title") or "")),
                        email=email,
                        verification="unverified",
                        source_type="apollo",
                        source_url="https://api.apollo.io/api/v1/mixed_people/search",
                        country_code=country_code,
                    )
                )
            return out
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Apollo search network error ({type(exc).__name__})") from None
        finally:
            if own:
                http.close()

    def _search_hunter(
        self, company_domain: str, country_code: str | None
    ) -> list[ContactRecord]:
        if not self.hunter_api_key:
            return []
        http, own = self._http()
        try:
            resp = http.get(
                "https://api.hunter.io/v2/domain-search",
                params={"domain": company_domain, "api_key": self.hunter_api_key, "limit": 10},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Hunter domain-search failed (status={resp.status_code})")
            emails = ((resp.json().get("data") or {}).get("emails")) or []
            out: list[ContactRecord] = []
            for e in emails:
                addr = (e.get("value") or "").strip().lower()
                if not addr or "@" not in addr:
                    continue
                first = str(e.get("first_name") or "").strip()
                last = str(e.get("last_name") or "").strip()
                name = f"{first} {last}".strip() or addr.split("@")[0]
                out.append(
                    ContactRecord(
                        company_domain=company_domain.lower(),
                        full_name=name,
                        role_persona=classify_persona(str(e.get("position") or "")),
                        email=addr,
                        verification="unverified",
                        source_type="hunter",
                        source_url="https://api.hunter.io/v2/domain-search",
                        country_code=country_code,
                    )
                )
            return out
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Hunter domain-search network error ({type(exc).__name__})") from None
        finally:
            if own:
                http.close()

    def enrich_company_contacts(
        self,
        company_domain: str,
        role_keywords: list[str],
        *,
        public_contacts: list[ContactRecord] | None = None,
        country_code: str | None = None,
    ) -> list[ContactRecord]:
        target_dom = company_domain.strip().lower()
        if public_contacts:
            verified_public = [
                c
                for c in public_contacts
                if c.verification == "valid"
                and not c.do_not_contact
                and c.company_domain.strip().lower() == target_dom
            ]
            if verified_public:
                return sorted(verified_public, key=lambda c: _PERSONA_RANK.get(c.role_persona, 9))

        candidates: list[ContactRecord] = []
        provider_errors: list[str] = []

        # Step 2: Apollo -> Hunter waterfall.
        if self.apollo_api_key:
            try:
                candidates.extend(self._search_apollo(company_domain, role_keywords, country_code))
            except RuntimeError as exc:
                provider_errors.append(str(exc))

        if not candidates and self.hunter_api_key:
            try:
                candidates.extend(self._search_hunter(company_domain, country_code))
            except RuntimeError as exc:
                provider_errors.append(str(exc))

        if not candidates and provider_errors:
            raise RuntimeError(f"Enrichment failed: {'; '.join(provider_errors)}")

        # Step 3: Mandatory verification gate; drop invalid addresses; preserve provenance.
        verified: list[ContactRecord] = []
        seen: set[str] = set()
        for c in candidates:
            em = c.email.strip().lower()
            if em in seen:
                continue
            seen.add(em)
            status = self.verify_email(em) if (self.hunter_api_key or self.millionverifier_api_key) else c.verification
            if status == "invalid":
                continue
            verified.append(c.model_copy(update={"email": em, "verification": status}))

        verified.sort(key=lambda c: (_PERSONA_RANK.get(c.role_persona, 9), 0 if c.verification == "valid" else 1))
        return verified
