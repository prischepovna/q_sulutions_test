# Company Data Service & Impressum Extraction with DeepSeek (Apache + mod_wsgi + PostgreSQL)

## Task 4 · Store checkout agent

Run from the project directory with Python 3.11+.

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe magento_cart_agent.py --urls urls.txt --channel chrome --headless --inspect-only
```

For an AI run, copy `.env.example` to `.env` and set `DEEPSEEK_API_KEY`, or set
the variable in the process environment. `--env-file` selects a different file.
Task 4 reads only provider keys and `MAGENTO_*` settings from `.env`; unrelated
`.env` assignments are not loaded into the process. It uses the model string
`deepseek:deepseek-flash` by default. Override the model with `--model` or
`MAGENTO_MODEL`. The explicit `--api-key` / `MAGENTO_API_KEY` value is bound to
the selected provider before Browser-Use resolves the model.
DeepSeek receives the tool descriptions, public page observations and cart counts.
Screenshots and results are saved locally.

```powershell
.\venv\Scripts\python.exe magento_cart_agent.py --urls urls.txt --channel msedge --headless
```

Use installed Chrome or Edge with `--channel chrome` or `--channel msedge`.
For Playwright-managed Chromium, run `python -m playwright install chromium` in the
same environment and omit the channel. Each URL gets a temporary browser profile
unless you pass `--profile-dir` to reuse a persistent profile.

Additional CLI options supported by the agent:
- `--llm auto|deepseek|openai|anthropic|google` (default: `auto`, env: `MAGENTO_LLM`)
- `--model <name>` (env: `MAGENTO_MODEL`; defaults per provider)
- `--api-key <key>` (env: `MAGENTO_API_KEY`; falls back to provider-specific env vars)
- `--proxy http://user:pass@host:port` (env: `MAGENTO_PROXY`)
- `--user-agent <ua>` (env: `MAGENTO_USER_AGENT`)
- `--cookies cookies.json` — preload cookies from a JSON file
- `--stealth-js stealth.js` — inject a custom stealth/init script
- `--profile-dir <dir>` — reuse a persistent browser profile
- `--cdp-port <port>` — reject a port already in use instead of attaching blindly
- `--max-steps`, `--timeout`, `--stop-on-success`, `--screenshot-dir`, `--output`

The list accepts one URL or bare domain per line, with blank lines and `#` comments.
Bare domains are normalized to `https://`.

Browser Use 1.0.6 attaches to the browser over loopback CDP via
`browser_use.Agent(task=..., llm='deepseek:deepseek-flash', browser=Browser(cdp_url=...),
tools=tools)`. Custom tools are:
`inspect_store`, `search_catalog`, `click_control`, `choose_variant`,
`set_product_quantity`, `report_platform`, `verify_magento_cart` and
`open_verified_checkout`.

The required `verify_magento_cart` tool has no injected page handle. It reconnects to
the shared browser over CDP, scans all tabs whose scheme, effective port and host match
the current URL, and prefers a non-empty `mage-cache-storage` result. Its normalized
output includes `in_cart`, `summary_count`, `items_count`, `subtotal`, `skus`,
`added_since_start` and the baseline count. Item objects without a SKU/quantity or with
zero quantity are not counted as cart items.

The script records the cart before the agent starts and independently re-reads it after
the agent run. `success` requires that localStorage became non-empty or that a
server-rendered cart page with product rows was found, and that the cart count or SKU
changed from the baseline. It also verifies that the shipping form is visible and that
its editable address/contact fields are blank before taking the screenshot.
The workflow does not fill checkout fields, submit an order, pay, log in, or interact
with a CAPTCHA. Browser-Use is restricted to the current site through
`Browser(allowed_domains=...)`; the prompt and custom-action filters additionally avoid
final purchase controls. A navigation failure reported as `ERR_HTTP2_PROTOCOL_ERROR`
triggers one retry over HTTP/1.1.

The default results file is `checkout_results.json`. Important statuses are:
- `success` — a new cart item was verified and a blank shipping-form PNG was saved.
- `cart_verified` — cart was verified, but shipping form/screenshot did not succeed.
- `cart_unchanged` — the baseline cart already had items and no new item appeared.
- `cart_unverified` — no new item could be independently verified.
- `checkout_not_empty` — shipping form was found but contains prefilled editable fields.
- `platform_mismatch` — Shopify, WooCommerce, Shopware, JTL or another known platform.
- `blocked` — Cloudflare challenge, CAPTCHA, login wall, or off-site navigation.
- `http_error`, `inspected`, or `error` — page/transport/CLI diagnostic outcome.

