"""Unit tests for the Automated Job Search & Calibration Pipeline."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from groq import RateLimitError

from src.db import (
    JobDatabase,
    LocalSQLiteClient,
    compute_content_hash,
    compute_url_hash,
    normalize_url,
)
from src.filter import clean_jd, evaluate_stage1
from src.notifier import build_action_url, render_digest_html, sign_action
from src.scorer import GroqScorer, build_system_prompt
from src.scraper import (
    fetch_adzuna,
    fetch_arbeitnow,
    fetch_ashby,
    fetch_greenhouse,
    fetch_himalayas,
    fetch_jobicy,
    fetch_lever,
    fetch_remoteok,
    fetch_remotive,
    fetch_weworkremotely,
)


def test_url_normalization_and_dual_hash():
    url1 = "https://Example.com/jobs/123/?utm_source=linkedin&refId=abc&role=backend#apply"
    url2 = "https://example.com/jobs/123?role=backend"
    assert normalize_url(url1) == normalize_url(url2)
    assert compute_url_hash(url1) == compute_url_hash(url2)

    h1 = compute_content_hash("Acme Corp", "Backend Engineer", "Build Python APIs " * 5)
    h2 = compute_content_hash(" acme corp ", "BACKEND ENGINEER", "Build Python APIs " * 5)
    assert h1 == h2


def test_job_database_lifecycle():
    db = JobDatabase(LocalSQLiteClient(":memory:"))
    db.ensure_schema()

    u_hash = compute_url_hash("https://example.com/job/1")
    c_hash = compute_content_hash("Acme", "Senior Python Engineer", "Python FastAPI AWS")
    assert not db.is_duplicate(u_hash, c_hash)

    eval_payload = json.dumps({
        "match_score": 88,
        "matching_skills": ["Python", "FastAPI"],
        "missing_gaps": ["Kubernetes"],
        "pitch_angle": "Highlight distributed APIs.",
    })
    db.insert_scored_job(
        url_hash=u_hash,
        content_hash=c_hash,
        source="greenhouse",
        company="Acme",
        title="Senior Python Engineer",
        location="Remote",
        apply_url="https://example.com/job/1",
        jd_clean="Python FastAPI AWS",
        match_score=88,
        evaluation_json=eval_payload,
    )

    # Duplicate check by different URL but same content_hash
    other_url_hash = compute_url_hash("https://indeed.com/job/999")
    assert db.is_duplicate(other_url_hash, c_hash)

    pending = db.get_pending_email_jobs(min_score=78)
    assert len(pending) == 1
    assert pending[0]["url_hash"] == u_hash

    db.mark_emailed([u_hash])
    assert db.get_pending_email_jobs(min_score=78) == []


def test_clean_jd_and_stage1_filter():
    raw_html = """
    <div>
      <h2>About the Role</h2>
      <p>We need a Senior Python &amp; Distributed Systems Engineer to build APIs.</p>
      <p>Acme is an equal opportunity employer and all qualified applicants will receive consideration without regard to race, color, religion.</p>
    </div>
    """
    cleaned = clean_jd(raw_html)
    assert "<p>" not in cleaned
    assert "equal opportunity employer" not in cleaned.lower()
    assert "Senior Python & Distributed Systems Engineer" in cleaned

    filters_cfg = {
        "exclude_companies": ["BadCorp"],
        "exclude_title_keywords": ["Intern", "WordPress"],
        "must_include_any": ["Python", "Go"],
    }

    ok, reason = evaluate_stage1("Senior Backend Engineer", "GoodCorp", cleaned, filters_cfg)
    assert ok and reason == "passed"

    ok, reason = evaluate_stage1("Software Engineer Intern", "GoodCorp", cleaned, filters_cfg)
    assert not ok and "excluded_title_keyword" in reason

    ok, reason = evaluate_stage1("Senior Backend Engineer", "BadCorp Inc", cleaned, filters_cfg)
    assert not ok and "excluded_company" in reason


def test_groq_scorer_prompt_and_fallback():
    history = [
        {"status": "applied", "title": "AI Engineer", "company": "OpenAI", "location": "SF", "match_score": 92},
        {"status": "rejected", "reject_reason": "wrong_stack", "title": "PHP Dev", "company": "Legacy", "location": "Remote", "match_score": 65},
    ]
    sys_prompt = build_system_prompt("# Candidate\nPython & AI", history)
    assert sys_prompt.startswith("=== CANDIDATE PROFILE ===\n# Candidate")
    assert "REJECTED (reason: wrong_stack)" in sys_prompt

    mock_client = MagicMock()
    dummy_resp = httpx.Response(429, request=httpx.Request("POST", "https://api.groq.com/v1/chat/completions"))
    fallback_msg = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=json.dumps({
                        "match_score": 85,
                        "matching_skills": ["Python"],
                        "missing_gaps": [],
                        "pitch_angle": "Strong backend fit.",
                    })
                )
            )
        ]
    )
    mock_client.chat.completions.create.side_effect = [
        RateLimitError("rate limited", response=dummy_resp, body=None),
        fallback_msg,
    ]

    scorer = GroqScorer(
        api_key="test-key",
        profile_md="# Candidate\nPython",
        calibration_history=history,
        sleep_seconds=0,
        client=mock_client,
    )
    result = scorer.score_job("Backend Engineer", "Acme", "Remote", "Python FastAPI")
    assert result["match_score"] == 85
    assert mock_client.chat.completions.create.call_count == 2
    assert mock_client.chat.completions.create.call_args_list[1].kwargs["model"] == "qwen/qwen3.8-27b"


def test_notifier_hmac_and_html():
    url_hash = "a" * 64
    secret = "super-secret"
    action_url = build_action_url("https://worker.example.dev", url_hash, "rejected", "wrong_stack", secret)
    parsed = urlparse(action_url)
    qs = parse_qs(parsed.query)
    assert qs["id"] == [url_hash]
    assert qs["status"] == ["rejected"]
    assert qs["reason"] == ["wrong_stack"]
    assert qs["sig"] == [sign_action(url_hash, "rejected", "wrong_stack", secret)]

    html_out = render_digest_html(
        jobs=[{
            "url_hash": url_hash,
            "title": "AI Engineer",
            "company": "Acme <AI>",
            "location": "Remote",
            "source": "greenhouse",
            "apply_url": "https://boards.greenhouse.io/acme/jobs/1",
            "match_score": 90,
            "evaluation_json": json.dumps({
                "matching_skills": ["Python", "LLM"],
                "missing_gaps": ["Rust"],
                "pitch_angle": "Show RAG pipeline work.",
            }),
        }],
        worker_base_url="https://worker.example.dev",
        feedback_secret=secret,
    )
    assert "Acme &lt;AI&gt;" in html_out
    assert "90% Match" in html_out
    assert "Mark Applied" in html_out
    assert "Reject: Wrong Stack" in html_out


def test_ats_fetchers_mocked():
    gh_resp = MagicMock()
    gh_resp.json.return_value = {
        "jobs": [{
            "absolute_url": "https://boards.greenhouse.io/stripe/jobs/1",
            "title": "Backend Engineer",
            "location": {"name": "Remote"},
            "content": "<p>Python and Go</p>",
        }]
    }
    lever_resp = MagicMock()
    lever_resp.json.return_value = [{
        "hostedUrl": "https://jobs.lever.co/netflix/1",
        "text": "Platform Engineer",
        "categories": {"location": "Remote"},
        "descriptionPlain": "Distributed systems",
        "lists": [],
    }]
    ashby_resp = MagicMock()
    ashby_resp.json.return_value = {
        "jobs": [{
            "jobUrl": "https://jobs.ashbyhq.com/openai/1",
            "title": "Research Engineer",
            "location": "San Francisco",
            "descriptionPlain": "LLM training",
        }]
    }

    with patch("src.scraper.requests.get", side_effect=[gh_resp, lever_resp, ashby_resp]):
        gh_jobs = fetch_greenhouse("stripe")
        lever_jobs = fetch_lever("netflix")
        ashby_jobs = fetch_ashby("openai")

    assert len(gh_jobs) == 1 and gh_jobs[0].source == "greenhouse"
    assert len(lever_jobs) == 1 and lever_jobs[0].source == "lever"
    assert len(ashby_jobs) == 1 and ashby_jobs[0].source == "ashby"


def test_public_job_feeds_mocked(monkeypatch):
    remotive_resp = MagicMock()
    remotive_resp.json.return_value = {
        "jobs": [{
            "url": "https://remotive.com/remote-jobs/1",
            "title": "Senior Python Engineer",
            "company_name": "RemoteCo",
            "candidate_required_location": "Worldwide",
            "description": "<p>Python FastAPI</p>",
        }]
    }
    arbeitnow_resp = MagicMock()
    arbeitnow_resp.json.return_value = {
        "data": [{
            "url": "https://www.arbeitnow.com/jobs/1",
            "title": "Backend Engineer",
            "company_name": "EuroTech",
            "location": "Berlin",
            "remote": True,
            "description": "<p>Go and Python</p>",
        }]
    }
    himalayas_resp = MagicMock()
    himalayas_resp.json.return_value = {
        "jobs": [{
            "applicationLink": "https://himalayas.app/jobs/1",
            "title": "AI Engineer",
            "companyName": "PeakAI",
            "locationRestrictions": ["India", "Remote"],
            "description": "LLM agents",
        }]
    }
    jobicy_resp = MagicMock()
    jobicy_resp.json.return_value = {
        "jobs": [{
            "url": "https://jobicy.com/jobs/1",
            "jobTitle": "Full Stack Engineer",
            "companyName": "CloudCo",
            "jobGeo": "Anywhere",
            "jobDescription": "TypeScript and Python",
        }]
    }
    wwr_resp = MagicMock()
    wwr_resp.text = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Acme: Staff Backend Engineer</title>
        <link>https://weworkremotely.com/jobs/1</link>
        <region>Anywhere in the World</region>
        <description>Distributed systems in Go</description>
      </item>
    </channel></rss>"""
    remoteok_resp = MagicMock()
    remoteok_resp.json.return_value = [
        {"legal": "notice"},
        {
            "apply_url": "https://remoteok.com/jobs/1",
            "position": "Python Backend Dev",
            "company": "ROKCorp",
            "location": "Remote",
            "description": "Python APIs",
        },
    ]
    adzuna_resp = MagicMock()
    adzuna_resp.json.return_value = {
        "results": [{
            "redirect_url": "https://adzuna.in/jobs/1",
            "title": "Senior Backend Engineer",
            "company": {"display_name": "IndiaTech"},
            "location": {"display_name": "Bengaluru"},
            "description": "Python microservices",
        }]
    }

    monkeypatch.setenv("ADZUNA_APP_ID", "id123")
    monkeypatch.setenv("ADZUNA_APP_KEY", "key123")

    with patch(
        "src.scraper.requests.get",
        side_effect=[
            remotive_resp,
            arbeitnow_resp,
            himalayas_resp,
            jobicy_resp,
            wwr_resp,
            remoteok_resp,
            adzuna_resp,
        ],
    ):
        assert fetch_remotive()[0].source == "remotive"
        assert fetch_arbeitnow()[0].location == "Berlin (Remote)"
        assert fetch_himalayas()[0].location == "India, Remote"
        assert fetch_jobicy()[0].source == "jobicy"
        wwr = fetch_weworkremotely()
        assert wwr[0].company == "Acme" and wwr[0].title == "Staff Backend Engineer"
        assert fetch_remoteok()[0].source == "remoteok"
        assert fetch_adzuna(["Backend Engineer"])[0].source == "adzuna"
