"""Multi-source job scraper: python-jobspy + direct ATS feeds + free public job APIs."""

from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 15
DEFAULT_HEADERS = {"User-Agent": "job-hunter-pipeline/1.0"}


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
                is_remote = location.strip().lower() == "remote"
                google_term = f"{role} jobs {'remote' if is_remote else f'in {location}'} since yesterday"
                scrape_kwargs: dict[str, Any] = {
                    "site_name": boards,
                    "search_term": role,
                    "google_search_term": google_term,
                    "location": location,
                    "results_wanted": results_wanted,
                    "hours_old": hours_old,
                    "country_indeed": country_indeed,
                    "job_type": "fulltime",
                    "is_remote": is_remote,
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


def fetch_remotive(limit: int = 50) -> list[RawJob]:
    """Fetch remote software engineering jobs from Remotive's public JSON API."""
    url = f"https://remotive.com/api/remote-jobs?category=software-dev&limit={limit}"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Remotive fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("jobs", []):
        apply_url = _safe_str(item.get("url"))
        title = _safe_str(item.get("title"))
        company = _safe_str(item.get("company_name"))
        if not apply_url or not title or not company:
            continue
        jobs.append(
            RawJob(
                source="remotive",
                company=company,
                title=title,
                location=_safe_str(item.get("candidate_required_location")) or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.get("description")),
            )
        )
    return jobs


def fetch_arbeitnow() -> list[RawJob]:
    """Fetch tech jobs from Arbeitnow's public JSON API."""
    url = "https://www.arbeitnow.com/api/job-board-api"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Arbeitnow fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("data", []):
        apply_url = _safe_str(item.get("url"))
        title = _safe_str(item.get("title"))
        company = _safe_str(item.get("company_name"))
        if not apply_url or not title or not company:
            continue
        loc = _safe_str(item.get("location"))
        if item.get("remote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        jobs.append(
            RawJob(
                source="arbeitnow",
                company=company,
                title=title,
                location=loc or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.get("description")),
            )
        )
    return jobs


def fetch_himalayas(limit: int = 50) -> list[RawJob]:
    """Fetch remote tech jobs from Himalayas public API."""
    url = f"https://himalayas.app/jobs/api?limit={limit}"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Himalayas fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("jobs", []):
        apply_url = _safe_str(item.get("applicationLink")) or _safe_str(item.get("guid"))
        title = _safe_str(item.get("title"))
        company = _safe_str(item.get("companyName"))
        if not apply_url or not title or not company:
            continue
        locs = item.get("locationRestrictions") or []
        loc = ", ".join(str(x) for x in locs if x) if isinstance(locs, list) else _safe_str(locs)
        jobs.append(
            RawJob(
                source="himalayas",
                company=company,
                title=title,
                location=loc or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.get("description")),
            )
        )
    return jobs


def fetch_jobicy(count: int = 50) -> list[RawJob]:
    """Fetch remote developer jobs from Jobicy's public JSON API."""
    url = f"https://jobicy.com/api/v2/remote-jobs?count={count}&industry=dev"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Jobicy fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    for item in data.get("jobs", []):
        apply_url = _safe_str(item.get("url"))
        title = _safe_str(item.get("jobTitle"))
        company = _safe_str(item.get("companyName"))
        if not apply_url or not title or not company:
            continue
        jobs.append(
            RawJob(
                source="jobicy",
                company=company,
                title=title,
                location=_safe_str(item.get("jobGeo")) or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.get("jobDescription")),
            )
        )
    return jobs


def fetch_weworkremotely() -> list[RawJob]:
    """Fetch remote programming jobs from WeWorkRemotely's public RSS feed."""
    url = "https://weworkremotely.com/categories/remote-programming-jobs.rss"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
    except Exception as exc:
        logger.warning("WeWorkRemotely fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    for item in root.findall("./channel/item"):
        raw_title = _safe_str(item.findtext("title"))
        apply_url = _safe_str(item.findtext("link"))
        if not raw_title or not apply_url:
            continue
        if ":" in raw_title:
            company, title = [part.strip() for part in raw_title.split(":", 1)]
        else:
            company, title = "WeWorkRemotely", raw_title
        jobs.append(
            RawJob(
                source="weworkremotely",
                company=company,
                title=title,
                location=_safe_str(item.findtext("region")) or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.findtext("description")),
            )
        )
    return jobs


def fetch_remoteok() -> list[RawJob]:
    """Fetch remote tech jobs from RemoteOK's public JSON API."""
    url = "https://remoteok.com/api"
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("RemoteOK fetch failed: %s", exc)
        return []

    jobs: list[RawJob] = []
    if not isinstance(data, list):
        return jobs
    for item in data:
        if not isinstance(item, dict) or not item.get("position"):
            continue
        apply_url = _safe_str(item.get("apply_url")) or _safe_str(item.get("url"))
        title = _safe_str(item.get("position"))
        company = _safe_str(item.get("company"))
        if not apply_url or not title or not company:
            continue
        jobs.append(
            RawJob(
                source="remoteok",
                company=company,
                title=title,
                location=_safe_str(item.get("location")) or "Remote",
                apply_url=apply_url,
                description=_safe_str(item.get("description")),
            )
        )
    return jobs


def fetch_adzuna(roles: list[str], country: str = "in") -> list[RawJob]:
    """Fetch jobs from Adzuna API if ADZUNA_APP_ID and ADZUNA_APP_KEY are set."""
    app_id = os.getenv("ADZUNA_APP_ID")
    app_key = os.getenv("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        return []

    jobs: list[RawJob] = []
    for role in roles:
        url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
        try:
            resp = requests.get(
                url,
                params={
                    "app_id": app_id,
                    "app_key": app_key,
                    "what": role,
                    "results_per_page": 20,
                    "content-type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("Adzuna fetch failed for role=%r: %s", role, exc)
            continue

        for item in data.get("results", []):
            apply_url = _safe_str(item.get("redirect_url"))
            title = _safe_str(item.get("title"))
            company = _safe_str((item.get("company") or {}).get("display_name")) or "Unknown"
            loc = _safe_str((item.get("location") or {}).get("display_name"))
            if not apply_url or not title:
                continue
            jobs.append(
                RawJob(
                    source="adzuna",
                    company=company,
                    title=title,
                    location=loc,
                    apply_url=apply_url,
                    description=_safe_str(item.get("description")),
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


def scrape_public_feeds(search_cfg: dict[str, Any]) -> list[RawJob]:
    """Poll free public JSON/RSS job feeds (zero proxy required)."""
    jobs: list[RawJob] = []
    jobs.extend(fetch_remotive())
    jobs.extend(fetch_arbeitnow())
    jobs.extend(fetch_himalayas())
    jobs.extend(fetch_jobicy())
    jobs.extend(fetch_weworkremotely())
    jobs.extend(fetch_remoteok())
    jobs.extend(fetch_adzuna(search_cfg.get("roles", []), country=search_cfg.get("country_adzuna", "in")))
    logger.info("Public job APIs/feeds collected %d raw jobs", len(jobs))
    return jobs


def scrape_all(preferences: dict[str, Any], companies_cfg: dict[str, Any]) -> list[RawJob]:
    """Run all configured scrapers and return combined raw jobs."""
    search_cfg = preferences.get("search", {})
    all_jobs: list[RawJob] = []
    all_jobs.extend(scrape_jobspy(search_cfg))
    all_jobs.extend(scrape_ats_feeds(companies_cfg))
    all_jobs.extend(scrape_public_feeds(search_cfg))
    logger.info("Total raw jobs scraped: %d", len(all_jobs))
    return all_jobs
