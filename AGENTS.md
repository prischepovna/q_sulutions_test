# Project Knowledge Base & Agent Skill: Company Data Service & Video Zoom Processing

This document serves as persistent domain knowledge and operational guidelines for AI agents working in this repository.

---

## 1. Project Overview & Architecture

The project is a backend system designed for:
1. **Impressum / Imprint Data Extraction**: Extracting and enriching structured legal entity details from German/European company websites using DeepSeek LLM (`deepseek-chat`).
2. **Video Zoom & Pan Processing**: Applying Camtasia-style smooth zoom/pan post-processing to screen recordings via `ffmpeg`.
3. **Company & Media Management**: Providing a Flask-based REST/web service deployed with Apache + `mod_wsgi` backed by PostgreSQL 16.
4. **AI Browser Checkout Capture**: Driving independent Magento shop URLs with Playwright, Browser-Use 1.0.6, and DeepSeek to add a new cart item and screenshot an empty shipping form.

### Repository Layout
- `web_service.py` — Flask application providing REST APIs and UI for CSV uploads, company querying, and video management; also serves the Task 6 shareable player (`GET /watch?id=<token>`, `POST /watch_progress`).
- `make_video_links.py` — Task 6 CLI: generates/stores `companies.link_token` (HMAC-SHA256 with `VIDEO_LINK_SECRET`) for companies with videos and prints `/watch?id=...` URLs (`--company`, `--base-url`, `--force`); idempotent without `--force`.
- `pipeline.py` — Task 7 pure stage model, DB-row gate predicates and per-company planner (`plan_stages`, `StageResult`).
- `run_pipeline.py` — Task 7 orchestrator: enrich → record → link via `--company` subprocesses, verifies each stage by re-reading the DB, persists `pipeline_state`/`pipeline_runs` and writes `pipeline_report.json`.
- `impressum.py` — HTML parser, anchor-based token optimization ("Sandwich Cutting"), and DeepSeek Chat API client (JSON mode).
- `enrich_companies.py` — CLI worker for batch-enriching companies stored in PostgreSQL.
- `magento_cart_agent.py` — Task 4 Playwright/CDP + Browser-Use agent for Magento cart and checkout capture.
- `capture_address_video.py` — Task 5 CLI: persistent headed Chromium + QWFV extension, screencast of the checkout address entry, upload + DB update.
- `address_entry.py` — Task 5 deterministic address-entry scenario and QWFV suggestion-list detector (unit-tested separately).
- `extensions/qwfv-integration-chrome-extension-1.0.0/` — Task 5 Chrome extension (content-script-only; no service worker).
- `urls.txt` — sample Task 4 URL input; blank lines and `#` comments are ignored.
- `apply_zoom.py` & `qscript.py` — `ffmpeg zoompan` calculation and execution engine.
- `capture_video.py` & `video_client.py` — Browser automation/screen recording and upload utilities.
- `schema.sql` — PostgreSQL DDL defining `companies` and `videos` tables with relevant indexes.
- `Dockerfile` & `docker-compose.yml` — Containerization setup (Apache 2.4, mod_wsgi, Python 3, PostgreSQL 16, ffmpeg).
- `tests/` — Pytest suite covering enrichers, web service, sidecar parsing, zoom, and the Task 4 browser agent.

---

## 2. Core Functional Modules

### A. Impressum Extraction & Token Optimization (`impressum.py`)
- **Link Discovery**: Scrapes homepages for Impressum/Imprint links based on German/English keywords (`impressum`, `imprint`, `kontakt`, `rechtliche-hinweise`, etc.).
- **Token Reduction ("Sandwich Cutting")**:
  - Drops unnecessary DOM branches: `<script>`, `<style>`, `<nav>`, `<header>`, `<footer>`, `<noscript>`, `<svg>`, `<iframe>`.
  - Locates head anchor: legal disclosures (e.g. `Angaben gemäß § 5 TMG/DDG`, `Impressum`).
  - Locates tail anchor: VAT IDs (`DE\d{9}`), commercial register numbers (`HRB\d+`), phone numbers, emails, managing directors (`Geschäftsführer`).
  - Slices window `[head - 100 : tail + 400]`, capped at `MAX_TEXT_CHARS = 8000` (~2000 tokens heuristic: `len // 4`).
- **DeepSeek Integration**:
  - Uses `https://api.deepseek.com/chat/completions` with JSON schema enforcement (`response_format: {"type": "json_object"}`).
  - Extracts fields: `legal_name`, `postal_address` (`street`, `house_no`, `postcode`, `city`, `country`), `handelsregister`, `vat_number`, `phone`, `email`, `responsible_person`.
- **Status Codes**:
  - `NULL / None`: Pending (imported from CSV, unhandled)
  - `0`: OK (all core address fields parsed)
  - `1`: NO_IMPRESSUM_LINK
  - `2`: PARSING_FAILED (empty response/data from LLM)
  - `3`: ADDRESS_INCOMPLETE (missing street, house_no, postcode, or city)
  - `4`: ERROR (network, HTTP, or LLM failure)
  - `5`: NO_WEBSITE (empty URL)

