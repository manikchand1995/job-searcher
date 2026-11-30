CREATE TABLE IF NOT EXISTS jobs_cache (
    url_hash TEXT PRIMARY KEY,          -- SHA-256 of canonical URL
    content_hash TEXT NOT NULL,         -- SHA-256 of company + title + first 500 chars of JD
    source TEXT NOT NULL,               -- linkedin | indeed | naukri | glassdoor | google | greenhouse | lever | ashby
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT,
    apply_url TEXT NOT NULL,
    jd_clean TEXT,
    stage1_passed BOOLEAN DEFAULT 0,
    match_score INTEGER,
    evaluation_json TEXT,               -- Structured Groq output (skills, gaps, pitch_angle)
    status TEXT DEFAULT 'new',          -- 'new' | 'emailed' | 'applied' | 'rejected'
    reject_reason TEXT,                 -- 'wrong_stack' | 'wrong_level' | 'other'
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    emailed_at TIMESTAMP,
    status_updated_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_content_hash ON jobs_cache(content_hash);
CREATE INDEX IF NOT EXISTS idx_status ON jobs_cache(status);
CREATE INDEX IF NOT EXISTS idx_pending_email ON jobs_cache(status, match_score);