A Cloudflare JavaScript challenge, CAPTCHA, HTTP 403 with a Cloudflare server header,
and `__cf_bm` / `cf_clearance` cookies are recorded as blocked. The result also
includes a local trace of browser actions and cart verification. Use `--inspect-only`
for a browser run without cart actions or model requests.

The process exit code is `0` only when no URL ended in a failure status. Successful
platform classification or Cloudflare blocking does not by itself make the exit code
non-zero; `success`, `cart_unverified`, `cart_unchanged`, `checkout_not_empty`,
`cart_verified`, `http_error`, and `error` are treated as failures.

Flask web service running in Docker Compose with PostgreSQL 16, Apache mod_wsgi, Camtasia-style video zoom post-processing, and DeepSeek-powered Impressum/Imprint legal entity extraction with token optimization.

- **web** — Apache with mod_wsgi serving the Flask app, ffmpeg for zoom rendering, and enrichment modules (host port 8000 -> container port 80).
- **db** — PostgreSQL 16 for persistent storage (`companies` and `videos` tables).

Data survives restarts thanks to named volumes: `db_data` (PostgreSQL) and `uploads` (media and sidecars).

---

## Task 5 · QWFV address-entry screen recordings (`capture_address_video.py`)

Records the postal-address entry on each company's Magento checkout while the
**QWFV address-autofill Chrome extension** does its autofill/autocomplete work.
The screencast starts exactly when the address form becomes visible and shows
the mouse cursor and click highlighting.

### 1. Install the extension

The checkout loads QWFV from
`extensions/qwfv-integration-chrome-extension-1.0.0/`. Keep the unpacked
directory together with its `manifest.json`. Use `--extension-dir` to point
to another unpacked QWFV build.

### 2. Run with a Chrome profile

Extensions only load in a **headed persistent context** of the **bundled
Chromium** — `browser.new_context()` never loads them and Chrome/Edge removed
`--load-extension`, so do **not** pass `--channel chrome`. The `user_data_dir`
below *is* the Chrome profile:

```powershell
venv\Scripts\python.exe -m pip install -r requirements.txt
venv\Scripts\python.exe -m playwright install chromium
venv\Scripts\python.exe capture_address_video.py --limit 1 --company "nutrimmun GmbH"
venv\Scripts\python.exe capture_address_video.py --stop-on-first --output address_video_results.json
```

The tool verifies and logs the QWFV service worker before opening checkout.
It reuses the Task 3 Impressum extraction for incomplete addresses (rows
whose address remains incomplete are marked `status=3` and skipped).
The recording starts at the visible shipping form. It captures the selection
of Deutschland, postcode entry and the city-autofill check. The tool types
the street and, when needed, the city with a 500–700 ms pause per letter,
then clicks the matching suggestions. It appends the house number after a
space or types it into a separate field. The order is never submitted.

### 3. CLI / environment

`--company`, `--limit`, `--extension-dir` (`QWFV_EXTENSION_DIR`),
`--profile-dir` (`QWFV_PROFILE_DIR`), `--server` (`QWFV_SERVER`, default
`http://localhost:8010` — host port 8000 on loopback may be taken by another
dev server), `--video-dir` (`QWFV_VIDEO_DIR`), `--width`/`--height`,
`--stop-on-first`, `--reset-profile`, `--env-file`, `--output`
(`QWFV_OUTPUT`), `--model`. `DB_*` and `DEEPSEEK_API_KEY` come from `.env`
(never hard-coded). Note: the compose file maps the database to host port
`5435` so the host CLI can reach it.

### 4. Results

The repository includes a [sample checkout recording](address_videos/nutrimmun_GmbH_sample.webm)
and its [results JSON](address_video_results.json).

Each row is written to the results JSON as soon as the company finishes:
`company_name`, `status` (`ok` / `failed` / `skipped_address` /
`upload_failed`), `video_path`, `video_url` (videos table upserted via the
Task 1 `POST /upload`), `address_source` (`DB` vs `Impressum`), `country`,
`city_autofilled`, `city_selected_from_suggestions`, `street_suggested`,
`house_no_mode`, `error`. Exit code: `0` all recorded, `1` partial, `2` every
company failed (or DB unreachable).

### 5. Pitfalls honored