### B. AI Browser Checkout Agent (`magento_cart_agent.py`)
- Launches one persistent Playwright Chromium context per URL and exposes it through loopback CDP.
- Attaches Browser-Use 1.0.6 with `Browser(cdp_url=..., keep_alive=True)`, custom `Tools()` actions, and `deepseek:<model>` routing through the DeepSeek provider.
- Reads `mage-cache-storage` over an independent CDP connection, scoped to the current URL's scheme, effective port and host.
- Records the baseline cart, polls delayed AJAX updates, and verifies that a new item was added before reporting success.
- Falls back to server-rendered Magento cart rows when localStorage is unavailable.
- Detects Cloudflare/CAPTCHA/login/off-site blockers and common non-Magento platforms.
- Requires a visible, blank shipping form before screenshotting it to `checkout_screenshots/`.
- Writes incremental JSON results and uses a non-zero exit code for partial/full failures.

### C. Video Zoom Post-processing (`apply_zoom.py`)
- Takes video recordings and optional sidecar metadata (JSON specifying zoom coordinates and keyframe timing).
- Dynamically generates `ffmpeg -filter_complex zoompan` filters to smoothly zoom into active UI areas and pan across the frame.

### D. Database Model (`schema.sql`)
- **`companies`**: Stores base company information, extraction status, scraped legal fields, address components, and `raw_json` payload.
- **`videos`**: Stores company name associations, raw video paths, processed video output URLs, and sidecar paths.

---

## 3. Operational Guidelines for Agents

### Working with the Codebase
- **Environment**: Python virtualenv is typically located at `venv/`.
- **Environment Variables** (`.env`):
  - `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`
  - `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL` (default: `deepseek-chat`)
  - Task 4: `MAGENTO_LLM`, `MAGENTO_MODEL`, `MAGENTO_API_KEY`, `MAGENTO_PROXY`, `MAGENTO_USER_AGENT`
  - Task 6: `VIDEO_LINK_SECRET` (required HMAC key, never hard-coded/committed), `VIDEO_BASE_URL`
  - Task 7: optional `PIPELINE_WORKERS`, `PIPELINE_RETRIES`, `PIPELINE_OUTPUT` mirrors of CLI flags
  - `UPLOAD_DIR`, `MEDIA_DIR`
- **Running Tests**:
  - Use `pytest` to execute tests: `python -m pytest` or `pytest tests/`.
  - Run Task 4 separately with `python -m pytest tests/test_magento_cart_agent.py`; browser integration tests require installed Chrome.
  - Tests do not require live external API calls when using mocks (see `tests/test_impressum.py` and `tests/test_enrich_companies.py`).
  - `tests/test_magento_cart_agent.py` includes a `FunctionModel` end-to-end checkout/screenshot test with a local HTTP shop.

### CLI Magento Checkout Agent Usage

```bash
# Safe local/browser smoke test without a DeepSeek key
python magento_cart_agent.py --urls urls.txt --channel chrome --headless --inspect-only

# Real agent run (requires DEEPSEEK_API_KEY and may add cart items)
python magento_cart_agent.py --urls urls.txt --channel chrome --headless

# Stop after the first independently verified new cart item
python magento_cart_agent.py --urls urls.txt --channel chrome --headless --stop-on-success
```

### Task 5 Address-Video Runner Usage
```bash
# Single company, one recording (headed bundled Chromium + QWFV extension)
python capture_address_video.py --company "nutrimmun GmbH"

# Batch until the first successful video, custom output JSON
python capture_address_video.py --stop-on-first --output address_video_results.json

# Exit codes: 0 all ok, 1 partial, 2 all failed / DB unreachable
```

### CLI Enrichment Runner Usage
```bash
# Enrich all pending or failed entries
python enrich_companies.py

# Enrich a single target company
python enrich_companies.py --company "nutrimmun GmbH"

# Limit processing count
python enrich_companies.py --limit 10

# Re-run specific failure statuses
python enrich_companies.py --status 1
```

### Task 6 Shareable Video Links
```bash
# Generate/print links for all companies with videos (skips existing tokens)
python make_video_links.py

# One company, custom base URL, or rotate/regenerate all tokens
python make_video_links.py --company "nutrimmun GmbH"
python make_video_links.py --base-url http://localhost:8000
python make_video_links.py --force

# Verify /watch in a browser: http://localhost:8000/watch?id=<token>
# video_opened stores the longest actual playback time (> 5 s) via GREATEST.
```
`companies.link_token TEXT UNIQUE` and `companies.video_opened INTEGER NOT NULL DEFAULT 0`
are added idempotently by `schema.sql`; missing `id` → 400, unknown token → 404.

### Task 7 End-to-end Pipeline
```bash
# Read-only per-company stage plan (no browser/DeepSeek/DB writes)
python run_pipeline.py --dry-run

# Full batch or one company; workers parallelize only enrich, record/link stay serial
python run_pipeline.py
python run_pipeline.py --company "nutrimmun GmbH" --limit 2
python run_pipeline.py --workers 2 --retries 2

# Stage selection / forcing / stop-on-first / output
python run_pipeline.py --from-stage record
python run_pipeline.py --force-stage link
python run_pipeline.py --stop-on-first --output pipeline_report.json
```
State: `pipeline_state` per (company_id, stage) UNIQUE; `pipeline_runs.summary` = report summary.
Gates (`pipeline.py`): enrich due if status != 0 or address incomplete; record due if no video_url;
link due if video exists and link_token NULL. Blocked downstream is stored as skipped with
`detail.reason='blocked'` and reported as `blocked`, not failed. `status=5` skips enrich/record.
Adapters invoke the Task 3/5/6 tools via `--company` and confirm outcomes by re-reading the DB.

### Docker Commands
```bash
# Start web service and PostgreSQL
docker compose up --build -d

# Check logs
docker compose logs -f web

# Run database or CLI inside container
docker compose exec web python /app/enrich_companies.py
```
