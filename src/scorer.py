"""Stage 2: Groq structured rubric scorer with self-calibration and rate pacing."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

from groq import Groq, RateLimitError

logger = logging.getLogger(__name__)

RUBRIC_INSTRUCTIONS = """
You are an expert technical recruiter and career advisor evaluating job fit for the candidate above.

Evaluate the job description against the candidate's profile and calibration history.
Return ONLY a valid JSON object with this exact schema:
{
  "match_score": <integer from 0 to 100>,
  "matching_skills": [<up to 6 short skill/experience strings that match>],
  "missing_gaps": [<up to 4 short skill/level gaps or risks>],
  "pitch_angle": "<1-2 concise sentences on how the candidate should position themselves>"
}

Scoring Rubric:
- 90-100: Exceptional match on stack, seniority, domain, and location.
- 78-89: Strong match; minor gaps the candidate can bridge.
- 60-77: Partial match; notable stack or level mismatch.
- 0-59: Poor fit or matches patterns the candidate previously rejected.
""".strip()


def format_calibration_history(history: list[dict[str, Any]]) -> str:
    """Format past applied/rejected jobs for few-shot calibration."""
    if not history:
        return "No prior feedback history yet."

    lines = ["Past Candidate Decisions (calibrate your scoring to match these preferences):"]
    for item in history:
        status = (item.get("status") or "").upper()
        reason = item.get("reject_reason") or ""
        reason_str = f" (reason: {reason})" if reason else ""
        prev_score = item.get("match_score")
        score_str = f" [prev_score={prev_score}]" if prev_score is not None else ""
        lines.append(
            f"- {status}{reason_str}: {item.get('title', '')} @ {item.get('company', '')}"
            f" ({item.get('location', 'Unknown')}){score_str}"
        )
    return "\n".join(lines)


def build_system_prompt(profile_md: str, calibration_history: list[dict[str, Any]]) -> str:
    """Place static profile.md first to maximize Groq prompt prefix caching."""
    calibration_block = format_calibration_history(calibration_history)
    return (
        f"=== CANDIDATE PROFILE ===\n{profile_md.strip()}\n\n"
        f"=== EVALUATION RUBRIC ===\n{RUBRIC_INSTRUCTIONS}\n\n"
        f"=== CALIBRATION HISTORY ===\n{calibration_block}"
    )


def _parse_evaluation(raw_content: str) -> dict[str, Any]:
    data = json.loads(raw_content)
    score = int(round(float(data.get("match_score", 0))))
    score = max(0, min(100, score))
    matching = [str(s) for s in (data.get("matching_skills") or [])][:6]
    gaps = [str(g) for g in (data.get("missing_gaps") or [])][:4]
    pitch = str(data.get("pitch_angle") or "").strip()
    return {
        "match_score": score,
        "matching_skills": matching,
        "missing_gaps": gaps,
        "pitch_angle": pitch,
    }


class GroqScorer:
    """Scores jobs using Groq's free-tier API with automatic model fallback and pacing."""

    def __init__(
        self,
        api_key: str,
        profile_md: str,
        calibration_history: list[dict[str, Any]],
        primary_model: str = "openai/gpt-oss-120b",
        fallback_model: str = "qwen/qwen3.8-27b",
        sleep_seconds: float = 20.0,
        client: Optional[Groq] = None,
    ) -> None:
        self.client = client or Groq(api_key=api_key)
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.sleep_seconds = sleep_seconds
        self.system_prompt = build_system_prompt(profile_md, calibration_history)
        self._call_count = 0

    def _call_model(self, model: str, user_prompt: str) -> dict[str, Any]:
        resp = self.client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
        )
        content = resp.choices[0].message.content or "{}"
        return _parse_evaluation(content)

    def score_job(self, title: str, company: str, location: str, jd_clean: str) -> dict[str, Any]:
        """Score a single job, pacing requests to stay under 8K TPM."""
        if self._call_count > 0 and self.sleep_seconds > 0:
            logger.debug("Sleeping %.1fs for Groq rate pacing...", self.sleep_seconds)
            time.sleep(self.sleep_seconds)

        self._call_count += 1
        user_prompt = (
            f"Title: {title}\n"
            f"Company: {company}\n"
            f"Location: {location or 'Not specified'}\n\n"
            f"Job Description:\n{jd_clean}"
        )

        try:
            return self._call_model(self.primary_model, user_prompt)
        except RateLimitError as exc:
            logger.warning(
                "429 rate limit on %s (%s); falling back to %s",
                self.primary_model,
                exc,
                self.fallback_model,
            )
            return self._call_model(self.fallback_model, user_prompt)
