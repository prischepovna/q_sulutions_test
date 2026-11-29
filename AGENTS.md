# Project Knowledge Base & Agent Skill: Company Data Service & Video Zoom Processing

This document serves as persistent domain knowledge and operational guidelines for AI agents working in this repository.

---

## 1. Project Overview & Architecture

The project is a backend system designed for:
1. **Impressum / Imprint Data Extraction**: Extracting and enriching structured legal entity details from German/European company websites using DeepSeek LLM (`deepseek-chat`).
2. **Video Zoom & Pan Processing**: Applying Camtasia-style smooth zoom/pan post-processing to screen recordings via `ffmpeg`.
3. **Company & Media Management**: Providing a Flask-based REST/web service deployed with Apache + `mod_wsgi` backed by PostgreSQL 16.

### Repository Layout
- `web_service.py` — Flask application providing REST APIs and UI for CSV uploads, company querying, and video management.
- `impressum.py` — HTML parser, anchor-based token optimization ("Sandwich Cutting"), and DeepSeek Chat API client (JSON mode).
- `enrich_companies.py` — CLI worker for batch-enriching companies stored in PostgreSQL.
- `apply_zoom.py` & `qscript.py` — `ffmpeg zoompan` calculation and execution engine.
- `capture_video.py` & `video_client.py` — Browser automation/screen recording and upload utilities.
- `schema.sql` — PostgreSQL DDL defining `companies` and `videos` tables with relevant indexes.
- `Dockerfile` & `docker-compose.yml` — Containerization setup (Apache 2.4, mod_wsgi, Python 3, PostgreSQL 16, ffmpeg).
- `tests/` — Pytest test suite covering enrichers, web service, sidecar parsing, and zoom calculations.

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

### B. Video Zoom Post-processing (`apply_zoom.py`)
- Takes video recordings and optional sidecar metadata (JSON specifying zoom coordinates and keyframe timing).
- Dynamically generates `ffmpeg -filter_complex zoompan` filters to smoothly zoom into active UI areas and pan across the frame.

### C. Database Model (`schema.sql`)
- **`companies`**: Stores base company information, extraction status, scraped legal fields, address components, and `raw_json` payload.
- **`videos`**: Stores company name associations, raw video paths, processed video output URLs, and sidecar paths.

---

## 3. Operational Guidelines for Agents

### Working with the Codebase
- **Environment**: Python virtualenv is typically located at `venv/`.
- **Environment Variables** (`.env`):
  - `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`
  - `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL` (default: `deepseek-chat`)
  - `UPLOAD_DIR`, `MEDIA_DIR`
- **Running Tests**:
  - Use `pytest` to execute tests: `python -m pytest` or `pytest tests/`.
  - Tests do not require live external API calls when using mocks (see `tests/test_impressum.py` and `tests/test_enrich_companies.py`).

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

### Docker Commands
```bash
# Start web service and PostgreSQL
docker compose up --build -d

# Check logs
docker compose logs -f web

# Run database or CLI inside container
docker compose exec web python /app/enrich_companies.py
```