- One capture at a time: `screencast.start()` and `record_video_dir` must not
  be combined (only the Screencast API is used).
- The suggestion DOM is a configurable constant (`SUGGESTION_ITEM`) with
  `[role=option]` / `[role=listbox] li` fallbacks; matching is exact
  trimmed/case-insensitive text.
- Autofill is async: the city input is polled for up to 3 s after the postcode.
- Idempotent: companies with a `videos.video_url` are skipped, non-empty
  address columns are never overwritten (`COALESCE(NULLIF(col, ''), %s)`),
  all SQL uses `%s` placeholders.

---

## Task 6 · Shareable HTML5 video player (`/watch`, `make_video_links.py`)

Serves a native HTML5 `<video controls>` player page for each company that
has a video and a shareable link token. The URL carries only an opaque
keyed hash instead of the sequential `companies.id`:

```text
http://<host>/watch?id=<HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id))>
```

### 1. Secret

`VIDEO_LINK_SECRET` is required and read from the environment / `.env` only
(never committed, no default in code):

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Put the output into `.env` as `VIDEO_LINK_SECRET=...` and optionally
`VIDEO_BASE_URL=http://localhost:8000`. `docker-compose.yml` passes both
variables to the `web` container.

### 2. Generating links

```powershell
python make_video_links.py
python make_video_links.py --company "nutrimmun GmbH"
python make_video_links.py --base-url http://localhost:8000
python make_video_links.py --force
```

The script selects companies that have a row in `videos`
(`companies.id -> companies.company_name -> videos.company_name -> videos.video_url`),
computes `link_token = HMAC-SHA256(VIDEO_LINK_SECRET, str(id)).hexdigest()`,
stores it in `companies.link_token`, and prints
`<base-url>/watch?id=<token>`. Re-running without `--force` skips companies
that already have a token. `--force` regenerates all tokens — use it after
rotating `VIDEO_LINK_SECRET`, because the old links become invalid. Inside
Docker:

```bash
docker compose exec web python /app/make_video_links.py
```

### 3. Player page and view tracking

- `GET /watch?id=<token>` — missing/blank `id` returns `400`; an unknown
  token (or a company without a video) returns a generic `404` ("link invalid
  or unknown"). A valid token renders the player with
  `<source src="<videos.video_url>" type="video/webm|video/mp4|...">`;
  the MIME type is derived from the file extension.
- The page uses vanilla JavaScript only. It accumulates actual playback time
  (`play`/`playing` start the timer; `pause`, `seeking`, `waiting`, `stalled`,
  `ended` stop it), reports on the video's `ended` event and on `pagehide`
  via `navigator.sendBeacon('/watch_progress', ...)` (fallback:
  `fetch(..., {keepalive: true})`). On `ended` the accumulated counter is
  reset so a replay in the same tab reports only the new view; the counter is
  kept across pause/resume within one playback. Replaying also hides the end
  screen until the video ends again.
- `POST /watch_progress` accepts JSON `{"token": "...", "seconds": <float>}`.
  Views of `<= 5` seconds return `200` and store nothing (the token is still
  checked, so an unknown token returns `404` for short views too). Longer
  views update `companies.video_opened = GREATEST(video_opened, seconds)`
  (longest view wins), rounding seconds to the nearest integer on the server
  after the threshold check; values above 24 h are clamped.
- On `ended` the hidden `#endscreen` block is shown: "Try our Demo Shop"
  linking to https://demo.magento.qaddress.com (`target="_blank"`,
  `rel="noopener"`); there is no auto-navigation or autoplay.

### 4. Schema

`schema.sql` adds idempotently:

```sql
ALTER TABLE companies ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;
```

---

## Task 7 · End-to-end pipeline (`run_pipeline.py`)

Drives every selected company through **enrich → record → link** by invoking
the existing Task 3/5/6 tools via `--company` (`enrich_companies.py`,
`capture_address_video.py`, `make_video_links.py`) and verifies every stage by
re-reading PostgreSQL (the child exit code is never trusted as the verdict).
The pipeline is idempotent, resumable and fault-tolerant; state is persisted
per company/stage in `pipeline_state` and summarized in `pipeline_runs` plus
`pipeline_report.json`.

### 1. Run

