from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapply.models import CareerLedger
from fastapply.tailor.sanitizer import sanitize_jd_html

# Common English words matched case-sensitively to avoid "go"/"rest"/"r" false positives.
_CASE_SENSITIVE_TERMS: frozenset[str] = frozenset({"Go", "REST", "Node", "R", "C", "CV"})

# Exact synonym aliases mapping JD wording -> canonical terms (never injects unverified skills).
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "RAG": ("rag", "retrieval-augmented generation", "retrieval augmented generation"),
    "LLMs": ("llm", "llms", "large language model", "large language models"),
    "Multi-Agent Systems": ("multi-agent", "multi agent", "agentic ai", "agentic workflow", "ai agents", "agentic"),
    "Computer Vision": ("computer vision", "image classification", "object detection", "defect detection"),
    "NLP": ("nlp", "natural language processing"),
    "Machine Learning": ("machine learning", "ml engineer", "ml models"),
    "Deep Learning": ("deep learning", "neural networks"),
    "Generative AI": ("generative ai", "genai", "gen ai"),
    "PostgreSQL": ("postgresql", "postgres"),
    "SQL": ("sql", "structured query language"),
    "Scikit-learn": ("scikit-learn", "scikit learn", "sklearn"),
    "TensorFlow": ("tensorflow", "tf"),
    "TensorFlow Lite": ("tensorflow lite", "tflite", "tf lite"),
    "PyTorch": ("pytorch", "torch", "distributeddataparallel", "ddp"),
    "QLoRA Fine-Tuning": ("qlora", "lora", "fine-tuning", "fine tuning", "peft"),
    "PEFT": ("peft", "qlora", "lora"),
    "Prompt Engineering": ("prompt engineering", "prompting"),
    "REST APIs": ("rest api", "rest apis", "restful", "REST"),
    "Node.js": ("node.js", "nodejs", "Node"),
    "Next.js": ("next.js", "nextjs"),
    "OpenAI APIs": ("openai", "openai api", "openai apis", "gpt-4", "gpt-4o"),
    "Gemini API": ("gemini", "gemini api", "google gemini"),
    "LangChain": ("langchain",),
    "LangGraph": ("langgraph",),
    "CrewAI": ("crewai",),
    "AutoGen": ("autogen",),
    "FAISS": ("faiss",),
    "ChromaDB": ("chromadb", "chroma db", "chroma"),
    "Pinecone": ("pinecone",),
    "ETL": ("etl", "data pipeline", "data pipelines", "data preprocessing"),
    "Hyperparameter Optimization": ("hyperparameter", "hpo", "grid search"),
    "Data Analytics": ("data analytics", "data analysis", "analytics"),
    "Data Science": ("data science",),
    "GitHub Actions": ("github actions", "ci/cd"),
    "AWS": ("aws", "amazon web services", "ec2", "s3", "lambda"),
    "EC2": ("ec2",),
    "S3": ("s3",),
    "Lambda": ("aws lambda", "lambda"),
}

# Curated AI/ML/Data/Analytics/Backend/Cloud JD vocabulary for honest coverage + gap detection.
_JD_TECH_VOCAB: tuple[str, ...] = (
    "Python",
    "SQL",
    "TypeScript",
    "JavaScript",
    "Java",
    "C++",
    "Go",
    "Rust",
    "Scala",
    "R",
    "PyTorch",
    "TensorFlow",
    "TensorFlow Lite",
    "Keras",
    "Scikit-learn",
    "XGBoost",
    "LightGBM",
    "CatBoost",
    "Pandas",
    "NumPy",
    "Polars",
    "SciPy",
    "OpenCV",
    "Hugging Face",
    "Transformers",
    "CNNs",
    "RNNs",
    "Computer Vision",
    "NLP",
    "Machine Learning",
    "Deep Learning",
    "Transfer Learning",
    "LLMs",
    "RAG",
    "Generative AI",
    "Multi-Agent Systems",
    "LangChain",
    "LangGraph",
    "LlamaIndex",
    "CrewAI",
    "AutoGen",
    "OpenAI APIs",
    "Gemini API",
    "Anthropic",
    "Ollama",
    "vLLM",
    "QLoRA Fine-Tuning",
    "PEFT",
    "Prompt Engineering",
    "Sentence-Transformers",
    "RLHF",
    "MLflow",
    "Weights & Biases",
    "Kubeflow",
    "Airflow",
    "Spark",
    "PySpark",
    "dbt",
    "Kafka",
    "Snowflake",
    "BigQuery",
    "Databricks",
    "Redshift",
    "Tableau",
    "Power BI",
    "Looker",
    "Excel",
    "A/B Testing",
    "Statistics",
    "ETL",
    "Data Analytics",
    "Data Science",
    "FastAPI",
    "Flask",
    "Django",
    "React",
    "Next.js",
    "Node.js",
    "Vite",
    "Tailwind CSS",
    "SQLAlchemy",
    "REST APIs",
    "GraphQL",
    "Streamlit",
    "PostgreSQL",
    "MySQL",
    "SQLite",
    "MongoDB",
    "Redis",
    "FAISS",
    "ChromaDB",
    "Pinecone",
    "Qdrant",
    "Weaviate",
    "Docker",
    "Kubernetes",
    "Terraform",
    "Git",
    "GitHub",
    "GitHub Actions",
    "AWS",
    "GCP",
    "Azure",
    "EC2",
    "S3",
    "Lambda",
    "Jupyter",
)

