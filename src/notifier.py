"""HTML digest renderer, HMAC-SHA256 link signer, and Gmail SMTP sender."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import smtplib
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


def sign_action(url_hash: str, status: str, reason: str, secret: str) -> str:
    """Compute HMAC-SHA256 signature for `url_hash:status:reason`."""
    payload = f"{url_hash}:{status}:{reason}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def build_action_url(
    worker_base_url: str,
    url_hash: str,
    status: str,
    reason: str,
    secret: str,
) -> str:
    """Build a signed one-click Cloudflare Worker tracking URL."""
    sig = sign_action(url_hash, status, reason, secret)
    base = worker_base_url.rstrip("/")
    query = urlencode({
        "id": url_hash,
        "status": status,
        "reason": reason,
        "sig": sig,
    })
    return f"{base}/track?{query}"


def _score_badge_color(score: int) -> str:
    if score >= 88:
        return "#16a34a"
    if score >= 78:
        return "#2563eb"
    return "#64748b"


def render_digest_html(
    jobs: list[dict[str, Any]],
    worker_base_url: str,
    feedback_secret: str,
) -> str:
    """Render an HTML email digest with signed Applied/Rejected action buttons."""
    now_ist = datetime.now(IST).strftime("%b %d, %Y · %I:%M %p IST")
    cards_html: list[str] = []

    for job in jobs:
        url_hash = job["url_hash"]
        title = html.escape(job.get("title", "Untitled Role"))
        company = html.escape(job.get("company", "Unknown"))
        location = html.escape(job.get("location") or "Not specified")
        source = html.escape(job.get("source", "").upper())
        apply_url = html.escape(job.get("apply_url", "#"))
        score = int(job.get("match_score") or 0)
        badge_color = _score_badge_color(score)

        eval_raw = job.get("evaluation_json") or "{}"
        try:
            ev = json.loads(eval_raw) if isinstance(eval_raw, str) else eval_raw
        except json.JSONDecodeError:
            ev = {}

        skills = ", ".join(html.escape(str(s)) for s in ev.get("matching_skills", [])) or "N/A"
        gaps = ", ".join(html.escape(str(g)) for g in ev.get("missing_gaps", [])) or "None noted"
        pitch = html.escape(ev.get("pitch_angle", ""))

        applied_url = html.escape(
            build_action_url(worker_base_url, url_hash, "applied", "", feedback_secret)
        )
        reject_stack_url = html.escape(
            build_action_url(worker_base_url, url_hash, "rejected", "wrong_stack", feedback_secret)
        )
        reject_level_url = html.escape(
            build_action_url(worker_base_url, url_hash, "rejected", "wrong_level", feedback_secret)
        )

        cards_html.append(
            f"""
            <div style="border:1px solid #e2e8f0;border-radius:10px;padding:18px;margin-bottom:16px;background:#ffffff;">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;">
                <div>
                  <a href="{apply_url}" style="font-size:17px;font-weight:700;color:#0f172a;text-decoration:none;">{title}</a>
                  <div style="font-size:14px;color:#475569;margin-top:4px;">
                    <strong>{company}</strong> · {location} · <span style="font-size:12px;color:#64748b;">{source}</span>
                  </div>
                </div>
                <span style="background:{badge_color};color:#fff;font-weight:700;font-size:13px;padding:4px 10px;border-radius:999px;white-space:nowrap;">
                  {score}% Match
                </span>
              </div>

              <div style="margin-top:12px;font-size:13px;line-height:1.5;color:#334155;">
                <div><strong>Matches:</strong> {skills}</div>
                <div><strong>Gaps:</strong> {gaps}</div>
                {f'<div style="margin-top:6px;padding:8px 10px;background:#f8fafc;border-left:3px solid #2563eb;color:#1e293b;"><strong>Pitch:</strong> {pitch}</div>' if pitch else ''}
              </div>

              <div style="margin-top:14px;">
                <a href="{apply_url}" style="display:inline-block;background:#0f172a;color:#fff;text-decoration:none;padding:7px 12px;border-radius:6px;font-size:12px;font-weight:600;margin-right:6px;">Apply Now</a>
                <a href="{applied_url}" style="display:inline-block;background:#16a34a;color:#fff;text-decoration:none;padding:7px 12px;border-radius:6px;font-size:12px;font-weight:600;margin-right:6px;">Mark Applied</a>
                <a href="{reject_stack_url}" style="display:inline-block;background:#f1f5f9;color:#dc2626;border:1px solid #fecaca;text-decoration:none;padding:6px 10px;border-radius:6px;font-size:12px;font-weight:600;margin-right:6px;">Reject: Wrong Stack</a>
                <a href="{reject_level_url}" style="display:inline-block;background:#f1f5f9;color:#dc2626;border:1px solid #fecaca;text-decoration:none;padding:6px 10px;border-radius:6px;font-size:12px;font-weight:600;">Reject: Wrong Level</a>
              </div>
            </div>
            """
        )

    body = "\n".join(cards_html)
    return f"""<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f1f5f9;margin:0;padding:24px;">
  <div style="max-width:680px;margin:0 auto;">
    <div style="margin-bottom:18px;">
      <h2 style="margin:0;color:#0f172a;">Job Search Digest ({len(jobs)} Matches)</h2>
      <div style="font-size:13px;color:#64748b;margin-top:4px;">{now_ist}</div>
    </div>
    {body}
  </div>
</body>
</html>"""


def send_digest_email(
    gmail_user: str,
    gmail_app_password: str,
    recipient: str,
    subject: str,
    html_body: str,
    plain_fallback: str = "View this email in an HTML-compatible client.",
) -> None:
    """Send HTML digest via Gmail SMTP SSL."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = recipient
    msg.attach(MIMEText(plain_fallback, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(gmail_user, gmail_app_password)
        server.sendmail(gmail_user, [recipient], msg.as_string())
    logger.info("Digest email sent to %s", recipient)