```powershell
# Read-only plan: no browser, no DeepSeek, no DB writes
python run_pipeline.py --dry-run

# Full batch (record needs the headed browser, run from the host venv)
python run_pipeline.py

# One company / limited batch
python run_pipeline.py --company "nutrimmun GmbH"
python run_pipeline.py --limit 2

# Stage selection and forcing
python run_pipeline.py --stages enrich,record,link
python run_pipeline.py --from-stage record
python run_pipeline.py --force
python run_pipeline.py --force-stage record

# Retries/workers/output (or PIPELINE_RETRIES / PIPELINE_WORKERS / PIPELINE_OUTPUT)
python run_pipeline.py --workers 2 --retries 2 --output pipeline_report.json
python run_pipeline.py --stop-on-first
python run_pipeline.py --env-file .env
```

- `--workers N` parallelizes **only enrich** (ThreadPoolExecutor, one
  PostgreSQL connection per thread). `record` and `link` are always serial —
  two headed Chromium/extension profiles would fight over the same profile.
- `--retries N` re-attempts a failed stage up to N times with backoff 2s, 4s, …
  **only for transient failures**: enrich `companies.status = 4` (ERROR).
  Deterministic outcomes 1/2/3/5 are not retried. Default 1.
- `--force` re-runs every stage of selected companies; `--force-stage X`
  re-runs only that stage. Changed output puts dependent stages back in
  the plan for the next run. For `link` the adapter passes `--force` to
  `make_video_links.py`. For `record`, only the recorder subprocess uses
  the empty `pipeline_record.videos` view from `schema.sql` via PostgreSQL
  `search_path`. Viewers and the upload service continue using the original
  table. The adapter checks the video URL and update time after upload.
  Rebuild the web service with `docker compose up --build -d` to install
  the view on existing databases before using forced recording.
- After Task 3 succeeds, the pipeline fills missing address columns from
  `raw_json.postal_address` and checks all four fields again.
- `--stop-on-first` disables advance scheduling of enrichment jobs and
  records blocked stages before stopping the batch.
- `companies.status` keeps its Task 3 enrichment meaning; orchestration state
  lives only in `pipeline_state`.

### 2. State machine and resume

Each `(company_id, stage)` is in `pending → running → done | failed | skipped`
(`pipeline_state` has `UNIQUE (company_id, stage)` and `detail JSONB`).
`done` and ordinary `skipped` rows are terminal and never re-run without
`--force`; `failed` is terminal for the current run and retried on the next
invocation. A stage skipped because its predecessor failed is stored as
`skipped` with `detail.reason = "blocked"` and reported as **blocked**, not
failed; it is retried automatically once the upstream stage succeeds. Stale
`running` rows from a crash/Ctrl-C are reset to `pending` at startup, so
re-running resumes exactly where it stopped. A link without a video is
blocked until an upload becomes available. Already finished stages retain
their saved state and count as `skipped` in the current run's report.

Gates are pure functions of the live DB row (`pipeline.py`): enrich is due
when `status != 0` or any of postcode/city/street/house_no is blank; record is
due when no `videos.video_url` exists; link is due when a video exists and
`link_token` is NULL. `status = 5` (NO_WEBSITE) skips enrich/record with
`no_website` and blocks link. When an address is complete and no video exists,
enrich is skipped and only record + link run.

### 3. Report (`pipeline_report.json`)

The committed report comes from an end-to-end run against a local test
shop with simulated checkout suggestions. The video and watch URLs belong
to that isolated database. Run the pipeline to generate your own URLs.

Example of a mixed batch:

```json
{
  "run_id": 7,
  "status": "completed",
  "total": 12,
  "summary": {
    "enrich": {"done": 3, "skipped": 8, "failed": 1, "blocked": 0},
    "record": {"done": 3, "skipped": 8, "failed": 0, "blocked": 1},
    "link":   {"done": 3, "skipped": 9, "failed": 0, "blocked": 0}
  },
  "companies": [
    {
      "company_name": "ACME GmbH",
      "stages": {"enrich": "skipped", "record": "done", "link": "done"},
      "video_url": "http://localhost:8000/media/ACME_GmbH.webm",
      "watch_url": "http://localhost:8000/watch?id=6f9c2f1a3b…"
    },
    {
      "company_name": "Broken GmbH",
      "stages": {"enrich": "failed", "record": "blocked", "link": "blocked"},
      "error": "transport/API error"
    }
  ]
}
```

