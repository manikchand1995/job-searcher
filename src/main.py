"""Main pipeline orchestrator for Automated Job Search & Calibration Pipeline."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from src.db import JobDatabase, compute_content_hash, compute_url_hash
from src.filter import clean_jd, evaluate_stage1
from src.notifier import render_digest_html, send_digest_email
from src.scorer import GroqScorer
from src.scraper import RawJob, scrape_all

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def run_pipeline(dry_run: bool = False) -> dict[str, int]:
    """Execute scrape -> dedup -> Stage 1 -> Stage 2 Groq -> email digest."""
    preferences = load_yaml(CONFIG_DIR / "preferences.yaml")
    companies = load_yaml(CONFIG_DIR / "companies.yaml")
    profile_md = (CONFIG_DIR / "profile.md").read_text(encoding="utf-8")

    db = JobDatabase.from_env_or_local(
        turso_url=os.getenv("TURSO_URL"),
        turso_token=os.getenv("TURSO_TOKEN"),
        local_fallback_path=ROOT_DIR / "local_jobs_cache.db" if dry_run else None,
    )
    db.ensure_schema()

    retention_days = int(preferences.get("retention", {}).get("prune_stage1_failed_days", 60))
    db.prune_old_stage1_rejected(days=retention_days)

    raw_jobs = scrape_all(preferences, companies)
    filters_cfg = preferences.get("filters", {})
    scoring_cfg = preferences.get("scoring", {})
    digest_cfg = preferences.get("digest", {})

    max_jobs_per_run = int(scoring_cfg.get("max_jobs_per_run", 30))
    surviving: list[tuple[RawJob, str, str, str]] = []
    stats = {
        "scraped": len(raw_jobs),
        "duplicates_skipped": 0,
        "stage1_rejected": 0,
        "scored": 0,
        "emailed": 0,
    }

    for job in raw_jobs:
        jd_clean = clean_jd(job.description)
        url_hash = compute_url_hash(job.apply_url)
        content_hash = compute_content_hash(job.company, job.title, jd_clean)

        if db.is_duplicate(url_hash, content_hash):
            stats["duplicates_skipped"] += 1
            continue

        passed, reason = evaluate_stage1(job.title, job.company, jd_clean, filters_cfg)
        if not passed:
            logger.debug("Stage 1 rejected %s @ %s (%s)", job.title, job.company, reason)
            db.insert_stage1_rejected(
                url_hash=url_hash,
                content_hash=content_hash,
                source=job.source,
                company=job.company,
                title=job.title,
                location=job.location,
                apply_url=job.apply_url,
                jd_clean=jd_clean,
            )
            stats["stage1_rejected"] += 1
            continue

        surviving.append((job, url_hash, content_hash, jd_clean))
        if len(surviving) >= max_jobs_per_run:
            logger.info("Reached max_jobs_per_run=%d; capping Stage 2 batch.", max_jobs_per_run)
            break

    groq_api_key = os.getenv("GROQ_API_KEY")
    if surviving and groq_api_key:
        history_limit = int(scoring_cfg.get("calibration_history_limit", 12))
        history = db.get_calibration_history(limit=history_limit)
        scorer = GroqScorer(
            api_key=groq_api_key,
            profile_md=profile_md,
            calibration_history=history,
            primary_model=scoring_cfg.get("primary_model", "openai/gpt-oss-120b"),
            fallback_model=scoring_cfg.get("fallback_model", "qwen/qwen3.8-27b"),
            sleep_seconds=float(scoring_cfg.get("groq_sleep_seconds", 20)),
        )
        for job, url_hash, content_hash, jd_clean in surviving:
            try:
                evaluation = scorer.score_job(job.title, job.company, job.location, jd_clean)
                db.insert_scored_job(
                    url_hash=url_hash,
                    content_hash=content_hash,
                    source=job.source,
                    company=job.company,
                    title=job.title,
                    location=job.location,
                    apply_url=job.apply_url,
                    jd_clean=jd_clean,
                    match_score=evaluation["match_score"],
                    evaluation_json=json.dumps(evaluation),
                )
                stats["scored"] += 1
            except Exception as exc:
                logger.error("Failed scoring %s @ %s: %s", job.title, job.company, exc)
    elif surviving:
        logger.warning("GROQ_API_KEY not set; skipping Stage 2 scoring for %d jobs.", len(surviving))

    min_score = int(scoring_cfg.get("min_match_score", 78))
    max_email_jobs = int(digest_cfg.get("max_jobs_per_email", 20))
    pending = db.get_pending_email_jobs(min_score=min_score, limit=max_email_jobs)

    if pending and not dry_run:
        gmail_user = os.getenv("GMAIL_USER")
        gmail_pass = os.getenv("GMAIL_APP_PASSWORD")
        worker_url = os.getenv("WORKER_BASE_URL")
        secret = os.getenv("FEEDBACK_SECRET")
        recipient = os.getenv("RECIPIENT_EMAIL") or gmail_user

        if all([gmail_user, gmail_pass, worker_url, secret, recipient]):
            html_body = render_digest_html(pending, worker_url, secret)
            prefix = digest_cfg.get("subject_prefix", "[Job Digest]")
            subject = f"{prefix} {len(pending)} New High-Match Roles"
            send_digest_email(gmail_user, gmail_pass, recipient, subject, html_body)
            db.mark_emailed([row["url_hash"] for row in pending])
            stats["emailed"] = len(pending)
        else:
            logger.warning("Email/Worker secrets incomplete; skipping digest email.")
    elif pending and dry_run:
        logger.info("Dry-run mode: %d jobs ready for email digest (not sent).", len(pending))

    logger.info("Pipeline run complete: %s", stats)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Run automated job search pipeline.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run without sending emails (uses local SQLite if Turso env vars are unset).",
    )
    args = parser.parse_args()
    run_pipeline(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