_SKILL_CATEGORY_MAP: dict[str, str] = {
    # Languages
    "python": "Languages",
    "sql": "Languages",
    "typescript": "Languages",
    "javascript": "Languages",
    "java": "Languages",
    "c++": "Languages",
    "go": "Languages",
    "rust": "Languages",
    # AI & LLM
    "langchain": "AI & LLM",
    "langgraph": "AI & LLM",
    "crewai": "AI & LLM",
    "autogen": "AI & LLM",
    "openai apis": "AI & LLM",
    "gemini api": "AI & LLM",
    "ollama": "AI & LLM",
    "rag": "AI & LLM",
    "llms": "AI & LLM",
    "qlora fine-tuning": "AI & LLM",
    "peft": "AI & LLM",
    "prompt engineering": "AI & LLM",
    "multi-agent systems": "AI & LLM",
    "sentence-transformers": "AI & LLM",
    "generative ai": "AI & LLM",
    # ML & Deep Learning
    "tensorflow": "ML & Deep Learning",
    "tensorflow lite": "ML & Deep Learning",
    "pytorch": "ML & Deep Learning",
    "scikit-learn": "ML & Deep Learning",
    "keras": "ML & Deep Learning",
    "opencv": "ML & Deep Learning",
    "cnns": "ML & Deep Learning",
    "rnns": "ML & Deep Learning",
    "transformers": "ML & Deep Learning",
    "transfer learning": "ML & Deep Learning",
    "computer vision": "ML & Deep Learning",
    "deep learning": "ML & Deep Learning",
    "machine learning": "ML & Deep Learning",
    "data augmentation": "ML & Deep Learning",
    "hyperparameter optimization": "ML & Deep Learning",
    "nlp": "ML & Deep Learning",
    # Data & Vector Databases
    "postgresql": "Data & Vector DBs",
    "postgres": "Data & Vector DBs",
    "sqlite": "Data & Vector DBs",
    "faiss": "Data & Vector DBs",
    "chromadb": "Data & Vector DBs",
    "pinecone": "Data & Vector DBs",
    "etl": "Data & Vector DBs",
    "redis": "Data & Vector DBs",
    "kafka": "Data & Vector DBs",
    # Backend & Full Stack
    "fastapi": "Backend & Full Stack",
    "flask": "Backend & Full Stack",
    "react": "Backend & Full Stack",
    "next.js": "Backend & Full Stack",
    "vite": "Backend & Full Stack",
    "tailwind css": "Backend & Full Stack",
    "sqlalchemy": "Backend & Full Stack",
    "rest apis": "Backend & Full Stack",
    "rest": "Backend & Full Stack",
    "node": "Backend & Full Stack",
    "node.js": "Backend & Full Stack",
    "streamlit": "Backend & Full Stack",
    "graphql": "Backend & Full Stack",
    # Cloud & DevOps
    "docker": "Cloud & DevOps",
    "kubernetes": "Cloud & DevOps",
    "git": "Cloud & DevOps",
    "github": "Cloud & DevOps",
    "github actions": "Cloud & DevOps",
    "aws": "Cloud & DevOps",
    "ec2": "Cloud & DevOps",
    "s3": "Cloud & DevOps",
    "lambda": "Cloud & DevOps",
    "jupyter": "Cloud & DevOps",
}

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "your", "will", "have",
        "are", "you", "our", "who", "work", "team", "role", "about", "into", "using",
        "build", "building", "strong", "experience", "looking", "years", "new", "grad",
        "intern", "internship", "engineer", "analyst", "scientist", "remote", "india",
    }
)
_QUANT_BONUS_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|x|×|ms|gb|mb|k|m|\+)\b", re.IGNORECASE)
_PAGE_MARKER_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")


