-- Database schema for Task 1, 2, and 3

CREATE TABLE IF NOT EXISTS videos (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    video_url TEXT NOT NULL,
    file_path TEXT NOT NULL,
    processed_video_url TEXT,
    sidecar_path TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS sidecar_path TEXT;

CREATE TABLE IF NOT EXISTS companies (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    language TEXT,
    country TEXT,
    postcode TEXT,
    city TEXT,
    street TEXT,
    house_no TEXT,
    web TEXT,
    status INTEGER,
    impressum_url TEXT,
    legal_name TEXT,
    postal_address TEXT,
    handelsregister TEXT,
    vat_number TEXT,
    phone TEXT,
    email TEXT,
    responsible_person TEXT,
    raw_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_companies_status ON companies(status);
CREATE INDEX IF NOT EXISTS idx_companies_name ON companies(company_name);

-- Task 6: shareable video links
ALTER TABLE companies ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;

-- Task 7: pipeline orchestration state
-- Only the forced recorder uses this search_path. Uploads and viewers
-- keep using public.videos, even if the recorder crashes before upload.
CREATE SCHEMA IF NOT EXISTS pipeline_record;
CREATE OR REPLACE VIEW pipeline_record.videos AS
    SELECT company_name, video_url FROM public.videos WHERE FALSE;

CREATE TABLE IF NOT EXISTS pipeline_state (
    id          SERIAL PRIMARY KEY,
    company_id  INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    stage       TEXT    NOT NULL CHECK (stage IN ('enrich','record','link')),
    status      TEXT    NOT NULL CHECK (status IN ('pending','running','done','skipped','failed')),
    started_at  TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error       TEXT,
    detail      JSONB,
    UNIQUE (company_id, stage)
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          SERIAL PRIMARY KEY,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status      TEXT,      -- 'running' | 'completed' | 'aborted'
    total       INTEGER,
    summary     JSONB      -- {"enrich":{"done":3,"skipped":5,"failed":1}, ...}
);
