from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapply.models import CareerLedger, FactLintResult

_PCT_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.IGNORECASE)
_CURRENCY_RE = re.compile(
    r"(?:(₹|\$|€|£|rs\.?|inr|usd|eur|gbp|cad|sgd|aud)\s*(\d[\d,]*(?:\.\d+)?)\s*(k|m|b|lpa|cr|crore|lakhs?|l)?\b|"
    r"\b(\d[\d,]*(?:\.\d+)?)\s*(lpa|crore|cr|lakhs?|l)\b)",
    re.IGNORECASE,
)
_METRIC_RE = re.compile(
    r"([+-]?\d[\d,]*(?:\.\d+)?)\s*(k|m|b|thousand|million|billion)?\s*"
    r"(rps|qps|req/s|requests/day|events/day|hrs/week|hours\s+per\s+week|hours/week|days?|users|teams|engineers|microservices|ms|x|years?|yrs?|months?|mo)\b",
    re.IGNORECASE,
)
_GPA_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(?:gpa|cgpa)\b", re.IGNORECASE)
_YEAR_RANGE_RE = re.compile(r"\b(19\d{2}|20\d{2})\s*[-–—]\s*(19\d{2}|20\d{2}|present)\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_DEGREE_RE = re.compile(r"\b(B\.?Tech|M\.?Tech|B\.?S\.?|M\.?S\.?|B\.?E\.?|M\.?E\.?|MBA|Ph\.?D\.?)\b")
_ENTITY_CLAIM_RE = re.compile(
    r"\b(?:worked at|at|joined|from|graduated from|studied at)\s+([A-Z][A-Za-z0-9&.\-]+(?:\s+[A-Z][A-Za-z0-9&.\-]+){0,3})",
)

_SCALE = {
    "": 1.0,
    "k": 1_000.0,
    "thousand": 1_000.0,
    "m": 1_000_000.0,
    "million": 1_000_000.0,
    "b": 1_000_000_000.0,
    "billion": 1_000_000_000.0,
}
_CUR_NORM = {"rs": "₹", "inr": "₹", "usd": "$", "eur": "€", "gbp": "£"}
_CUR_UNIT_NORM = {"l": "lakh", "lakh": "lakh", "lakhs": "lakh", "cr": "crore", "crore": "crore", "lpa": "lpa"}
_UNIT_NORM = {
    "year": "yr",
    "years": "yr",
    "yr": "yr",
    "yrs": "yr",
    "month": "mo",
    "months": "mo",
    "mo": "mo",
    "day": "day",
    "days": "day",
    "hours per week": "hrs/week",
    "hours/week": "hrs/week",
    "hrs/week": "hrs/week",
}

_KNOWN_SKILLS_VOCAB = (
    "Python",
    "Go",
    "Rust",
    "Java",
    "Kotlin",
    "Swift",
    "Scala",
    "Ruby",
    "PHP",
    "C++",
    "TypeScript",
    "JavaScript",
    "Node",
    "Node.js",
    "React",
    "Vue",
    "Angular",
    "Next.js",
    "Django",
    "Flask",
    "FastAPI",
    "Rails",
    "Postgres",
    "PostgreSQL",
    "MySQL",
    "SQLite",
    "MongoDB",
    "Cassandra",
    "Redis",
    "Kafka",
    "Docker",
    "Kubernetes",
    "Terraform",
    "Snowflake",
    "Spark",
    "Airflow",
    "AWS",
    "GCP",
    "Azure",
    "GraphQL",
    "REST",
    "Distributed Systems",
    "Salesforce",
    "SAP",
)
# Short/common English words matched case-sensitively to avoid "go"/"rest" prose false positives.
_CASE_SENSITIVE_SKILLS = {"Go", "REST", "Node"}


def _norm_number(num_str: str, suffix: str = "") -> str:
    sign = "-" if num_str.startswith("-") else ""
    clean = num_str.lstrip("+-").replace(",", "")
    val = float(clean) * _SCALE.get(suffix.lower(), 1.0)
    formatted = str(int(val)) if val.is_integer() else f"{val:.4f}".rstrip("0").rstrip(".")
    return f"{sign}{formatted}"


def _extract_tokens(text: str) -> set[tuple[str, str]]:
    tokens: set[tuple[str, str]] = set()
    for m in _PCT_RE.finditer(text):
        tokens.add(("pct", _norm_number(m.group(1))))
    for m in _CURRENCY_RE.finditer(text):
        if m.group(2):
            cur_raw = (m.group(1) or "").lower().rstrip(".")
            cur = _CUR_NORM.get(cur_raw, cur_raw)
            unit_raw = (m.group(3) or "").lower()
            if unit_raw in ("k", "m", "b"):
                val = _norm_number(m.group(2), unit_raw)
                tokens.add(("cur", f"{cur}:{val}"))
            elif unit_raw:
                val = _norm_number(m.group(2))
                tokens.add(("cur", f"{cur}:{val}:{_CUR_UNIT_NORM.get(unit_raw, unit_raw)}"))
            else:
                val = _norm_number(m.group(2))
                tokens.add(("cur", f"{cur}:{val}"))
        else:
            val = _norm_number(m.group(4))
            unit_raw = (m.group(5) or "").lower()
            tokens.add(("cur", f"{val}:{_CUR_UNIT_NORM.get(unit_raw, unit_raw)}"))
    for m in _METRIC_RE.finditer(text):
        val = _norm_number(m.group(1), m.group(2) or "")
        unit_key = re.sub(r"\s+", " ", m.group(3).lower())
        unit = _UNIT_NORM.get(unit_key, unit_key)
        tokens.add(("metric", f"{val}:{unit}"))
    for m in _GPA_RE.finditer(text):
        tokens.add(("gpa", f"{_norm_number(m.group(1))}/{_norm_number(m.group(2))}"))
    for m in _YEAR_RE.finditer(text):
        tokens.add(("year", m.group(1)))
    return tokens


def _ledger_corpus(ledger: CareerLedger) -> str:
    parts = [ledger.summary, ledger.location]
    for exp in ledger.experiences:
        parts.extend([exp.company, exp.title, exp.location, exp.start_date, exp.end_date, *exp.highlights])
    for proj in ledger.projects:
        parts.extend([proj.name, proj.start_date or "", proj.end_date or "", *proj.highlights])
    for edu in ledger.education:
        parts.extend([edu.institution, edu.degree, edu.field, edu.start_date, edu.end_date, edu.gpa or ""])
    parts.extend(sorted(ledger.verified_skills))
    return "\n".join(parts)


def _allowed_year_ranges(ledger: CareerLedger, year_now: int) -> set[tuple[str, str]]:
    ranges: set[tuple[str, str]] = set()
    for exp in ledger.experiences:
        s = exp.start_date[:4]
        e = str(year_now) if exp.end_date.lower() == "present" else exp.end_date[:4]
        ranges.add((s, e))
    for proj in ledger.projects:
        if proj.start_date and proj.end_date:
            s = proj.start_date[:4]
            e = str(year_now) if proj.end_date.lower() == "present" else proj.end_date[:4]
            ranges.add((s, e))
    for edu in ledger.education:
        ranges.add((edu.start_date[:4], edu.end_date[:4]))
    return ranges


def lint_generated_text(
    generated_text: str,
    ledger: CareerLedger,
    *,
    locked_overrides: dict[str, object] | None = None,
    current_year: int | None = None,
) -> FactLintResult:
    violations: list[str] = []
    year_now = current_year or datetime.now(timezone.utc).year

    corpus = _ledger_corpus(ledger)
    allowed_tokens = _extract_tokens(corpus)
    if any(
        e.end_date.lower() == "present" for e in ledger.experiences
    ) or any((p.end_date or "").lower() == "present" for p in ledger.projects):
        allowed_tokens.add(("year", str(year_now)))
    # Also allow locked notice_period_days explicitly if numeric.
    if isinstance(ledger.locked_answers.notice_period_days, int):
        allowed_tokens.add(("metric", f"{ledger.locked_answers.notice_period_days}:day"))

    found_tokens = _extract_tokens(generated_text)
    for tok in sorted(found_tokens):
        if tok not in allowed_tokens:
            violations.append(f"unverified_{tok[0]}:{tok[1]}")
    checked = len(found_tokens)

    # Check exact year ranges so spliced pairs like "SignalCraft (2022-2026)" fail.
    allowed_ranges = _allowed_year_ranges(ledger, year_now)
    for m in _YEAR_RANGE_RE.finditer(generated_text):
        s_y = m.group(1)
        e_y = str(year_now) if m.group(2).lower() == "present" else m.group(2)
        checked += 1
        if (s_y, e_y) not in allowed_ranges:
            violations.append(f"unverified_year_range:{s_y}-{e_y}")

    # Check degree abbreviations.
    ledger_degrees = {e.degree.lower().replace(".", "") for e in ledger.education}
    for m in _DEGREE_RE.finditer(generated_text):
        deg = m.group(1)
        checked += 1
        if deg.lower().replace(".", "") not in ledger_degrees:
            violations.append(f"unverified_degree:{deg}")

    # Check claimed employers/institutions against ledger entities + location.
    known_entities = {
        v.lower()
        for v in (
            [e.company for e in ledger.experiences]
            + [e.institution for e in ledger.education]
            + [p.name for p in ledger.projects]
            + [ledger.location.split(",")[0].strip(), ledger.location]
        )
        if v
    }
    for m in _ENTITY_CLAIM_RE.finditer(generated_text):
        entity = m.group(1).strip().rstrip(".,")
        checked += 1
        el = entity.lower()
        if not any(el in ke or ke in el for ke in known_entities):
            violations.append(f"unverified_entity:{entity}")

    # Check prohibited claims.
    gen_lower = generated_text.lower()
    for claim in ledger.prohibited_claims:
        c = claim.strip().lower()
        if c and re.search(rf"(?<![a-z0-9]){re.escape(c)}(?![a-z0-9])", gen_lower):
            violations.append(f"prohibited_claim:{claim}")

    # Check known skill vocabulary against verified_skills + corpus.
    verified_lower = {s.lower() for s in ledger.verified_skills}
    corpus_lower = corpus.lower()
    for skill in _KNOWN_SKILLS_VOCAB:
        if skill in _CASE_SENSITIVE_SKILLS:
            matched = bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(skill)}(?![A-Za-z0-9])", generated_text))
        else:
            matched = bool(re.search(rf"(?<![a-z0-9]){re.escape(skill.lower())}(?![a-z0-9])", gen_lower))
        if matched:
            checked += 1
            if skill.lower() not in verified_lower and not re.search(
                rf"(?<![a-z0-9]){re.escape(skill.lower())}(?![a-z0-9])", corpus_lower
            ):
                violations.append(f"unverified_skill:{skill}")

    # Strict type-aware locked answer equality (prevents True == 1 bypass).
    if locked_overrides:
        locked_dump = ledger.locked_answers.model_dump()
        for key, val in locked_overrides.items():
            if key in locked_dump:
                expected = locked_dump[key]
                if type(expected) is not type(val) or expected != val:
                    violations.append(f"locked_answer_mismatch:{key}={val!r}!={expected!r}")

    return FactLintResult(passed=not violations, violations=violations, checked_tokens=checked)