`done`, `skipped`, `failed` and `blocked` are distinct counts. The same
summary object is stored in `pipeline_runs.summary`. `--dry-run` writes a
report with `run_id: null`, `status: "dry-run"` and a per-company `plan` list
(`pending` marks stages that would run) and performs no DB writes.
Exit code: `0` when no stage failed, `1` when any stage failed or the run was
aborted with `--stop-on-first`, `2` on config/DB errors, `130` on Ctrl-C.

### 4. Schema

`schema.sql` adds idempotently `pipeline_state` (`company_id`, `stage`,
`status`, timestamps, `error`, `detail JSONB`, `UNIQUE (company_id, stage)`)
and `pipeline_runs` (`started_at`, `finished_at`, `status`, `total`,
`summary JSONB`).

---

## Task 3 Features: Impressum & Imprint Extraction with DeepSeek

### 1. Token Optimization ("Sandwich Cutting")
German Impressum pages often contain large amounts of boilerplate (navigation menus, cookie banners, shop categories, footers). `impressum.py` applies token optimization before sending text to DeepSeek:
1. **HTML Cleanup:** Strips `<script>`, `<style>`, `<nav>`, `<header>`, `<footer>`, `<noscript>`, `<svg>`, `<iframe>`, and deobfuscates protected email addresses.
2. **Head Anchors:** Locates legal opening phrases (`Angaben gemäß § 5 TMG/DDG`, `Impressum`, `Anbieter`, etc.) with a 100-character safety margin.
3. **Tail Anchors:** Locates terminating identifiers (German phone numbers, VAT `DE\d{9}`, Handelsregister `HRB\d+`, `Geschäftsführer`, emails) with a 400-character safety margin.
4. **Budget Cap:** Slices the sandwich `[head - 100 : tail + 400]` capped at `MAX_TEXT_CHARS = 8000` (~2000 tokens heuristic: `len // 4`), logging token reduction percentage.

### 2. DeepSeek API Extraction (JSON Mode)
- **Endpoint:** `https://api.deepseek.com/chat/completions`
- **Model:** `deepseek-chat` (configurable via `DEEPSEEK_MODEL`)
- **JSON mode:** `response_format: {"type": "json_object"}`
- Extracts structured entity fields:
  * `legal_name`: Official legal company name
  * `postal_address`: `{street, house_no, postcode, city, country}`
  * `handelsregister`: Commercial register and court (e.g. `Amtsgericht Münster HRB 6160`)
  * `vat_number`: VAT ID / USt-IdNr (e.g. `DE 217 733 235`)
  * `phone`: Contact telephone
  * `email`: Contact email
  * `responsible_person`: Managing director(s) or responsible representative(s)

### 3. Status Codes
| Code | Name | Description |
|---|---|---|
| `NULL` | `PENDING` | Company imported from CSV, not yet enriched |
| `0` | `OK` | Impressum parsed and all 4 address fields (`street`, `house_no`, `postcode`, `city`) present |
| `1` | `NO_IMPRESSUM_LINK` | Homepage was reachable, but no Impressum/Imprint link was found |
| `2` | `PARSING_FAILED` | Impressum page was fetched, but DeepSeek returned empty fields |
| `3` | `ADDRESS_INCOMPLETE` | Legal fields parsed, but address is missing 1 or more required components |
| `4` | `ERROR` | Network/HTTP error (4xx/5xx, unreachable host, or API failure) |
| `5` | `NO_WEBSITE` | `Web` column in CSV is empty/blank |

---

## Project Structure

```
Dockerfile              Apache + mod_wsgi + Flask + ffmpeg image
docker-compose.yml      Docker Compose services (web, db), volumes, healthchecks
schema.sql              PostgreSQL schema for companies and videos tables
companies.csv           Sample CSV file with company websites
input.csv               Sample CSV input
web_service.py          Flask app with CSV upload, company queries, video endpoints, /watch and /watch_progress
make_video_links.py     Task 6 CLI: generates, stores, and prints shareable /watch?id=... links
pipeline.py             Task 7 pure stage model, gate predicates and per-company planner
run_pipeline.py         Task 7 orchestrator: enrich -> record -> link, state persistence and report
pipeline_report.json    Sample Task 7 report from a real run (generated/overwritten by run_pipeline.py)
impressum.py            Impressum link discovery, HTML cleanup, token optimization, DeepSeek client
enrich_companies.py     CLI runner to enrich pending companies from PostgreSQL
magento_cart_agent.py   Task 4 Browser-Use + Playwright/CDP Magento checkout agent
urls.txt                Task 4 sample URL input
checkout_results.json   Local Task 4 run results (gitignored)
checkout_screenshots/   Local Task 4 screenshots (gitignored)
apply_zoom.py           Camtasia-style zoom post-processing via ffmpeg zoompan
video_client.py         Client helper for video upload and processing
capture_video.py        Recording runner reading CSV and uploading videos
capture_address_video.py Task 5 CLI: QWFV checkout address-entry recordings
address_entry.py        Task 5 deterministic address-entry scenario + suggestion detector
extensions/qwfv-integration-chrome-extension-1.0.0/  Task 5 Chrome extension (gitignored zip)
address_videos/         Task 5 screencasts (gitignored)
requirements.txt        Local dependencies: Task 4 + Flask service + tests
requirements-server.txt Server dependencies (Flask, psycopg2, BeautifulSoup, requests, python-dotenv)
requirements-client.txt Client/test dependencies (requests, playwright, pytest, BeautifulSoup)
tests/                  Pytest suite (Task 1-4, impressum, web service, zoom, integration agents)
```

