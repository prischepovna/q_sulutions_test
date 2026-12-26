"""run_pipeline.py - Task 7 end-to-end orchestrator: enrich -> record -> link.

Drives every selected company in PostgreSQL through the existing Task 3/5/6
tools (invoked via ``--company``, never reimplemented), verifies each stage by
re-reading the database, persists per-(company, stage) state in
``pipeline_state`` and writes a machine-readable report.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from dotenv import dotenv_values

import pipeline as pl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENRICH_SCRIPT = os.path.join(BASE_DIR, 'enrich_companies.py')
RECORD_SCRIPT = os.path.join(BASE_DIR, 'capture_address_video.py')
LINKS_SCRIPT = os.path.join(BASE_DIR, 'make_video_links.py')
DEFAULT_BASE_URL = 'http://localhost:8000'
DEFAULT_OUTPUT = 'pipeline_report.json'


# ---------------------------------------------------------------------------
# Environment / CLI
# ---------------------------------------------------------------------------

def load_env_file(argv: list[str] | None = None) -> None:
    """Load ``--env-file`` (default ``.env``) BEFORE argparse reads defaults.

    Uses ``dotenv_values`` + ``setdefault`` so real environment variables win
    and the Task 4 ``PYTHON_DOTENV_DISABLED`` quirk does not silently drop
    values from the file.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    env_file = Path('.env')
    for index, arg in enumerate(argv):
        if arg == '--env-file' and index + 1 < len(argv):
            env_file = Path(argv[index + 1])
        elif arg.startswith('--env-file='):
            env_file = Path(arg.split('=', 1)[1])
    if not env_file.is_file():
        return
    for key, value in dotenv_values(env_file).items():
        if value is not None:
            os.environ.setdefault(key, value)


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def parse_args(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> argparse.Namespace:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        description='Task 7: enrich -> record -> link pipeline orchestrator.',
    )
    parser.add_argument('--company', default=None,
                        help='Process only this exact company name.')
    parser.add_argument('--limit', type=int, default=None,
                        help='Process at most N companies.')
    parser.add_argument('--stages', default=None,
                        help='Comma-separated subset of enrich,record,link.')
    parser.add_argument('--from-stage', choices=pl.STAGES, default=None,
                        help='Drop all stages before this one from every plan.')
    parser.add_argument('--force', action='store_true',
                        help='Re-run every stage of every selected company.')
    parser.add_argument('--force-stage', choices=pl.STAGES, default=None,
                        help='Re-run only the named stage.')
    parser.add_argument('--retries', type=int,
                        default=_env_int(env, 'PIPELINE_RETRIES', 1),
                        help='Re-attempts for transient failures (default: 1).')
    parser.add_argument('--stop-on-first', action='store_true',
                        help='Abort the batch after the first failed stage.')
    parser.add_argument('--workers', type=int,
                        default=_env_int(env, 'PIPELINE_WORKERS', 1),
                        help='Enrich workers (record and link stay serial).')
    parser.add_argument('--dry-run', action='store_true',
                        help='Print the plan without any side effects.')
    parser.add_argument('--output',
                        default=env.get('PIPELINE_OUTPUT') or DEFAULT_OUTPUT,
                        help='Path of the JSON report.')
    parser.add_argument('--env-file', default='.env',
                        help='Path to the .env file loaded before argparse.')
    args = parser.parse_args(argv)

    if args.stages is not None:
        parts = [part.strip() for part in args.stages.split(',') if part.strip()]
        unknown = set(parts) - pl.STAGE_SET
        if unknown:
            parser.error(f'--stages contains unknown stage(s): {sorted(unknown)}')
        args.stages = parts
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be >= 1')
    if args.retries < 0:
        parser.error('--retries must be >= 0')
    if args.workers < 1:
        parser.error('--workers must be >= 1')
    return args


# ---------------------------------------------------------------------------
# PostgreSQL access (one connection per thread via thread-local storage)
# ---------------------------------------------------------------------------

