from __future__ import annotations

import html
import re

from bs4 import BeautifulSoup, Comment

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HIDDEN_PROP_RE = re.compile(
    r"(?:display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*(?:0?\.\d+|0)"
    r"|font-size\s*:\s*(?:0?\.\d+|0|1)(?:px|pt|em|rem|%)?"
    r"|color\s*:\s*(?:white|#fff(?:fff)?|transparent|rgba\([^)]*,\s*0(?:\.0+)?\s*\))"
    r"|text-indent\s*:\s*-\d{3,}px"
    r"|left\s*:\s*-\d{3,}px"
    r"|top\s*:\s*-\d{3,}px"
    r"|clip\s*:\s*rect\(\s*0"
    r"|transform\s*:\s*scale\(\s*0"
    r"|max-height\s*:\s*0(?:\D|$)"
    r"|width\s*:\s*0(?:\D|$).*height\s*:\s*0(?:\D|$))",
    re.IGNORECASE,
)


def _is_hidden_style(style: str) -> bool:
    cleaned = re.sub(r"\s*!important\s*", "", style, flags=re.IGNORECASE)
    for decl in cleaned.split(";"):
        d = decl.strip().lower()
        if not d:
            continue
        if d.startswith("opacity:"):
            val_s = d.split(":", 1)[1].strip()
            try:
                if float(val_s) < 0.05:
                    return True
            except ValueError:
                pass
        if d.startswith("font-size:"):
            m = re.match(r"(\d*\.?\d+)", d.split(":", 1)[1].strip())
            if m and float(m.group(1)) <= 1.0:
                return True
    return bool(_HIDDEN_PROP_RE.search(cleaned))


def _strip_html_once(raw: str) -> str:
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "template", "svg", "math", "object", "embed"]):
        tag.decompose()
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()
    for el in list(soup.find_all(True)):
        if el.attrs is None:
            continue
        style = str(el.get("style") or "")
        if style and _is_hidden_style(style):
            el.decompose()
            continue
        if el.has_attr("hidden") or str(el.get("aria-hidden", "")).lower() == "true":
            el.decompose()
    return soup.get_text(separator=" ")


def sanitize_jd_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    current = raw_html
    # Bounded 2-pass decode+strip handles Greenhouse entity-encoded HTML (&lt;span style=...&gt;).
    for _ in range(2):
        unescaped = html.unescape(current)
        stripped = _strip_html_once(unescaped)
        if stripped == current:
            break
        current = stripped
    cleaned = _ZERO_WIDTH_RE.sub("", current)
    return re.sub(r"\s+", " ", cleaned).strip()


def wrap_untrusted_jd(clean_text: str) -> str:
    safe = re.sub(r"<\s*/?\s*untrusted_jd\b[^>]*>", "[tag-removed]", clean_text, flags=re.IGNORECASE)
    return f"<untrusted_jd>\n{safe}\n</untrusted_jd>"
