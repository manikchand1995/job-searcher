"""Stage 1: HTML cleaner and deterministic rule-based veto engine."""

from __future__ import annotations

import html
import re
from typing import Any

from bs4 import BeautifulSoup

MAX_CLEAN_JD_CHARS = 6000

BOILERPLATE_PATTERNS = [
    re.compile(
        r"(?is)\b(?:is an equal opportunity employer|equal employment opportunity|"
        r"we are committed to diversity|without regard to race, color, religion|"
        r"reasonable accommodations? for (?:individuals|applicants) with disabilities|"
        r"e-verify|all qualified applicants will receive consideration).*?(?:\n\n|\Z)"
    ),
]


def clean_jd(raw_description: str, max_chars: int = MAX_CLEAN_JD_CHARS) -> str:
    """Strip HTML tags, boilerplate EEO disclaimers, and excess whitespace."""
    if not raw_description:
        return ""

    unescaped = html.unescape(raw_description)
    soup = BeautifulSoup(unescaped, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()

    text = soup.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    for pattern in BOILERPLATE_PATTERNS:
        cleaned = pattern.sub("", cleaned)

    cleaned = cleaned.strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rsplit(" ", 1)[0].strip()
    return cleaned


def evaluate_stage1(
    title: str,
    company: str,
    jd_clean: str,
    filters_cfg: dict[str, Any],
) -> tuple[bool, str]:
    """Run deterministic keyword and company vetoes before LLM scoring."""
    title_lower = (title or "").lower()
    company_lower = (company or "").lower()
    combined_lower = f"{title_lower}\n{(jd_clean or '').lower()}"

    if len(jd_clean or "") < 50:
        return False, "empty_or_short_jd"

    for bad_company in filters_cfg.get("exclude_companies", []) or []:
        if bad_company and bad_company.lower() in company_lower:
            return False, f"excluded_company:{bad_company}"

    for bad_kw in filters_cfg.get("exclude_title_keywords", []) or []:
        if not bad_kw:
            continue
        pattern = r"\b" + re.escape(bad_kw.lower()) + r"\b"
        if re.search(pattern, title_lower):
            return False, f"excluded_title_keyword:{bad_kw}"

    must_include: list[str] = filters_cfg.get("must_include_any", []) or []
    if must_include:
        matched = any(
            re.search(r"\b" + re.escape(kw.lower()) + r"\b", combined_lower)
            for kw in must_include
            if kw
        )
        if not matched:
            return False, "missing_must_include_keyword"

    return True, "passed"