@dataclass
class TunedResumePlan:
    role_title: str
    tailored_summary: str
    selected_experience_ids: list[str]
    ordered_experience_highlights: dict[str, list[str]]
    selected_project_ids: list[str]
    ordered_project_highlights: dict[str, list[str]]
    grouped_skills: list[tuple[str, list[str]]]
    matched_verified_skills: list[str]
    missing_jd_keywords: list[str]
    keyword_coverage_pct: float
    ats_checks: dict[str, Any] = field(default_factory=dict)
    recommendations: list[str] = field(default_factory=list)

    def to_report_dict(self) -> dict[str, Any]:
        return {
            "role_title": self.role_title,
            "keyword_coverage_pct": self.keyword_coverage_pct,
            "matched_verified_skills": self.matched_verified_skills,
            "missing_jd_keywords": self.missing_jd_keywords,
            "selected_experience_ids": self.selected_experience_ids,
            "selected_project_ids": self.selected_project_ids,
            "ats_checks": self.ats_checks,
            "recommendations": self.recommendations,
        }


def _term_in_text(text: str, term: str) -> bool:
    t = term.strip()
    if not t:
        return False
    flags = 0 if t in _CASE_SENSITIVE_TERMS else re.IGNORECASE
    escaped = re.escape(t)
    # Word boundaries that still handle C++, Node.js, Next.js, CI/CD properly.
    return bool(re.search(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", text, flags=flags))


def _matches_term_or_alias(text: str, canonical: str) -> bool:
    if _term_in_text(text, canonical):
        return True
    for alias in _SYNONYMS.get(canonical, ()):
        if _term_in_text(text, alias):
            return True
    return False


def _content_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z][a-z0-9+#.-]{2,}", text.lower())
        if tok not in _STOP_WORDS
    }


def extract_jd_keywords(jd_text: str) -> list[str]:
    """Extract ordered, deduplicated technical/domain requirements from a sanitized JD."""
    clean = sanitize_jd_html(jd_text)
    found: list[str] = []
    seen_lower: set[str] = set()
    for term in _JD_TECH_VOCAB:
        if _matches_term_or_alias(clean, term):
            key = term.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                found.append(term)
    return found


def _score_bullet(
    bullet: str,
    jd_tokens: set[str],
    matched_verified: list[str],
    jd_weights: Counter[str],
) -> tuple[float, int]:
    skill_hits = sum(1 for sk in matched_verified if _matches_term_or_alias(bullet, sk))
    b_tokens = _content_tokens(bullet)
    overlap_weight = sum(jd_weights.get(t, 1) for t in (b_tokens & jd_tokens))
    quant_bonus = 1.5 if _QUANT_BONUS_RE.search(bullet) else 0.0
    return (skill_hits * 4.0 + overlap_weight * 0.6 + quant_bonus, skill_hits)


def _group_skills_for_ats(
    verified_skills: set[str],
    matched_set_lower: set[str],
) -> list[tuple[str, list[str]]]:
    buckets: dict[str, list[str]] = {}
    for skill in sorted(verified_skills):
        cat = _SKILL_CATEGORY_MAP.get(skill.lower(), "Other Skills")
        buckets.setdefault(cat, []).append(skill)

    # Sort skills within each category so JD-matched skills appear FIRST.
    ranked_cats: list[tuple[int, int, str, list[str]]] = []
    cat_order = [
        "AI & LLM",
        "ML & Deep Learning",
        "Languages",
        "Data & Vector DBs",
        "Backend & Full Stack",
        "Cloud & DevOps",
        "Other Skills",
    ]
    for idx, cat in enumerate(cat_order):
        skills = buckets.get(cat, [])
        if not skills:
            continue
        sorted_skills = sorted(
            skills,
            key=lambda s: (0 if s.lower() in matched_set_lower else 1, s.lower()),
        )
        hits = sum(1 for s in sorted_skills if s.lower() in matched_set_lower)
        ranked_cats.append((-hits, idx, cat, sorted_skills))
    ranked_cats.sort()
    return [(cat, items) for _, _, cat, items in ranked_cats]


def _build_factual_summary(
    ledger: CareerLedger,
    role_title: str,
    matched_verified: list[str],
) -> str:
    """Build a crisp 2-sentence ATS-aligned summary strictly from verified skills & education."""
    top_skills = matched_verified[:6]
    role_l = role_title.lower()
    if any(k in role_l for k in ("data analyst", "analytics", "business analyst")):
        focus = "data analytics, SQL ETL pipelines, and Python-backed AI tooling"
    elif any(k in role_l for k in ("data scientist", "data science")):
        focus = "machine learning, data preprocessing, model evaluation, and Python analytics"
    elif any(k in role_l for k in ("computer vision", "vision")):
        focus = "computer vision, deep learning, PyTorch training, and edge optimization"
    elif any(k in role_l for k in ("llm", "genai", "generative", "agent", "rag")):
        focus = "LLM orchestration, RAG pipelines, multi-agent systems, and Python AI engineering"
    else:
        focus = "machine learning, LLM systems, RAG pipelines, and full-stack Python AI engineering"

    # Keep only skills genuinely present in ledger.verified_skills (zero hallucination).
    verified_canon = {s.lower(): s for s in ledger.verified_skills}
    safe_skills = [verified_canon[s.lower()] for s in top_skills if s.lower() in verified_canon]
    skill_clause = f" Core stack: {', '.join(safe_skills)}." if safe_skills else ""

    edu_hint = ""
    if ledger.education:
        e = ledger.education[0]
        if e.end_date and e.end_date[:4].isdigit():
            edu_hint = f"{e.degree} candidate ({e.end_date[:4]}) focused on {focus}."
        else:
            edu_hint = f"{e.degree} graduate focused on {focus}."
    else:
        edu_hint = f"Focused on {focus}."

    return f"{edu_hint}{skill_clause}".strip()


def inspect_pdf_ats_readiness(pdf_path: Path | None) -> dict[str, Any]:
    """Verify real compiled PDF page count and selectable text for ATS parsers."""
    if pdf_path is None or not pdf_path.exists():
        return {"pdf_page_count": None, "text_selectable": None}
    raw = pdf_path.read_bytes()
    pages = len(_PAGE_MARKER_RE.findall(raw))
    text_selectable: bool | None = None
    try:
        import shutil
        import subprocess

        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            proc = subprocess.run(
                [pdftotext, str(pdf_path), "-"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            text_selectable = proc.returncode == 0 and len(proc.stdout.strip()) >= 80
    except (OSError, subprocess.SubprocessError):
        text_selectable = None
    if text_selectable is None:
        # Basic fallback: ensure PDF contains font/text operators rather than image-only scan.
        text_selectable = b"/Font" in raw
    return {"pdf_page_count": pages or None, "text_selectable": text_selectable}


def tune_resume_for_jd(
    ledger: CareerLedger,
    jd_text: str,
    *,
    role_title: str = "",
    max_projects: int = 3,
    target_pages: int = 1,
) -> TunedResumePlan:
    """Reorder verified experiences, bullets, projects, and skills for peak ATS match with zero hallucinations."""
    clean_jd = sanitize_jd_html(jd_text)
    jd_keywords = extract_jd_keywords(clean_jd)
    jd_blob_for_weights = f"{role_title}\n{clean_jd}"
    jd_weights = Counter(re.findall(r"[a-z][a-z0-9+#.-]{2,}", jd_blob_for_weights.lower()))
    jd_tokens = _content_tokens(jd_blob_for_weights)

    verified_by_lower = {s.lower(): s for s in ledger.verified_skills}
    matched_verified: list[str] = []
    matched_lower: set[str] = set()
    missing_keywords: list[str] = []

    for kw in jd_keywords:
        if kw.lower() in verified_by_lower:
            canon = verified_by_lower[kw.lower()]
            if canon.lower() not in matched_lower:
                matched_lower.add(canon.lower())
                matched_verified.append(canon)
        else:
            # Check if an equivalent verified skill satisfies this JD term (e.g. "PostgreSQL" <-> "Postgres").
            alias_hit = next(
                (
                    verified_by_lower[a.lower()]
                    for a in _SYNONYMS.get(kw, ())
                    if a.lower() in verified_by_lower
                ),
                None,
            )
            if alias_hit:
                if alias_hit.lower() not in matched_lower:
                    matched_lower.add(alias_hit.lower())
                    matched_verified.append(alias_hit)
            else:
                missing_keywords.append(kw)

    # Also catch any custom skill in ledger.verified_skills not in _JD_TECH_VOCAB.
    for skill in sorted(ledger.verified_skills):
        if skill.lower() not in matched_lower and _matches_term_or_alias(clean_jd, skill):
            matched_lower.add(skill.lower())
            matched_verified.append(skill)

    total_jd_reqs = len(matched_verified) + len(missing_keywords)
    coverage_pct = round((len(matched_verified) / total_jd_reqs) * 100.0, 1) if total_jd_reqs > 0 else 0.0

    # Rank experiences and reorder bullets inside each experience.
    exp_ranked: list[tuple[float, int, str]] = []
    ordered_exp_hl: dict[str, list[str]] = {}
    for idx, exp in enumerate(ledger.experiences):
        scored_hl = sorted(
            [
                (_score_bullet(h, jd_tokens, matched_verified, jd_weights)[0], i, h)
                for i, h in enumerate(exp.highlights)
            ],
            key=lambda t: (-t[0], t[1]),
        )
        ordered_exp_hl[exp.id] = [h for _, _, h in scored_hl]
        exp_score = sum(s for s, _, _ in scored_hl[:2]) + (
            2.0 if any(t in exp.title.lower() for t in _content_tokens(role_title)) else 0.0
        )
        exp_ranked.append((-exp_score, idx, exp.id))
    exp_ranked.sort()
    selected_exp_ids = [eid for _, _, eid in exp_ranked]

    # Rank projects and keep top N for tight 1-page New Grad/Intern ATS layout.
    proj_ranked: list[tuple[float, int, str]] = []
    ordered_proj_hl: dict[str, list[str]] = {}
    for idx, proj in enumerate(ledger.projects):
        scored_hl = sorted(
            [
                (_score_bullet(h, jd_tokens, matched_verified, jd_weights)[0], i, h)
                for i, h in enumerate(proj.highlights)
            ],
            key=lambda t: (-t[0], t[1]),
        )
        ordered_proj_hl[proj.id] = [h for _, _, h in scored_hl]
        title_hits = sum(1 for sk in matched_verified if _matches_term_or_alias(proj.name, sk))
        proj_score = sum(s for s, _, _ in scored_hl) + title_hits * 2.5
        proj_ranked.append((-proj_score, idx, proj.id))
    proj_ranked.sort()
    limit = max(1, max_projects) if ledger.projects else 0
    selected_proj_ids = [pid for _, _, pid in proj_ranked[:limit]]

    grouped_skills = _group_skills_for_ats(ledger.verified_skills, matched_lower)
    summary = _build_factual_summary(ledger, role_title, matched_verified)

    recommendations: list[str] = []
    if missing_keywords:
        recommendations.append(
            f"Honest skill gaps (NOT added to resume): {', '.join(missing_keywords[:8])}. "
            "Build a small verified project or coursework before claiming them."
        )
    if target_pages == 1 and len(ledger.projects) > limit:
        recommendations.append(
            f"Kept top {limit} of {len(ledger.projects)} JD-matched projects to target a crisp 1-page ATS resume."
        )
    if not recommendations:
        recommendations.append("Strong verified keyword overlap with clean single-column ATS formatting.")

    return TunedResumePlan(
        role_title=role_title,
        tailored_summary=summary,
        selected_experience_ids=selected_exp_ids,
        ordered_experience_highlights=ordered_exp_hl,
        selected_project_ids=selected_proj_ids,
        ordered_project_highlights=ordered_proj_hl,
        grouped_skills=grouped_skills,
        matched_verified_skills=matched_verified,
        missing_jd_keywords=missing_keywords,
        keyword_coverage_pct=coverage_pct,
        ats_checks={
            "single_column": True,
            "standard_headings": True,
            "no_tables_or_graphics": True,
            "no_skill_bars": True,
            "target_pages": target_pages,
        },
        recommendations=recommendations,
    )