---

## Configuration

Create `.env` based on `.env.example`:
```bash
cp .env.example .env
```

Set your DeepSeek API key and any optional Task 4 settings:
```env
DEEPSEEK_API_KEY=sk-your-deepseek-api-key-here
MAGENTO_MODEL=deepseek-flash
# MAGENTO_PROXY=http://user:pass@host:port
# MAGENTO_USER_AGENT=Mozilla/5.0 ...

DB_NAME=videos
DB_USER=video_user
DB_PASSWORD=video_pass
DEEPSEEK_MODEL=deepseek-chat
```

---

## Running the Service (Docker)

```bash
docker compose up --build -d
```
The service will be available at `http://localhost:8000`.

---

## API Endpoints

### 1. Upload Companies CSV
- **Form UI:** `GET http://localhost:8000/upload_companies`
- **API POST:** `POST http://localhost:8000/upload_companies`
```bash
curl -F "file=@companies.csv" http://localhost:8000/upload_companies
```
Response:
```json
{
  "status": "ok",
  "imported": 6,
  "updated": 0,
  "total_rows": 6
}
```
*Idempotent: Re-uploading updates base info without overwriting existing enrichment results.*

### 2. List Companies
- **All companies:** `GET http://localhost:8000/companies`
- **Filter by status:** `GET http://localhost:8000/companies?status=0`
```bash
curl http://localhost:8000/companies
```

### 3. Get Single Company
```bash
curl "http://localhost:8000/companies/nutrimmun%20GmbH"
```

### 4. Video Endpoints (Tasks 1 & 2)
- `POST /upload`: Upload video and optional sidecar.
- `POST /process`: Trigger zoom processing on uploaded video.
- `GET /get_video_url?company_name=<name>`: Retrieve processed video URL.
- `GET /media/<filename>`: Static media streaming.

### 5. Shareable Player Endpoints (Task 6)
- `GET /watch?id=<token>`: HTML5 player page for the token's company video.
- `POST /watch_progress`: JSON `{"token": "...", "seconds": <float>}`; updates
  `companies.video_opened` when `seconds > 5` using `GREATEST`.

---

## CLI Enrichment Tool (`enrich_companies.py`)

Run the enrichment tool directly from the host or inside the container:

```bash
# Enrich all pending or non-zero companies
python enrich_companies.py

# Enrich one specific company
python enrich_companies.py --company "nutrimmun GmbH"

# Limit processing count
python enrich_companies.py --limit 5

# Re-process companies with a specific status (e.g. status 1)
python enrich_companies.py --status 1
```

Inside Docker:
```bash
docker compose exec web python /app/enrich_companies.py --company "nutrimmun GmbH"
```

---

## Testing

Run the full pytest suite locally:
```bash
python -m pytest
```
Output:
```
tests/test_enrich_companies.py ......... [  7%]
tests/test_ffmpeg_integration.py sssss   [ 11%]
tests/test_impressum.py ................ [ 24%]
tests/test_magento_cart_agent.py ................ [ 38%]
tests/test_sidecar.py ............       [ 48%]
tests/test_web_service.py .............. [ 59%]
tests/test_zoom_calc.py ................ [100%]
===================== 120 passed, 5 skipped in 2:28 ======================
```

Run only Task 4 (the browser integration tests require installed Chrome):

```powershell
.\venv\Scripts\python.exe -m pytest -q tests\test_magento_cart_agent.py
```
