# Automated Job Search & Calibration Pipeline

A **$0-cost, zero-server-maintenance** job-hunting pipeline that crawls job boards (`python-jobspy`) and direct company ATS feeds (Greenhouse, Lever, Ashby), deduplicates via dual SHA-256 hashing in Turso SQLite, evaluates fit with Groq's free API + self-calibrating feedback history, sends twice-daily HTML digests (8:00 AM & 4:00 PM IST), and tracks `Applied` / `Rejected` actions via HMAC-signed Cloudflare Worker links.

## Setup & Deployment

### 1. Provision Free Services
1. **Turso:** Create a database (`turso db create job-hunter`), apply `schema.sql` (`turso db shell job-hunter < schema.sql`), and save `TURSO_URL` and `TURSO_TOKEN`.
2. **Groq:** Create a free API key at [console.groq.com](https://console.groq.com) (`GROQ_API_KEY`).
3. **Gmail:** Enable 2FA and generate an App Password (`GMAIL_USER`, `GMAIL_APP_PASSWORD`).
4. **HMAC Secret:** Generate a 32-byte hex secret (`openssl rand -hex 32`) as `FEEDBACK_SECRET`.

### 2. Deploy Cloudflare Worker
```bash
cd worker
npx wrangler deploy
npx wrangler secret put TURSO_URL
npx wrangler secret put TURSO_TOKEN
npx wrangler secret put FEEDBACK_SECRET
```
Save the deployed Worker URL as `WORKER_BASE_URL`.

### 3. Configure Profile & Preferences
- `config/profile.md`: Your skills, experience summary, and current projects.
- `config/preferences.yaml`: Target roles, locations, job boards, `min_match_score`, and keyword filters.
- `config/companies.yaml`: Direct Greenhouse, Lever, and Ashby company board slugs.

### 4. Enable GitHub Actions Cron
Add all 7 secrets (`TURSO_URL`, `TURSO_TOKEN`, `GROQ_API_KEY`, `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `FEEDBACK_SECRET`, `WORKER_BASE_URL`) to **GitHub Repo → Settings → Secrets and variables → Actions**, then trigger `Job Search Digest` via `workflow_dispatch` to test.

### Local Testing
```bash
pip install -r requirements.txt
pytest -v
python -m src.main --dry-run
```
