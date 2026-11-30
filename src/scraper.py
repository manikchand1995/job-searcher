"""Multi-source job scraper: python-jobspy + direct Greenhouse/Lever/Ashby ATS feeds."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 15


@dataclass
class RawJob:
    source: str
    company: str
    title: str
    location: str
    apply_url: str
    description: str


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "nat"} else text


def scrape_jobspy(search_cfg: dict[str, Any]) -> list[RawJob]:
    """Fetch jobs from LinkedIn, Indeed, Naukri, Glassdoor, Google via python-jobspy."""
    try:
        from jobspy import scrape_jobs
    except ImportError:
        logger.error("python-jobspy is not installed; skipping job board scraping.")
        return []

    roles: list[str] = search_cfg.get("roles", [])
    locations: list[str] = search_cfg.get("locations", [])
    boards: list[str] = search_cfg.get("boards", ["indeed", "naukri", "google"])
    hours_old: int = int(search_cfg.get("hours_old", 12))
    results_wanted: int = int(search_cfg.get("results_wanted", 15))
    country_indeed: str = search_cfg.get("country_indeed", "India")
    query_delay: float = float(search_cfg.get("query_delay_seconds", 5))
    proxy_url = os.getenv("JOBSPY_PROXY")
    proxies = [proxy_url] if proxy_url else None

    jobs: list[RawJob] = []
    first_query = True
    for role in roles:
        for location in locations:
            if not first_query and query_delay > 0:
                time.sleep(query_delay)
            first_query = False
            logger.info("JobSpy scraping role=%r location=%r boards=%s", role, location, boards)
            try:
                scrape_kwargs: dict[str, Any] = {
                    "site_name": boards,
                    "search_term": role,
                    "location": location,
                    "results_wanted": results_wanted,
                    "hours_old": hours_old,
                    "country_indeed": country_indeed,
                    "linkedin_fetch_description": True,
                }
                if proxies:
                    scrape_kwargs["proxies"] = proxies
                df = scrape_jobs(**scrape_kwargs)
            except Exception as exc:
                logger.warning("JobSpy failed for role=%r location=%r: %s", role, location, exc)
                continue

            if df is None or df.empty:
                continue

            for _, row in df.iterrows():
                apply_url = _safe_str(row.get("job_url")) or _safe_str(row.get("job_url_direct"))
                title = _safe_str(row.get("title"))
                company = _safe_str(row.get("company"))
                if not apply_url or not title or not company:
                    continue
                jobs.append(
                    RawJob(
                        source=_safe_str(row.get("site")) or "jobspy",
                        company=company,
                        title=title,
                        location=_safe_str(row.get("location")),
                        apply_url=apply_url,
                        description=_safe_str(row.get("description")),
                    )
                )

    logger.info("JobSpy collected %d raw jobs", len(jobs))
    return jobs


def fetch_greenhouse(slug: str) -> list[RawJob]:
    """Fetch open roles from Greenhouse public boards API."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Greenhouse fetch failed for %s: %s", slug, exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("jobs", []):
        apply_url = _safe_str(item.get("absolute_url"))
        title = _safe_str(item.get("title"))
        if not apply_url or not title:
            continue
        loc = _safe_str((item.get("location") or {}).get("name"))
        jobs.append(
            RawJob(
                source="greenhouse",
                company=slug.replace("-", " ").title(),
                title=title,
                location=loc,
                apply_url=apply_url,
                description=_safe_str(item.get("content")),
            )
        )
    return jobs


def fetch_lever(slug: str) -> list[RawJob]:
    """Fetch open roles from Lever public postings API."""
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        postings = resp.json()
    except Exception as exc:
        logger.warning("Lever fetch failed for %s: %s", slug, exc)
        return []

    jobs: list[RawJob] = []
    if not isinstance(postings, list):
        return jobs
    for item in postings:
        apply_url = _safe_str(item.get("hostedUrl")) or _safe_str(item.get("applyUrl"))
        title = _safe_str(item.get("text"))
        if not apply_url or not title:
            continue
        loc = _safe_str((item.get("categories") or {}).get("location"))
        desc = _safe_str(item.get("descriptionPlain")) or _safe_str(item.get("description"))
        lists_text = "\n".join(
            f"{lst.get('text', '')}: {lst.get('content', '')}"
            for lst in item.get("lists", [])
            if isinstance(lst, dict)
        )
        full_desc = f"{desc}\n{lists_text}".strip()
        jobs.append(
            RawJob(
                source="lever",
                company=slug.replace("-", " ").title(),
                title=title,
                location=loc,
                apply_url=apply_url,
                description=full_desc,
            )
        )
    return jobs


def fetch_ashby(slug: str) -> list[RawJob]:
    """Fetch open roles from Ashby public posting API."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Ashby fetch failed for %s: %s", slug, exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("jobs", []):
        apply_url = _safe_str(item.get("jobUrl")) or _safe_str(item.get("applyUrl"))
        title = _safe_str(item.get("title"))
        if not apply_url or not title:
            continue
        loc = _safe_str(item.get("location"))
        desc = _safe_str(item.get("descriptionPlain")) or _safe_str(item.get("descriptionHtml"))
        jobs.append(
            RawJob(
                source="ashby",
                company=slug.replace("-", " ").title(),
                title=title,
                location=loc,
                apply_url=apply_url,
                description=desc,
            )
        )
    return jobs


def scrape_ats_feeds(companies_cfg: dict[str, Any]) -> list[RawJob]:
    """Poll configured Greenhouse, Lever, and Ashby company boards."""
    jobs: list[RawJob] = []
    for slug in companies_cfg.get("greenhouse", []) or []:
        jobs.extend(fetch_greenhouse(slug))
    for slug in companies_cfg.get("lever", []) or []:
        jobs.extend(fetch_lever(slug))
    for slug in companies_cfg.get("ashby", []) or []:
        jobs.extend(fetch_ashby(slug))
    logger.info("Direct ATS feeds collected %d raw jobs", len(jobs))
    return jobs


def scrape_all(preferences: dict[str, Any], companies_cfg: dict[str, Any]) -> list[RawJob]:
    """Run all configured scrapers and return combined raw jobs."""
    all_jobs: list[RawJob] = []
    all_jobs.extend(scrape_jobspy(preferences.get("search", {})))
    all_jobs.extend(scrape_ats_feeds(companies_cfg))
    logger.info("Total raw jobs scraped: %d", len(all_jobs))
    return all_jobs