class PostgresDB:
    """Thin DB layer used by the orchestrator and the real stage adapters."""

    def __init__(self, connect_fn: Callable[[], Any] | None = None):
        self._local = threading.local()
        self._connect_fn = connect_fn
        self._lock = threading.Lock()
        self._connections: list[Any] = []

    def _connect(self):
        if self._connect_fn is not None:
            return self._connect_fn()
        # Imported lazily so --env-file is loaded before web_service's own
        # load_dotenv() runs, and so pure unit tests need no Flask/psycopg2.
        import web_service
        return web_service.connect(retries=3, delay=1.0)

    def conn(self):
        conn = getattr(self._local, 'conn', None)
        if conn is None or getattr(conn, 'closed', 0):
            conn = self._connect()
            self._local.conn = conn
            with self._lock:
                self._connections.append(conn)
        return conn

    def close_thread_connection(self) -> None:
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._local.conn = None

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._connections)
            self._connections.clear()
        for conn in conns:
            try:
                if not getattr(conn, 'closed', 0):
                    conn.close()
            except Exception:
                pass

    def select_candidates(self, company_name: str | None = None,
                          limit: int | None = None) -> list[dict]:
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute('''
                SELECT c.id, c.company_name, c.status,
                       c.postcode, c.city, c.street, c.house_no,
                       c.link_token, c.updated_at AS company_updated_at,
                       v.video_url, v.updated_at AS video_updated_at
                FROM companies c
                LEFT JOIN videos v ON v.company_name = c.company_name
                WHERE (%s IS NULL OR c.company_name = %s)
                ORDER BY c.id
                LIMIT %s
            ''', (company_name, company_name, limit))
            rows = cur.fetchall()
        conn.commit()
        return [dict(row) for row in rows]

    def fetch_company(self, company_id: int) -> dict | None:
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute('''
                SELECT c.id, c.company_name, c.status,
                       c.postcode, c.city, c.street, c.house_no,
                       c.link_token, c.updated_at AS company_updated_at,
                       v.video_url, v.updated_at AS video_updated_at
                FROM companies c
                LEFT JOIN videos v ON v.company_name = c.company_name
                WHERE c.id = %s
            ''', (company_id,))
            row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None

    def fill_missing_address(self, company_id: int) -> None:
        """Task 3 writes structured fields to raw_json. Preserve existing CSV values."""
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE companies SET
                    postcode = COALESCE(NULLIF(btrim(postcode), ''), raw_json #>> '{postal_address,postcode}'),
                    city = COALESCE(NULLIF(btrim(city), ''), raw_json #>> '{postal_address,city}'),
                    street = COALESCE(NULLIF(btrim(street), ''), raw_json #>> '{postal_address,street}'),
                    house_no = COALESCE(NULLIF(btrim(house_no), ''), raw_json #>> '{postal_address,house_no}')
                WHERE id = %s AND status = 0
            """, (company_id,))
        conn.commit()

    def load_states(self, company_ids: list[int]) -> dict[int, dict[str, dict]]:
        if not company_ids:
            return {}
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute('''
                SELECT company_id, stage, status, detail, error
                FROM pipeline_state
                WHERE company_id = ANY(%s)
            ''', (list(company_ids),))
            rows = cur.fetchall()
        conn.commit()
        states: dict[int, dict[str, dict]] = {}
        for row in rows:
            item = dict(row)
            detail = item.get('detail')
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except ValueError:
                    detail = {}
            states.setdefault(item['company_id'], {})[item['stage']] = {
                'status': item['status'],
                'detail': detail or {},
                'error': item.get('error'),
            }
        return states

    def reset_stale_running(self, company_ids: list[int]) -> int:
        if not company_ids:
            return 0
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute('''
                UPDATE pipeline_state
                SET status = 'pending', started_at = NULL,
                    finished_at = NULL, error = NULL
                WHERE company_id = ANY(%s) AND status = 'running'
            ''', (list(company_ids),))
            count = cur.rowcount
        conn.commit()
        return count

    def mark_state(self, company_id: int, stage: str, status: str, *,
                   error: str | None = None, detail: Mapping | None = None) -> None:
        if stage not in pl.STAGE_SET:
            raise ValueError(f'unknown stage: {stage!r}')
        if status not in pl.STATE_STATUSES:
            raise ValueError(f'unknown state status: {status!r}')
        conn = self.conn()
        is_running = status == 'running'
        detail_json = json.dumps(dict(detail or {}), ensure_ascii=False, default=str)
        with conn.cursor() as cur:
            cur.execute('''
                INSERT INTO pipeline_state
                    (company_id, stage, status, started_at, finished_at, error, detail)
                VALUES (%s, %s, %s,
                        CASE WHEN %s THEN NOW() ELSE NULL END,
                        CASE WHEN %s THEN NULL ELSE NOW() END,
                        %s, %s::jsonb)
                ON CONFLICT (company_id, stage) DO UPDATE SET
                    status = EXCLUDED.status,
                    started_at = CASE WHEN EXCLUDED.status = 'running' THEN NOW()
                                      ELSE COALESCE(pipeline_state.started_at,
                                                    EXCLUDED.started_at) END,
                    finished_at = CASE WHEN EXCLUDED.status = 'running' THEN NULL
                                       ELSE NOW() END,
                    error = EXCLUDED.error,
                    detail = EXCLUDED.detail
            ''', (company_id, stage, status, is_running, is_running,
                  error, detail_json))
        conn.commit()

    def open_run(self, total: int) -> int:
        conn = self.conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO pipeline_runs (status, total) VALUES ('running', %s) RETURNING id",
                (total,),
            )
            row = cur.fetchone()
        conn.commit()
        return row['id']

    def close_run(self, run_id: int, status: str, summary: Mapping) -> None:
        conn = self.conn()
        summary_json = json.dumps(dict(summary), ensure_ascii=False, default=str)
        with conn.cursor() as cur:
            cur.execute('''
                UPDATE pipeline_runs
                SET finished_at = NOW(), status = %s, summary = %s::jsonb
                WHERE id = %s
            ''', (status, summary_json, run_id))
        conn.commit()


# ---------------------------------------------------------------------------
# Stage adapters: invoke the Task 3/5/6 tools and verify via DB re-read
# ---------------------------------------------------------------------------

def _tail(text: str | None, limit: int = 2000) -> str:
    if not text:
        return ''
    text = text.strip()
    return text[-limit:]


def _run_tool(cmd: list[str], *, env=None) -> dict:
    """Run a child tool; never trust the exit code, but capture diagnostics."""
    try:
        proc = subprocess.run(
            cmd, cwd=BASE_DIR, capture_output=True, text=True, check=True,
            env={**(os.environ if env is None else env), 'PYTHONIOENCODING': 'utf-8'},
            encoding='utf-8', errors='replace',
        )
        return {
            'returncode': proc.returncode,
            'stdout': proc.stdout or '',
            'stderr': proc.stderr or '',
            'error': None,
        }
    except subprocess.CalledProcessError as exc:
        return {
            'returncode': exc.returncode,
            'stdout': exc.stdout or '',
            'stderr': exc.stderr or '',
            'error': f'CalledProcessError({exc.returncode})',
        }
    except Exception as exc:  # OSError, TimeoutExpired, patched failures, ...
        return {
            'returncode': None, 'stdout': '', 'stderr': '',
            'error': f'{type(exc).__name__}: {exc}',
        }


def _tool_failure_detail(tool: Mapping) -> dict:
    detail: dict = {'retryable': False}
    if tool.get('returncode') not in (None, 0):
        detail['returncode'] = tool.get('returncode')
    if tool.get('error'):
        detail['tool_error'] = str(tool['error'])
    if tool.get('stderr'):
        detail['stderr'] = _tail(str(tool['stderr']))
    if tool.get('stdout'):
        detail['stdout'] = _tail(str(tool['stdout']))
    return detail


class EnrichAdapter:
    stage = pl.ENRICH

    def __init__(self, db: Any, python: str = sys.executable, script: str = ENRICH_SCRIPT):
        self.db = db
        self.python = python
        self.script = script

    def build_command(self, company: Mapping) -> list[str]:
        return [self.python, self.script, '--company', str(company['company_name'])]

    def run(self, company: Mapping) -> pl.StageResult:
        tool = _run_tool(self.build_command(company))
        row = self.db.fetch_company(company['id'])
        if row is None:
            detail = _tool_failure_detail(tool)
            return pl.StageResult(
                pl.ENRICH, 'failed', 'company not found after enrich', detail)
        if 'company_updated_at' in row and row['company_updated_at'] == company.get('company_updated_at'):
            return pl.StageResult(pl.ENRICH, 'failed', 'enrich did not update company',
                                  _tool_failure_detail(tool))
        if row.get('status') == 0 and not pl.address_complete(row):
            self.db.fill_missing_address(company['id'])
            row = self.db.fetch_company(company['id'])
        result = pl.evaluate_enrich(row)
        if result.status == 'failed':
            if tool.get('error'):
                result.detail.setdefault('tool_error', str(tool['error']))
            if tool.get('returncode') not in (None, 0):
                result.detail.setdefault('returncode', tool['returncode'])
            if tool.get('stderr'):
                result.detail.setdefault('stderr', _tail(str(tool['stderr'])))
        return result


class RecordAdapter:
    stage = pl.RECORD

    def __init__(self, db: Any, python: str = sys.executable,
                 script: str = RECORD_SCRIPT, output: str | None = None):
        self.db = db
        self.python = python
        self.script = script
        self.output = output

    def build_command(self, company: Mapping) -> list[str]:
        cmd = [self.python, self.script, '--company', str(company['company_name'])]
        if self.output:
            cmd.extend(['--output', self.output])
        return cmd

    def run(self, company: Mapping) -> pl.StageResult:
        before = self.db.fetch_company(company['id'])
        env = None
        if before and pl.is_non_empty(before.get('video_url')):
            # Task 5 skips existing videos. Scope the empty view to this
            # process only and leave the original upload available throughout.
            env = os.environ.copy()
            env['PGOPTIONS'] = (env.get('PGOPTIONS', '') +
                                ' -c search_path=pipeline_record,public').strip()
        tool = _run_tool(self.build_command(company), env=env)
        row = self.db.fetch_company(company['id'])
        if row and pl.is_non_empty(row.get('video_url')) and (
                not before or row['video_url'] != before.get('video_url')
                or row.get('video_updated_at') != before.get('video_updated_at')):
            return pl.StageResult(
                pl.RECORD, 'done', 'video available',
                {'video_url': row['video_url']},
            )
        detail = _tool_failure_detail(tool)
        message = f"no new video after record (exit {tool.get('returncode')})"
        for line in reversed(tool.get('stdout', '').splitlines()):
            if line.startswith('{'):
                try:
                    outcome = json.loads(line)
                except ValueError:
                    continue
                if isinstance(outcome, dict) and outcome.get('error'):
                    message = str(outcome['error'])
                    break
        return pl.StageResult(pl.RECORD, 'failed', message, detail)


class LinkAdapter:
    stage = pl.LINK

    def __init__(self, db: Any, base_url: str | None = None,
                 python: str = sys.executable, script: str = LINKS_SCRIPT,
                 force: bool = False):
        self.db = db
        self.python = python
        self.script = script
        self.force = force
        raw_base = base_url or os.environ.get('VIDEO_BASE_URL') or DEFAULT_BASE_URL
        self.base_url = raw_base.rstrip('/')

    def build_command(self, company: Mapping) -> list[str]:
        cmd = [
            self.python, self.script,
            '--company', str(company['company_name']),
            '--base-url', self.base_url,
        ]
        if self.force:
            cmd.append('--force')
        return cmd

    def run(self, company: Mapping) -> pl.StageResult:
        before = self.db.fetch_company(company['id']) if self.force else None
        tool = _run_tool(self.build_command(company))
        row = self.db.fetch_company(company['id'])
        if row and pl.is_non_empty(row.get('link_token')) and (
                not before or row['link_token'] != before.get('link_token')
                or row.get('company_updated_at') != before.get('company_updated_at')):
            from make_video_links import build_watch_url
            token = row['link_token']
            return pl.StageResult(
                pl.LINK, 'done', 'link ready',
                {'link_token': token,
                 'watch_url': build_watch_url(self.base_url, token)},
            )
        detail = _tool_failure_detail(tool)
        message = tool.get('error') or (
            f"link_token was not written (exit {tool.get('returncode')})")
        return pl.StageResult(pl.LINK, 'failed', message, detail)


# ---------------------------------------------------------------------------
# Orchestration core
# ---------------------------------------------------------------------------

def _default_log(message: str) -> None:
    print(message, flush=True)


def build_plans(
    companies: list[dict],
    states: Mapping[int, Any],
    *,
    stages: Iterable[str] | None = None,
    from_stage: str | None = None,
    force: bool = False,
    force_stage: str | None = None,
) -> dict[int, list[pl.PlannedStage]]:
    plans: dict[int, list[pl.PlannedStage]] = {}
    for company in companies:
        plans[company['id']] = pl.plan_stages(
            company,
            states.get(company['id'], {}),
            stages=stages,
            from_stage=from_stage,
            force=force,
            force_stage=force_stage,
        )
    return plans


def _watch_url(base_url: str, token: str) -> str:
    base = (base_url or DEFAULT_BASE_URL).rstrip('/')
    return f'{base}/watch?id={token}'


def _execute_stage(
    db: Any,
    adapter: Any,
    company: Mapping,
    stage: str,
    *,
    retries: int,
    log: Callable[[str], None],
    sleep_fn: Callable[[float], None],
) -> pl.StageResult:
    """Run one stage with state transitions and retries for transient errors."""
    name = company['company_name']
    company_id = company['id']
    db.mark_state(company_id, stage, 'running')
    attempt = 0
    while True:
        try:
            result = adapter.run(company)
            if not isinstance(result, pl.StageResult):
                result = pl.StageResult(
                    stage, 'failed', 'adapter returned an invalid result',
                    {'retryable': False},
                )
        except Exception as exc:  # isolation: adapter crash is a stage failure
            result = pl.StageResult(
                stage, 'failed', f'{type(exc).__name__}: {exc}',
                {'retryable': False},
            )

        if result.status != 'failed':
            break
        detail = result.detail if isinstance(result.detail, Mapping) else {}
        if not detail.get('retryable') or attempt >= retries:
            break
        attempt += 1
        delay = 2 ** attempt  # 2s, 4s, 8s, ...
        log(f'[{name}] {stage}: retry {attempt}/{retries} in {delay}s — {result.message}')
        sleep_fn(delay)

    if result.status == 'failed':
        db.mark_state(company_id, stage, 'failed',
                      error=result.message or 'failed', detail=result.detail)
    else:
        db.mark_state(company_id, stage, result.status,
                      error=None, detail=result.detail or {})
    return result


def _dry_run_report(
    companies: list[dict],
    plans: Mapping[int, list[pl.PlannedStage]],
    *,
    base_url: str | None = None,
) -> dict:
    summary: dict[str, dict[str, int]] = {
        stage: {'pending': 0, 'done': 0, 'skipped': 0, 'failed': 0, 'blocked': 0}
        for stage in pl.STAGES
    }
    entries = []
    for company in companies:
        stages_report: dict[str, str] = {}
        plan_report = []
        for planned in plans[company['id']]:
            plan_report.append({
                'stage': planned.stage,
                'action': planned.action,
                'reason': planned.reason,
            })
            if planned.action == 'run':
                rendered = 'pending'
            elif planned.reason == 'blocked':
                rendered = 'blocked'
            else:
                rendered = 'skipped'
            stages_report[planned.stage] = rendered
            summary.setdefault(planned.stage, {}).setdefault('pending', 0)
            summary[planned.stage][rendered] = summary[planned.stage].get(rendered, 0) + 1
        entry: dict[str, Any] = {
            'company_name': company['company_name'],
            'stages': stages_report,
            'plan': plan_report,
        }
        if pl.is_non_empty(company.get('video_url')):
            entry['video_url'] = company['video_url']
        if pl.is_non_empty(company.get('link_token')):
            entry['watch_url'] = _watch_url(
                base_url or os.environ.get('VIDEO_BASE_URL') or DEFAULT_BASE_URL,
                company['link_token'],
            )
        entries.append(entry)
    return {
        'run_id': None,
        'status': 'dry-run',
        'total': len(companies),
        'summary': summary,
        'companies': entries,
    }


def execute_pipeline(
    db: Any,
    adapters: Mapping[str, Any],
    *,
    company: str | None = None,
    limit: int | None = None,
    stages: Iterable[str] | None = None,
    from_stage: str | None = None,
    force: bool = False,
    force_stage: str | None = None,
    retries: int = 1,
    stop_on_first: bool = False,
    workers: int = 1,
    dry_run: bool = False,
    base_url: str | None = None,
    log: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Plan and execute the pipeline; returns the report dict."""
    log = log or _default_log
    base = (base_url or os.environ.get('VIDEO_BASE_URL') or DEFAULT_BASE_URL).rstrip('/')

    companies = db.select_candidates(company, limit)
    if not companies:
        log('No matching companies found.')
        if dry_run:
            empty = _dry_run_report([], {}, base_url=base)
            return {'run_id': None, 'status': 'dry-run', 'total': 0,
                    'summary': empty['summary'], 'companies': []}
        run_id = db.open_run(0)
        summary = pl.empty_summary()
        db.close_run(run_id, 'completed', summary)
        return {'run_id': run_id, 'status': 'completed', 'total': 0,
                'summary': summary, 'companies': []}

    company_ids = [c['id'] for c in companies]
    states = db.load_states(company_ids)
    plans = build_plans(
        companies, states,
        stages=stages, from_stage=from_stage,
        force=force, force_stage=force_stage,
    )

    if dry_run:
        # Planning is strictly read-only: no state writes, no subprocesses.
        for c in companies:
            for planned in plans[c['id']]:
                log(f"[{c['company_name']}] {planned.stage}: "
                    f"{planned.action} ({planned.reason or '-'})")
        return _dry_run_report(companies, plans, base_url=base)

    run_id = db.open_run(len(companies))
    db.reset_stale_running(company_ids)

    summary = pl.empty_summary()
    report_companies: list[dict[str, Any]] = []
    aborted = False

    enrich_futures: dict[int, Any] = {}
    any_enrich = any(
        planned.stage == pl.ENRICH and planned.action == 'run'
        for plan in plans.values() for planned in plan
    )
    executor = ThreadPoolExecutor(max_workers=max(1, workers)) if any_enrich and not stop_on_first else None

    def _enrich_job(comp: Mapping) -> pl.StageResult:
        try:
            return _execute_stage(
                db, adapters[pl.ENRICH], comp, pl.ENRICH,
                retries=retries, log=log, sleep_fn=sleep_fn,
            )
        finally:
            closer = getattr(db, 'close_thread_connection', None)
            if closer is not None:
                closer()

    if executor is not None:
        for c in companies:
            for planned in plans[c['id']]:
                if planned.stage == pl.ENRICH and planned.action == 'run':
                    enrich_futures[c['id']] = executor.submit(_enrich_job, c)

    try:
        for c in companies:
            cid = c['id']
            name = c['company_name']
            entry: dict[str, Any] = {'company_name': name, 'stages': {}}
            entry_error: str | None = None
            failed_stage: str | None = None

            for planned in plans[cid]:
                stage = planned.stage

                if failed_stage is not None:
                    db.mark_state(cid, stage, 'skipped', error=None,
                                  detail={'reason': 'blocked'})
                    rendered = 'blocked'
                    entry['stages'][stage] = rendered
                    pl.count_report_status(summary, stage, rendered)
                    log(f'[{name}] {stage}: {rendered} (blocked by {failed_stage})')
                    continue

                if planned.action == 'skip':
                    if planned.reason != 'state':
                        db.mark_state(cid, stage, 'skipped', error=None,
                                      detail={'reason': planned.reason})
                    rendered = 'blocked' if planned.reason == 'blocked' else 'skipped'
                    entry['stages'][stage] = rendered
                    pl.count_report_status(summary, stage, rendered)
                    log(f'[{name}] {stage}: {rendered} ({planned.reason})')
                    continue

                # action == 'run'
                if stage == pl.ENRICH and cid in enrich_futures:
                    try:
                        result = enrich_futures[cid].result()
                    except Exception as exc:
                        result = pl.StageResult(
                            pl.ENRICH, 'failed',
                            f'{type(exc).__name__}: {exc}',
                            {'retryable': False},
                        )
                        db.mark_state(cid, stage, 'failed',
                                      error=result.message, detail=result.detail)
                else:
                    result = _execute_stage(
                        db, adapters[stage], c, stage,
                        retries=retries, log=log, sleep_fn=sleep_fn,
                    )

                rendered = pl.report_status_for_result(result.status, result.detail)
                entry['stages'][stage] = rendered
                pl.count_report_status(summary, stage, rendered)
                log(f'[{name}] {stage}: {rendered} — {result.message}')

                if result.status == 'failed':
                    failed_stage = stage
                    entry_error = result.message or 'failed'
                    if stop_on_first:
                        aborted = True

            snapshot = db.fetch_company(cid)
            if snapshot and force_stage and entry['stages'].get(force_stage) == 'done':
                fields = {pl.ENRICH: pl.ADDRESS_FIELDS,
                          pl.RECORD: ('video_url', 'video_updated_at')}.get(force_stage, ())
                if any(snapshot.get(key) != c.get(key) for key in fields):
                    for dependent in pl.STAGES[pl.STAGES.index(force_stage) + 1:]:
                        if dependent not in entry['stages'] and dependent in states.get(cid, {}):
                            db.mark_state(cid, dependent, 'pending',
                                          detail={'reason': 'upstream_changed'})
            if snapshot is not None:
                if pl.is_non_empty(snapshot.get('video_url')):
                    entry['video_url'] = snapshot['video_url']
                if pl.is_non_empty(snapshot.get('link_token')):
                    entry['watch_url'] = _watch_url(base, snapshot['link_token'])
            if entry_error is not None:
                entry['error'] = entry_error
            report_companies.append(entry)

            if aborted:
                break
    except BaseException:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
            executor = None
        try:
            db.close_run(run_id, 'aborted', summary)
        except Exception:
            pass
        raise
    finally:
        if executor is not None:
            if aborted:
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=True)

    status = 'aborted' if aborted else 'completed'
    db.close_run(run_id, status, summary)

    for stage in pl.STAGES:
        bucket = summary.get(stage, {})
        if any(bucket.values()):
            log(f"Summary {stage}: done={bucket.get('done', 0)} "
                f"skipped={bucket.get('skipped', 0)} failed={bucket.get('failed', 0)} "
                f"blocked={bucket.get('blocked', 0)}")

    return {
        'run_id': run_id,
        'status': status,
        'total': len(companies),
        'summary': summary,
        'companies': report_companies,
    }


def print_summary(report: Mapping, report_path: str | Path | None = None) -> None:
    print(f"Pipeline status: {report.get('status')} "
          f"(run_id={report.get('run_id')}, total={report.get('total')})")
    for stage, bucket in (report.get('summary') or {}).items():
        print(f"  {stage}: " + ', '.join(f'{k}={v}' for k, v in bucket.items()))
    if report_path is not None:
        print(f'Report written to {report_path}')


def main(argv: list[str] | None = None) -> int:
    load_env_file(argv)
    args = parse_args(argv)
    db = PostgresDB()
    base_url = (os.environ.get('VIDEO_BASE_URL') or DEFAULT_BASE_URL).rstrip('/')
    link_force = bool(args.force or args.force_stage == pl.LINK)

    safe_report = Path(args.output).stem.replace(' ', '_') or 'pipeline'
    capture_output = os.path.join(
        tempfile.gettempdir(),
        f'{safe_report}_capture_results.json',
    )
    adapters = {
        pl.ENRICH: EnrichAdapter(db),
        pl.RECORD: RecordAdapter(db, output=capture_output),
        pl.LINK: LinkAdapter(db, base_url=base_url, force=link_force),
    }

    try:
        report = execute_pipeline(
            db, adapters,
            company=args.company,
            limit=args.limit,
            stages=args.stages,
            from_stage=args.from_stage,
            force=args.force,
            force_stage=args.force_stage,
            retries=args.retries,
            stop_on_first=args.stop_on_first,
            workers=args.workers,
            dry_run=args.dry_run,
            base_url=base_url,
        )
    except KeyboardInterrupt:
        print('Interrupted — re-run the command to resume from pipeline_state.',
              file=sys.stderr)
        return 130
    except Exception as exc:
        print(f'Pipeline error: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    finally:
        close_all = getattr(db, 'close_all', None)
        if close_all is not None:
            close_all()

    output_path = Path(args.output)
    try:
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    except Exception as exc:
        print(f'Warning: could not write report {output_path}: {exc}', file=sys.stderr)

    print_summary(report, output_path)
    if report.get('status') == 'aborted':
        return 1
    failed = any(bucket.get('failed', 0) > 0
                 for bucket in (report.get('summary') or {}).values())
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
