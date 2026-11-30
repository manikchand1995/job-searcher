"""Database layer for Turso Cloud SQLite (with local SQLite support for testing)."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

logger = logging.getLogger(__name__)

TRACKING_QUERY_PARAMS = frozenset({
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "refid",
    "source",
    "src",
    "trk",
    "trkinfo",
    "fbclid",
    "gclid",
    "gh_src",
    "lever-source",
    "ashby_jid",
    "jk",
    "tk",
    "from",
})

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS jobs_cache (
        url_hash TEXT PRIMARY KEY,
        content_hash TEXT NOT NULL,
        source TEXT NOT NULL,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT,
        apply_url TEXT NOT NULL,
        jd_clean TEXT,
        stage1_passed BOOLEAN DEFAULT 0,
        match_score INTEGER,
        evaluation_json TEXT,
        status TEXT DEFAULT 'new',
        reject_reason TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        emailed_at TIMESTAMP,
        status_updated_at TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_content_hash ON jobs_cache(content_hash)",
    "CREATE INDEX IF NOT EXISTS idx_status ON jobs_cache(status)",
    "CREATE INDEX IF NOT EXISTS idx_pending_email ON jobs_cache(status, match_score)",
]


def normalize_url(raw_url: str) -> str:
    """Normalize a job URL by stripping tracking params and fragments."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    filtered_params.sort(key=lambda item: (item[0], item[1]))
    query = urlencode(filtered_params)
    return urlunparse((scheme, netloc, path, "", query, ""))


def compute_url_hash(raw_url: str) -> str:
    """Compute SHA-256 hex digest of the normalized canonical URL."""
    canonical = normalize_url(raw_url)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_content_hash(company: str, title: str, jd_clean: str) -> str:
    """Compute SHA-256 hex digest of company + title + first 500 chars of clean JD."""
    norm_company = (company or "").strip().lower()
    norm_title = (title or "").strip().lower()
    jd_prefix = (jd_clean or "")[:500]
    payload = f"{norm_company}|{norm_title}|{jd_prefix}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _encode_turso_arg(value: Any) -> dict[str, Any]:
    if value is None:
        return {"type": "null", "value": None}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    return {"type": "text", "value": str(value)}


def _decode_turso_cell(cell: dict[str, Any]) -> Any:
    cell_type = cell.get("type")
    if cell_type == "null":
        return None
    value = cell.get("value")
    if cell_type == "integer" and value is not None:
        return int(value)
    if cell_type == "float" and value is not None:
        return float(value)
    return value


class TursoHttpClient:
    """Lightweight Turso HTTP Pipeline API client (/v2/pipeline)."""

    def __init__(self, turso_url: str, turso_token: str, timeout: int = 15) -> None:
        http_url = turso_url.strip().rstrip("/")
        if http_url.startswith("libsql://"):
            http_url = "https://" + http_url[len("libsql://"):]
        self.endpoint = f"{http_url}/v2/pipeline"
        self.headers = {
            "Authorization": f"Bearer {turso_token}",
            "Content-Type": "application/json",
        }
        self.timeout = timeout

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        payload = {
            "requests": [
                {
                    "type": "execute",
                    "stmt": {
                        "sql": sql,
                        "args": [_encode_turso_arg(p) for p in params],
                    },
                },
                {"type": "close"},
            ]
        }
        resp = requests.post(
            self.endpoint,
            headers=self.headers,
            json=payload,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results", [])
        if not results:
            return []
        first = results[0]
        if first.get("type") == "error":
            err_msg = first.get("error", {}).get("message", "Unknown Turso error")
            raise RuntimeError(f"Turso SQL error: {err_msg}")
        exec_res = first.get("response", {}).get("result", {})
        cols = [col["name"] for col in exec_res.get("cols", [])]
        rows: list[dict[str, Any]] = []
        for raw_row in exec_res.get("rows", []):
            rows.append({
                col: _decode_turso_cell(cell)
                for col, cell in zip(cols, raw_row)
            })
        return rows


class LocalSQLiteClient:
    """Local SQLite client for unit tests and dry-runs."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        if cur.description is None:
            return []
        return [dict(row) for row in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()


class JobDatabase:
    """High-level repository for `jobs_cache` operations."""

    def __init__(self, client: TursoHttpClient | LocalSQLiteClient) -> None:
        self.client = client

    @classmethod
    def from_env_or_local(
        cls,
        turso_url: Optional[str],
        turso_token: Optional[str],
        local_fallback_path: Optional[str | Path] = None,
    ) -> "JobDatabase":
        if turso_url and turso_token:
            return cls(TursoHttpClient(turso_url, turso_token))
        path_str = str(local_fallback_path) if local_fallback_path else ":memory:"
        logger.warning("Turso credentials not set; using local SQLite at %s", path_str)
        return cls(LocalSQLiteClient(path_str))

    def ensure_schema(self) -> None:
        for stmt in SCHEMA_STATEMENTS:
            self.client.execute(stmt)

    def is_duplicate(self, url_hash: str, content_hash: str) -> bool:
        rows = self.client.execute(
            "SELECT 1 AS hit FROM jobs_cache WHERE url_hash = ? OR content_hash = ? LIMIT 1",
            (url_hash, content_hash),
        )
        return len(rows) > 0

    def insert_stage1_rejected(
        self,
        url_hash: str,
        content_hash: str,
        source: str,
        company: str,
        title: str,
        location: str,
        apply_url: str,
        jd_clean: str,
    ) -> None:
        self.client.execute(
            """
            INSERT OR IGNORE INTO jobs_cache (
                url_hash, content_hash, source, company, title,
                location, apply_url, jd_clean, stage1_passed, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'new')
            """,
            (url_hash, content_hash, source, company, title, location, apply_url, jd_clean),
        )

    def insert_scored_job(
        self,
        url_hash: str,
        content_hash: str,
        source: str,
        company: str,
        title: str,
        location: str,
        apply_url: str,
        jd_clean: str,
        match_score: int,
        evaluation_json: str,
    ) -> None:
        self.client.execute(
            """
            INSERT OR IGNORE INTO jobs_cache (
                url_hash, content_hash, source, company, title,
                location, apply_url, jd_clean, stage1_passed,
                match_score, evaluation_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'new')
            """,
            (
                url_hash,
                content_hash,
                source,
                company,
                title,
                location,
                apply_url,
                jd_clean,
                match_score,
                evaluation_json,
            ),
        )

    def get_calibration_history(self, limit: int = 12) -> list[dict[str, Any]]:
        return self.client.execute(
            """
            SELECT company, title, location, match_score, status, reject_reason, evaluation_json
            FROM jobs_cache
            WHERE status IN ('applied', 'rejected')
            ORDER BY COALESCE(status_updated_at, created_at) DESC
            LIMIT ?
            """,
            (limit,),
        )

    def get_pending_email_jobs(self, min_score: int, limit: int = 20) -> list[dict[str, Any]]:
        return self.client.execute(
            """
            SELECT url_hash, source, company, title, location, apply_url,
                   match_score, evaluation_json
            FROM jobs_cache
            WHERE status = 'new'
              AND stage1_passed = 1
              AND match_score >= ?
            ORDER BY match_score DESC, created_at DESC
            LIMIT ?
            """,
            (min_score, limit),
        )

    def mark_emailed(self, url_hashes: list[str]) -> None:
        if not url_hashes:
            return
        placeholders = ",".join("?" for _ in url_hashes)
        self.client.execute(
            f"""
            UPDATE jobs_cache
            SET status = 'emailed',
                emailed_at = CURRENT_TIMESTAMP
            WHERE url_hash IN ({placeholders})
            """,
            tuple(url_hashes),
        )

    def prune_old_stage1_rejected(self, days: int = 60) -> None:
        self.client.execute(
            """
            DELETE FROM jobs_cache
            WHERE stage1_passed = 0
              AND status = 'new'
              AND created_at < datetime('now', ?)
            """,
            (f"-{int(days)} days",),
        )
