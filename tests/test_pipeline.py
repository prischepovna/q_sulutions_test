import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pipeline as pl
import run_pipeline as rp


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def make_row(company_id, name, **overrides):
    row = {
        'id': company_id,
        'company_name': name,
        'status': None,
        'postcode': None,
        'city': None,
        'street': None,
        'house_no': None,
        'link_token': None,
        'video_url': None,
    }
    row.update(overrides)
    return row


def complete_row(company_id, name, **overrides):
    base = dict(
        status=0,
        postcode='48153',
        city='Münster',
        street='Ludgeriplatz',
        house_no='2',
    )
    base.update(overrides)
    return make_row(company_id, name, **base)


class FakePipelineDB:
    """In-memory DB implementing the PostgresDB method surface."""

    def __init__(self, companies=None, states=None):
        self.lock = threading.RLock()
        self.companies = {c['id']: dict(c) for c in (companies or [])}
        self.states = {}
        for (cid, stage), value in (states or {}).items():
            if isinstance(value, str):
                value = {'status': value, 'detail': {}, 'error': None}
            self.states[(cid, stage)] = {
                'status': value.get('status'),
                'detail': dict(value.get('detail') or {}),
                'error': value.get('error'),
            }
        self.runs = []
        self.writes = []
        self.state_history = []
        self._next_run_id = 1

    # -- helpers used by test handlers (simulate external tools writing DB)
    def update_company(self, company_id, **fields):
        with self.lock:
            self.companies[company_id].update(fields)

    # -- PostgresDB surface
    def select_candidates(self, company_name=None, limit=None):
        rows = [dict(c) for c in sorted(self.companies.values(), key=lambda r: r['id'])]
        if company_name is not None:
            rows = [r for r in rows if r['company_name'] == company_name]
        if limit is not None:
            rows = rows[:limit]
        return rows

    def fetch_company(self, company_id):
        with self.lock:
            row = self.companies.get(company_id)
            return dict(row) if row else None

    def load_states(self, company_ids):
        with self.lock:
            result = {}
            for (cid, stage), value in self.states.items():
                if cid in company_ids:
                    result.setdefault(cid, {})[stage] = {
                        'status': value['status'],
                        'detail': dict(value['detail']),
                        'error': value['error'],
                    }
            return result

    def reset_stale_running(self, company_ids):
        with self.lock:
            count = 0
            for (cid, stage), value in self.states.items():
                if cid in company_ids and value['status'] == 'running':
                    value['status'] = 'pending'
                    value['error'] = None
                    count += 1
            self.writes.append(('reset_stale_running', list(company_ids), count))
            return count

    def mark_state(self, company_id, stage, status, *, error=None, detail=None):
        with self.lock:
            self.writes.append(('mark_state', company_id, stage, status, error, dict(detail or {})))
            self.state_history.append((company_id, stage, status, error, dict(detail or {})))
            self.states[(company_id, stage)] = {
                'status': status,
                'detail': dict(detail or {}),
                'error': error,
            }

    def open_run(self, total):
        with self.lock:
            run_id = self._next_run_id
            self._next_run_id += 1
            self.runs.append({'id': run_id, 'total': total, 'status': 'running', 'summary': None})
            self.writes.append(('open_run', run_id, total))
            return run_id

    def close_run(self, run_id, status, summary):
        with self.lock:
            self.writes.append(('close_run', run_id, status, dict(summary)))
            for run in self.runs:
                if run['id'] == run_id:
                    run['status'] = status
                    run['summary'] = dict(summary)

    def close_thread_connection(self):
        pass


class FakeAdapter:
    def __init__(self, stage, handler=None):
        self.stage = stage
        self.calls = []
        self.handler = handler
        self.lock = threading.Lock()

    def run(self, company):
        with self.lock:
            self.calls.append(company['company_name'])
        if self.handler is None:
            return pl.StageResult(self.stage, 'done', f'{self.stage} done')
        return self.handler(company)


def make_success_adapters(db, order=None):
    order = order if order is not None else []
    lock = threading.Lock()

    def note(company, stage):
        with lock:
            order.append((company['company_name'], stage))

    def enrich(company):
        note(company, 'enrich')
        db.update_company(
            company['id'], status=0, postcode='10115', city='Berlin',
            street='Musterstrasse', house_no='1',
        )
        return pl.StageResult('enrich', 'done', 'address complete')

    def record(company):
        note(company, 'record')
        assert db.companies[company['id']]['status'] == 0
        db.update_company(
            company['id'],
            video_url=f"http://localhost:8000/media/{company['company_name'].replace(' ', '_')}.webm",
        )
        return pl.StageResult('record', 'done', 'video available')

    def link(company):
        note(company, 'link')
        assert pl.is_non_empty(db.companies[company['id']]['video_url'])
        db.update_company(company['id'], link_token=f'{company["id"]:064x}')
        return pl.StageResult('link', 'done', 'link ready')

    return {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich),
        pl.RECORD: FakeAdapter(pl.RECORD, record),
        pl.LINK: FakeAdapter(pl.LINK, link),
    }


# ---------------------------------------------------------------------------
# 1. Gate predicates
# ---------------------------------------------------------------------------

def test_address_complete_requires_all_four_non_blank_fields():
    assert pl.address_complete(complete_row(1, 'A')) is True
    assert pl.address_complete(make_row(1, 'A', status=0, postcode='1', city='B',
                                        street='C', house_no='4')) is True
    for field in ('postcode', 'city', 'street', 'house_no'):
        row = complete_row(1, 'A')
        row[field] = None
        assert pl.address_complete(row) is False
        row[field] = '   '
        assert pl.address_complete(row) is False
    assert pl.address_complete(make_row(1, 'A')) is False


def test_enrich_gate():
    assert pl.enrich_due(complete_row(1, 'A')) is False
    assert pl.enrich_due(make_row(1, 'A', status=0)) is True
    assert pl.enrich_due(make_row(1, 'A', status=1, postcode='1', city='B',
                                  street='C', house_no='4')) is True
    assert pl.enrich_due(make_row(1, 'A', status=None)) is True


def test_record_gate():
    assert pl.record_due(make_row(1, 'A')) is True
    assert pl.record_due(make_row(1, 'A', video_url='')) is True
    assert pl.record_due(make_row(1, 'A', video_url='  ')) is True
    assert pl.record_due(make_row(1, 'A', video_url='http://x/media/a.webm')) is False


def test_link_gate():
    assert pl.link_due(make_row(1, 'A', video_url='http://x/a.webm')) is True
    assert pl.link_due(make_row(1, 'A', video_url='http://x/a.webm',
                                link_token='t' * 64)) is False
    assert pl.link_due(make_row(1, 'A')) is False
    assert pl.link_due(make_row(1, 'A', link_token='t' * 64)) is False


def test_is_due_dispatch_and_retryable_classification():
    row = complete_row(1, 'A')
    assert pl.is_due(pl.ENRICH, row) is False
    assert pl.is_due(pl.RECORD, row) is True
    assert pl.is_due(pl.LINK, row) is False
    with pytest.raises(ValueError):
        pl.is_due('unknown', row)

    assert pl.is_retryable_status(4) is True
    for status in (0, 1, 2, 3, 5, None):
        assert pl.is_retryable_status(status) is False


def test_evaluate_enrich_maps_status_to_retryability():
    done = pl.evaluate_enrich(complete_row(1, 'A'))
    assert (done.stage, done.status) == ('enrich', 'done')

    status4 = pl.evaluate_enrich(make_row(1, 'A', status=4))
    assert status4.status == 'failed'
    assert status4.message == 'transport/API error'
    assert status4.detail['retryable'] is True

    for status in (1, 2, 3, 5, None):
        res = pl.evaluate_enrich(make_row(1, 'A', status=status))
        assert res.status == 'failed'
        assert res.detail['retryable'] is False
        assert res.message == f'status={status}'


# ---------------------------------------------------------------------------
# 2. Pure planner (plan_stages)
# ---------------------------------------------------------------------------

def actions(plan):
    return [(p.stage, p.action, p.reason) for p in plan]


def test_plan_raw_company_runs_all_three_in_order():
    plan = pl.plan_stages(make_row(1, 'Raw GmbH'))
    assert actions(plan) == [
        ('enrich', 'run', ''),
        ('record', 'run', ''),
        ('link', 'run', ''),
    ]


def test_plan_complete_address_no_video_runs_record_and_link():
    plan = pl.plan_stages(complete_row(1, 'A'))
    assert actions(plan) == [
        ('enrich', 'skip', 'gate'),
        ('record', 'run', ''),
        ('link', 'run', ''),
    ]


def test_plan_company_with_video_and_token_is_skipped():
    row = complete_row(1, 'Done', video_url='http://x/v.webm', link_token='t' * 64)
    plan = pl.plan_stages(row)
    assert actions(plan) == [
        ('enrich', 'skip', 'gate'),
        ('record', 'skip', 'gate'),
        ('link', 'skip', 'gate'),
    ]


def test_plan_video_without_token_runs_only_link():
    row = complete_row(1, 'Linked?', video_url='http://x/v.webm')
    plan = pl.plan_stages(row)
    assert actions(plan) == [
        ('enrich', 'skip', 'gate'),
        ('record', 'skip', 'gate'),
        ('link', 'run', ''),
    ]


def test_plan_status_5_no_website_skips_with_note_and_blocks_link():
    plan = pl.plan_stages(make_row(1, 'NoSite', status=5))
    assert actions(plan) == [
        ('enrich', 'skip', 'no_website'),
        ('record', 'skip', 'no_website'),
        ('link', 'skip', 'blocked'),
    ]


def test_plan_state_terminal_skips_but_failed_and_blocked_retry():
    row = complete_row(1, 'A')
    states = {
        'enrich': 'done',
        'record': {'status': 'failed', 'detail': {'retryable': True}},
        'link': {'status': 'skipped', 'detail': {'reason': 'blocked'}},
    }
    plan = pl.plan_stages(row, states)
    assert actions(plan) == [
        ('enrich', 'skip', 'state'),
        ('record', 'run', ''),
        ('link', 'run', ''),
    ]


def test_plan_ordinary_skipped_state_is_terminal():
    row = complete_row(1, 'A')
    states = {'enrich': {'status': 'skipped', 'detail': {'reason': 'gate'}}}
    plan = pl.plan_stages(row, states)
    assert actions(plan)[0] == ('enrich', 'skip', 'state')


def test_plan_from_stage_and_stages_filter():
    row = complete_row(1, 'A', video_url='http://x/v.webm')
    plan = pl.plan_stages(row, from_stage='record')
    assert [p.stage for p in plan] == ['record', 'link']

    plan = pl.plan_stages(row, stages=['link'])
    assert actions(plan) == [('link', 'run', '')]

    plan = pl.plan_stages(make_row(1, 'Raw'), stages=['link', 'enrich'])
    assert [p.stage for p in plan] == ['enrich', 'link']

    with pytest.raises(ValueError):
        pl.plan_stages(row, stages=['bogus'])
    with pytest.raises(ValueError):
        pl.plan_stages(row, from_stage='bogus')


def test_plan_force_and_force_stage():
    row = complete_row(1, 'Done', video_url='http://x/v.webm', link_token='t' * 64)
    states = {stage: 'done' for stage in pl.STAGES}

    forced_all = pl.plan_stages(row, states, force=True)
    assert actions(forced_all) == [(s, 'run', '') for s in pl.STAGES]

    only_record = pl.plan_stages(row, states, force_stage='record')
    assert actions(only_record) == [('record', 'run', '')]

    # force-stage record on a satisfied video+link row runs only record
    satisfied_no_state = complete_row(
        1, 'A', video_url='http://x/v.webm', link_token='t' * 64)
    only_record_no_state = pl.plan_stages(satisfied_no_state, force_stage='record')
    assert actions(only_record_no_state) == [('record', 'run', '')]


def test_force_still_cannot_enrich_no_website_company():
    plan = pl.plan_stages(make_row(1, 'NoSite', status=5), force=True)
    assert actions(plan) == [
        ('enrich', 'skip', 'no_website'),
        ('record', 'skip', 'no_website'),
        ('link', 'skip', 'blocked'),
    ]


def test_normalize_state_accepts_iterable_rows_and_json_strings():
    rows = [
        {'stage': 'enrich', 'status': 'skipped', 'detail': '{"reason": "blocked"}'},
        {'stage': 'record', 'status': 'done', 'detail': None},
        ('link', 'failed', {'retryable': True}),
    ]
    normalized = pl.normalize_state(rows)
    assert normalized['enrich']['detail'] == {'reason': 'blocked'}
    assert pl.is_terminal_state('skipped', normalized['enrich']['detail']) is False
    assert normalized['record']['status'] == 'done'
    assert normalized['link']['detail'] == {'retryable': True}


# ---------------------------------------------------------------------------
# 3. Orchestrator: dry-run, order, state persistence, report
# ---------------------------------------------------------------------------

def test_dry_run_has_no_side_effects_and_prints_plan():
    db = FakePipelineDB([
        make_row(1, 'Raw GmbH'),
        complete_row(2, 'Ready GmbH'),
        complete_row(3, 'Done GmbH', video_url='http://x/v.webm', link_token='t' * 64),
    ])
    adapters = {
        stage: FakeAdapter(stage, handler=lambda c: (_ for _ in ()).throw(
            AssertionError('adapter must not run in dry-run')))
        for stage in pl.STAGES
    }
    lines = []
    report = rp.execute_pipeline(
        db, adapters, dry_run=True, base_url='http://localhost:8000',
        log=lines.append,
    )

    assert report['status'] == 'dry-run'
    assert report['run_id'] is None
    assert report['total'] == 3
    assert db.writes == []
    assert db.runs == []
    assert all(adapter.calls == [] for adapter in adapters.values())

    assert report['companies'][0]['plan'] == [
        {'stage': 'enrich', 'action': 'run', 'reason': ''},
        {'stage': 'record', 'action': 'run', 'reason': ''},
        {'stage': 'link', 'action': 'run', 'reason': ''},
    ]
    rendered = '\n'.join(lines)
    assert '[Raw GmbH] enrich: run' in rendered
    assert '[Ready GmbH] enrich: skip (gate)' in rendered
    assert '[Done GmbH] link: skip (gate)' in rendered


def test_raw_company_runs_enrich_record_link_and_persists_state():
    db = FakePipelineDB([make_row(1, 'ACME GmbH')])
    order = []
    adapters = make_success_adapters(db, order)

    report = rp.execute_pipeline(
        db, adapters, workers=1, base_url='http://localhost:8000',
        log=lambda _msg: None,
    )

    assert order == [('ACME GmbH', 'enrich'), ('ACME GmbH', 'record'), ('ACME GmbH', 'link')]
    assert report['status'] == 'completed'
    assert report['run_id'] == 1
    assert report['summary'] == {
        'enrich': {'done': 1, 'skipped': 0, 'failed': 0, 'blocked': 0},
        'record': {'done': 1, 'skipped': 0, 'failed': 0, 'blocked': 0},
        'link': {'done': 1, 'skipped': 0, 'failed': 0, 'blocked': 0},
    }
    entry = report['companies'][0]
    assert entry['stages'] == {'enrich': 'done', 'record': 'done', 'link': 'done'}
    assert entry['video_url'].endswith('/media/ACME_GmbH.webm')
    assert entry['watch_url'] == f'http://localhost:8000/watch?id={1:064x}'
    for stage in pl.STAGES:
        assert db.states[(1, stage)]['status'] == 'done'
        assert db.states[(1, stage)]['error'] is None
    # running -> done transitions are recorded for every stage
    for stage in pl.STAGES:
        statuses = [h[2] for h in db.state_history if h[1] == stage]
        assert statuses == ['running', 'done']
    assert db.runs[0]['status'] == 'completed'
    assert db.runs[0]['summary'] == report['summary']


def test_complete_address_skips_enrich_and_runs_record_link():
    db = FakePipelineDB([complete_row(1, 'Ready GmbH')])
    order = []
    adapters = make_success_adapters(db, order)

    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)

    assert adapters[pl.ENRICH].calls == []
    assert order == [('Ready GmbH', 'record'), ('Ready GmbH', 'link')]
    entry = report['companies'][0]
    assert entry['stages'] == {'enrich': 'skipped', 'record': 'done', 'link': 'done'}
    assert db.states[(1, 'enrich')]['status'] == 'skipped'
    assert db.states[(1, 'enrich')]['detail'] == {'reason': 'gate'}
    assert report['summary']['enrich']['skipped'] == 1


def test_already_satisfied_company_is_not_executed():
    db = FakePipelineDB([
        complete_row(1, 'Done GmbH', video_url='http://x/v.webm', link_token='t' * 64),
    ])
    adapters = {
        stage: FakeAdapter(stage, handler=lambda c: (_ for _ in ()).throw(
            AssertionError('no stage must run')))
        for stage in pl.STAGES
    }
    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)

    assert all(adapter.calls == [] for adapter in adapters.values())
    assert report['companies'][0]['stages'] == {
        'enrich': 'skipped', 'record': 'skipped', 'link': 'skipped',
    }
    assert report['companies'][0]['watch_url'].endswith('id=' + 't' * 64)


def test_failure_isolation_and_downstream_blocked_not_failed():
    db = FakePipelineDB([
        make_row(1, 'Broken GmbH'),
        complete_row(2, 'Good GmbH'),
    ])

    def enrich_fail(company):
        db.update_company(company['id'], status=4)
        return pl.StageResult('enrich', 'failed', 'transport/API error',
                              {'retryable': True})

    def record(company):
        db.update_company(company['id'], video_url='http://x/g.webm')
        return pl.StageResult('record', 'done', 'video available')

    def link(company):
        db.update_company(company['id'], link_token='a' * 64)
        return pl.StageResult('link', 'done', 'link ready')

    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich_fail),
        pl.RECORD: FakeAdapter(pl.RECORD, record),
        pl.LINK: FakeAdapter(pl.LINK, link),
    }
    report = rp.execute_pipeline(db, adapters, retries=0, log=lambda _msg: None)

    assert report['status'] == 'completed'
    assert adapters[pl.RECORD].calls == ['Good GmbH']
    assert adapters[pl.LINK].calls == ['Good GmbH']

    broken, good = report['companies']
    assert broken['stages'] == {'enrich': 'failed', 'record': 'blocked', 'link': 'blocked'}
    assert broken['error'] == 'transport/API error'
    assert 'video_url' not in broken and 'watch_url' not in broken
    assert good['stages'] == {'enrich': 'skipped', 'record': 'done', 'link': 'done'}

    assert report['summary'] == {
        'enrich': {'done': 0, 'skipped': 1, 'failed': 1, 'blocked': 0},
        'record': {'done': 1, 'skipped': 0, 'failed': 0, 'blocked': 1},
        'link': {'done': 1, 'skipped': 0, 'failed': 0, 'blocked': 1},
    }
    assert db.states[(1, 'enrich')]['status'] == 'failed'
    assert db.states[(1, 'record')]['status'] == 'skipped'
    assert db.states[(1, 'record')]['detail'] == {'reason': 'blocked'}
    assert db.states[(1, 'link')]['detail'] == {'reason': 'blocked'}


def test_no_website_company_reports_link_as_blocked_not_skipped():
    db = FakePipelineDB([make_row(1, 'NoSite', status=5)])
    adapters = {
        stage: FakeAdapter(stage, handler=lambda c: (_ for _ in ()).throw(
            AssertionError('no stage must run')))
        for stage in pl.STAGES
    }
    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)

    entry = report['companies'][0]
    assert entry['stages'] == {
        'enrich': 'skipped', 'record': 'skipped', 'link': 'blocked',
    }
    assert report['summary']['link']['blocked'] == 1
    assert report['summary']['link']['skipped'] == 0
    assert db.states[(1, 'link')]['status'] == 'skipped'
    assert db.states[(1, 'link')]['detail'] == {'reason': 'blocked'}


def test_stop_on_first_aborts_batch():
    db = FakePipelineDB([make_row(1, 'First'), make_row(2, 'Second')])

    def enrich_fail(company):
        db.update_company(company['id'], status=1)
        return pl.StageResult('enrich', 'failed', 'status=1', {'retryable': False})

    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich_fail),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    report = rp.execute_pipeline(
        db, adapters, stop_on_first=True, log=lambda _msg: None,
    )

    assert report['status'] == 'aborted'
    assert db.runs[0]['status'] == 'aborted'
    assert adapters[pl.ENRICH].calls == ['First']
    assert [c['company_name'] for c in report['companies']] == ['First']
    assert report['companies'][0]['stages'] == {
        'enrich': 'failed', 'record': 'blocked', 'link': 'blocked'}
    for stage in ('record', 'link'):
        assert db.states[(1, stage)]['detail'] == {'reason': 'blocked'}
        assert report['summary'][stage]['blocked'] == 1
    assert not any(cid == 2 for cid, stage in db.states)


def test_keyboard_interrupt_marks_run_aborted_and_propagates():
    db = FakePipelineDB([make_row(1, 'A')])

    def explode(company):
        raise KeyboardInterrupt()

    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, explode),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    with pytest.raises(KeyboardInterrupt):
        rp.execute_pipeline(db, adapters, log=lambda _msg: None)
    assert db.runs[0]['status'] == 'aborted'


# ---------------------------------------------------------------------------
# 4. Retries
# ---------------------------------------------------------------------------

def test_retryable_failure_is_retried_with_exponential_backoff():
    db = FakePipelineDB([make_row(1, 'Flaky')])
    attempts = []

    def enrich(company):
        attempts.append(1)
        if len(attempts) < 3:
            return pl.StageResult('enrich', 'failed', 'transport/API error',
                                  {'retryable': True})
        db.update_company(company['id'], status=0, postcode='1', city='B',
                          street='C', house_no='2')
        return pl.StageResult('enrich', 'done', 'address complete')

    sleeps = []
    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    report = rp.execute_pipeline(
        db, adapters, stages=['enrich'], retries=2,
        log=lambda _msg: None, sleep_fn=sleeps.append,
    )
    assert len(attempts) == 3
    assert sleeps == [2, 4]
    assert report['companies'][0]['stages']['enrich'] == 'done'
    assert db.states[(1, 'enrich')]['status'] == 'done'


def test_permanent_failure_is_not_retried():
    db = FakePipelineDB([make_row(1, 'NoImpressum')])

    def enrich(company):
        db.update_company(company['id'], status=1)
        return pl.StageResult('enrich', 'failed', 'status=1', {'retryable': False})

    sleeps = []
    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    rp.execute_pipeline(
        db, adapters, stages=['enrich'], retries=5,
        log=lambda _msg: None, sleep_fn=sleeps.append,
    )
    assert len(adapters[pl.ENRICH].calls) == 1
    assert sleeps == []


def test_retryable_failure_exhausts_retries_and_stays_failed():
    db = FakePipelineDB([make_row(1, 'Flaky')])

    def enrich(company):
        db.update_company(company['id'], status=4)
        return pl.StageResult('enrich', 'failed', 'transport/API error',
                              {'retryable': True})

    sleeps = []
    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, enrich),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    report = rp.execute_pipeline(
        db, adapters, retries=1, log=lambda _msg: None,
        sleep_fn=sleeps.append,
    )
    assert len(adapters[pl.ENRICH].calls) == 2
    assert sleeps == [2]
    assert report['companies'][0]['stages']['enrich'] == 'failed'
    assert db.states[(1, 'enrich')]['status'] == 'failed'


def test_adapter_exception_is_converted_to_failed_not_crash():
    db = FakePipelineDB([make_row(1, 'Crashy')])

    def explode(company):
        raise RuntimeError('boom')

    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, explode),
        pl.RECORD: FakeAdapter(pl.RECORD),
        pl.LINK: FakeAdapter(pl.LINK),
    }
    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)
    broken = report['companies'][0]
    assert broken['stages']['enrich'] == 'failed'
    assert 'boom' in broken['error']
    assert broken['stages']['record'] == 'blocked'
    assert broken['stages']['link'] == 'blocked'


# ---------------------------------------------------------------------------
# 5. Resume logic
# ---------------------------------------------------------------------------

def test_resume_skips_finished_stages_and_retries_failed():
    db = FakePipelineDB(
        [complete_row(1, 'Resume GmbH')],
        states={
            (1, 'enrich'): {'status': 'done'},
            (1, 'record'): {'status': 'failed', 'detail': {'retryable': True}},
            (1, 'link'): {'status': 'skipped', 'detail': {'reason': 'blocked'}},
        },
    )
    order = []
    adapters = make_success_adapters(db, order)
    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)

    assert adapters[pl.ENRICH].calls == []
    assert order == [('Resume GmbH', 'record'), ('Resume GmbH', 'link')]
    assert report['companies'][0]['stages'] == {
        'enrich': 'skipped', 'record': 'done', 'link': 'done',
    }
    assert report['summary']['enrich']['skipped'] == 1

    # Second invocation: everything is terminal, nothing runs again.
    order.clear()
    second = rp.execute_pipeline(db, adapters, log=lambda _msg: None)
    assert order == []
    assert second['companies'][0]['stages'] == {
        'enrich': 'skipped', 'record': 'skipped', 'link': 'skipped',
    }
    assert second['summary']['record']['done'] == 0
    assert all(db.states[(1, stage)]['status'] == 'done' for stage in pl.STAGES)


def test_stale_running_state_is_reset_and_rerun():
    db = FakePipelineDB(
        [make_row(1, 'Crashed')],
        states={(1, 'enrich'): {'status': 'running'}},
    )
    adapters = make_success_adapters(db)
    report = rp.execute_pipeline(db, adapters, log=lambda _msg: None)
    assert adapters[pl.ENRICH].calls == ['Crashed']
    assert ('reset_stale_running', [1], 1) in db.writes
    assert report['companies'][0]['stages'] == {
        'enrich': 'done', 'record': 'done', 'link': 'done',
    }


# ---------------------------------------------------------------------------
# 6. Parallel enrich, serial record/link
# ---------------------------------------------------------------------------

def test_workers_parallelize_only_enrich_and_keep_record_serial():
    rows = [make_row(i, f'C{i}') for i in range(1, 5)]
    db = FakePipelineDB(rows)
    lock = threading.Lock()
    active = {'enrich': 0, 'record': 0, 'link': 0}
    max_active = {'enrich': 0, 'record': 0, 'link': 0}
    order = []

    def track(stage, fn):
        def handler(company):
            with lock:
                active[stage] += 1
                max_active[stage] = max(max_active[stage], active[stage])
                order.append((company['company_name'], stage))
            try:
                if stage == 'enrich':
                    time.sleep(0.15)
                return fn(company)
            finally:
                with lock:
                    active[stage] -= 1
        return handler

    def enrich(company):
        db.update_company(company['id'], status=0, postcode='1', city='B',
                          street='C', house_no='2')
        return pl.StageResult('enrich', 'done', 'address complete')

    def record(company):
        with lock:
            name = company['company_name']
            assert order.index((name, 'enrich')) < order.index((name, 'record'))
        db.update_company(company['id'], video_url=f'http://x/{company["id"]}.webm')
        return pl.StageResult('record', 'done', 'video available')

    def link(company):
        db.update_company(company['id'], link_token=f'{company["id"]:064x}')
        return pl.StageResult('link', 'done', 'link ready')

    adapters = {
        pl.ENRICH: FakeAdapter(pl.ENRICH, track('enrich', enrich)),
        pl.RECORD: FakeAdapter(pl.RECORD, track('record', record)),
        pl.LINK: FakeAdapter(pl.LINK, track('link', link)),
    }
    report = rp.execute_pipeline(
        db, adapters, workers=2, log=lambda _msg: None,
    )
    assert report['status'] == 'completed', report
    assert all(c['stages'] == {'enrich': 'done', 'record': 'done', 'link': 'done'}
               for c in report['companies']), report['companies']
    assert max_active['enrich'] == 2
    assert max_active['record'] == 1
    assert max_active['link'] == 1
    # Within every company enrich precedes record precedes link.
    for cid in range(1, 5):
        name = f'C{cid}'
        stages_for_company = [stage for company, stage in order if company == name]
        assert stages_for_company == ['enrich', 'record', 'link']
    assert adapters[pl.RECORD].calls == [f'C{i}' for i in range(1, 5)]
    assert adapters[pl.LINK].calls == [f'C{i}' for i in range(1, 5)]


# ---------------------------------------------------------------------------
# 7. Stage adapters: invoke tools via --company and verify via DB re-read
# ---------------------------------------------------------------------------

class _Completed:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_enrich_adapter_verifies_db_and_maps_status(monkeypatch):
    db = FakePipelineDB([complete_row(1, 'ACME GmbH')])
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return _Completed(0)

    monkeypatch.setattr(rp.subprocess, 'run', fake_run)
    adapter = rp.EnrichAdapter(db)
    company = db.companies[1]
    result = adapter.run(company)
    assert result.status == 'done'
    cmd, kwargs = calls[0]
    assert cmd[0] == sys.executable
    assert any(part.endswith('enrich_companies.py') for part in cmd)
    assert cmd[-2:] == ['--company', 'ACME GmbH']
    assert kwargs.get('check') is True

    # Exit code 0 is not enough: the re-read row still fails -> failed.
    db2 = FakePipelineDB([make_row(2, 'Broken')], states=None)
    db2.update_company(2, status=1)
    adapter2 = rp.EnrichAdapter(db2)
    calls.clear()
    result2 = adapter2.run(db2.companies[2])
    assert result2.status == 'failed'
    assert result2.message == 'status=1'
    assert result2.detail['retryable'] is False

    # Non-zero child exit is caught and still classified from the DB row.
    def fake_run_fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(2, cmd, stderr='child crashed')

    monkeypatch.setattr(rp.subprocess, 'run', fake_run_fail)
    db3 = FakePipelineDB([make_row(3, 'Die')])
    db3.update_company(3, status=4)
    result3 = rp.EnrichAdapter(db3).run(db3.companies[3])
    assert result3.status == 'failed'
    assert result3.detail['retryable'] is True
    assert result3.detail['returncode'] == 2
    assert 'child crashed' in result3.detail['stderr']


def test_record_adapter_verifies_video_row(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Completed(0)

    monkeypatch.setattr(rp.subprocess, 'run', fake_run)
    db = FakePipelineDB([complete_row(1, 'ACME GmbH')])
    adapter = rp.RecordAdapter(db)
    company = db.companies[1]
    failed = adapter.run(company)  # subprocess returned 0 but DB has no video
    assert failed.status == 'failed'
    assert failed.detail['retryable'] is False
    assert any(part.endswith('capture_address_video.py') for part in calls[0])
    assert '--company' in calls[0]
    assert calls[0][calls[0].index('--company') + 1] == 'ACME GmbH'

    # Optional --output plumbing keeps the tracked Task 5 sample JSON
    # (address_video_results.json) untouched by pipeline runs.
    adapter_with_output = rp.RecordAdapter(db, output='/tmp/pipeline_capture.json')
    cmd = adapter_with_output.build_command(company)
    assert cmd[-2:] == ['--output', '/tmp/pipeline_capture.json']

    def upload(cmd, **kwargs):
        db.update_company(1, video_url='http://localhost:8000/media/ACME_GmbH.webm')
        return _Completed()
    monkeypatch.setattr(rp.subprocess, 'run', upload)
    done = adapter.run(company)
    assert done.status == 'done'
    assert done.detail['video_url'].endswith('ACME_GmbH.webm')


def test_link_adapter_verifies_token_and_passes_base_url_and_force(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Completed(0)

    monkeypatch.setattr(rp.subprocess, 'run', fake_run)
    db = FakePipelineDB([complete_row(1, 'ACME GmbH')])
    db.update_company(1, video_url='http://x/v.webm')
    company = db.companies[1]

    adapter = rp.LinkAdapter(db, base_url='http://localhost:8000/')
    failed = adapter.run(company)
    assert failed.status == 'failed'
    cmd = calls[0]
    assert any(part.endswith('make_video_links.py') for part in cmd)
    assert cmd[-4:] == ['--company', 'ACME GmbH', '--base-url', 'http://localhost:8000']
    assert '--force' not in cmd

    db.update_company(1, link_token='f' * 64)
    done = adapter.run(company)
    assert done.status == 'done'
    assert done.detail['watch_url'] == f'http://localhost:8000/watch?id={"f" * 64}'

    forced = rp.LinkAdapter(db, base_url='http://localhost:8000', force=True)
    forced.run(company)
    assert calls[-1][-1] == '--force'


# ---------------------------------------------------------------------------
# 8. CLI / env / report file
# ---------------------------------------------------------------------------

def test_parse_args_flags_and_env_defaults(monkeypatch):
    env = {
        'PIPELINE_WORKERS': '3',
        'PIPELINE_RETRIES': '2',
        'PIPELINE_OUTPUT': 'custom-report.json',
    }
    args = rp.parse_args([], env=env)
    assert args.workers == 3
    assert args.retries == 2
    assert args.output == 'custom-report.json'
    assert args.dry_run is False
    assert args.force is False
    assert args.force_stage is None

    args = rp.parse_args([
        '--company', 'ACME GmbH', '--limit', '5',
        '--stages', 'record,enrich', '--from-stage', 'enrich',
        '--force', '--force-stage', 'record', '--retries', '0',
        '--stop-on-first', '--workers', '2', '--dry-run',
        '--output', 'out.json',
    ], env={})
    assert args.company == 'ACME GmbH'
    assert args.limit == 5
    assert args.stages == ['record', 'enrich']
    assert args.from_stage == 'enrich'
    assert args.force is True
    assert args.force_stage == 'record'
    assert args.retries == 0
    assert args.stop_on_first is True
    assert args.workers == 2
    assert args.dry_run is True
    assert args.output == 'out.json'

    with pytest.raises(SystemExit):
        rp.parse_args(['--stages', 'bogus'], env={})
    with pytest.raises(SystemExit):
        rp.parse_args(['--workers', '0'], env={})
    with pytest.raises(SystemExit):
        rp.parse_args(['--retries', '-1'], env={})
    with pytest.raises(SystemExit):
        rp.parse_args(['--from-stage', 'bogus'], env={})


def test_load_env_file_preparse_does_not_override_real_env(tmp_path):
    env_file = tmp_path / 'custom.env'
    env_file.write_text(
        'PIPELINE_WORKERS=7\nPIPELINE_RETRIES=5\n', encoding='utf-8')
    old_workers = os.environ.get('PIPELINE_WORKERS')
    old_retries = os.environ.get('PIPELINE_RETRIES')
    try:
        os.environ['PIPELINE_WORKERS'] = '9'
        os.environ.pop('PIPELINE_RETRIES', None)
        rp.load_env_file(['--env-file', str(env_file)])
        assert os.environ['PIPELINE_WORKERS'] == '9'
        assert os.environ['PIPELINE_RETRIES'] == '5'
    finally:
        if old_workers is None:
            os.environ.pop('PIPELINE_WORKERS', None)
        else:
            os.environ['PIPELINE_WORKERS'] = old_workers
        if old_retries is None:
            os.environ.pop('PIPELINE_RETRIES', None)
        else:
            os.environ['PIPELINE_RETRIES'] = old_retries


def test_main_dry_run_writes_report_without_side_effects(monkeypatch, tmp_path):
    db = FakePipelineDB([make_row(1, 'Raw GmbH'), complete_row(2, 'Ready GmbH')])
    monkeypatch.setattr(rp, 'PostgresDB', lambda: db)
    output = tmp_path / 'report.json'

    rc = rp.main(['--dry-run', '--output', str(output),
                  '--env-file', str(tmp_path / 'missing.env')])

    assert rc == 0
    assert db.writes == []
    assert db.runs == []
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['status'] == 'dry-run'
    assert report['run_id'] is None
    assert report['total'] == 2
    assert report['companies'][0]['company_name'] == 'Raw GmbH'
    assert report['companies'][0]['plan'][0] == {
        'stage': 'enrich', 'action': 'run', 'reason': '',
    }


def test_main_returns_zero_when_no_companies_match(monkeypatch, tmp_path):
    db = FakePipelineDB([make_row(1, 'Only')])
    monkeypatch.setattr(rp, 'PostgresDB', lambda: db)
    output = tmp_path / 'report.json'

    rc = rp.main(['--company', 'Missing GmbH', '--output', str(output),
                  '--env-file', str(tmp_path / 'missing.env')])

    assert rc == 0
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['status'] == 'completed'
    assert report['total'] == 0
    assert db.runs[0]['status'] == 'completed'


def test_force_only_selected_stage_and_replan_link():
    assert actions(pl.plan_stages(make_row(1, 'Raw'), force_stage='record')) == [
        ('record', 'run', '')]
    db = FakePipelineDB([complete_row(1, 'A', video_url='old')],
                        states={(1, 'link'): 'done'})
    order = []
    adapters = make_success_adapters(db, order)
    rp.execute_pipeline(db, adapters, force_stage='record')
    assert order == [('A', 'record')]
    assert db.states[(1, 'link')]['status'] == 'pending'
    rp.execute_pipeline(db, adapters)
    assert order == [('A', 'record'), ('A', 'link')]


@pytest.mark.parametrize('legacy', [True, False])
def test_late_video_unblocks_link(legacy):
    db = FakePipelineDB([complete_row(1, 'A')])
    adapters = make_success_adapters(db)
    if legacy:
        db.mark_state(1, 'link', 'skipped', detail={'reason': 'gate'})
    else:
        report = rp.execute_pipeline(db, adapters, stages=['link'])
        assert report['summary']['link']['blocked'] == 1
        assert not adapters['link'].calls
    db.update_company(1, video_url='video')
    rp.execute_pipeline(db, adapters)
    assert adapters['link'].calls == ['A']


def test_record_requires_fresh_upload_and_scopes_view(monkeypatch):
    db = FakePipelineDB([complete_row(1, 'A', video_url='same')])
    adapter = rp.RecordAdapter(db)
    def run(cmd, **kwargs):
        assert 'search_path=pipeline_record,public' in kwargs['env']['PGOPTIONS']
        assert '--company' in cmd
        return _Completed()
    monkeypatch.setattr(rp.subprocess, 'run', run)
    assert adapter.run(db.fetch_company(1)).status == 'failed'
    assert db.fetch_company(1)['video_url'] == 'same'

    def upload(cmd, **kwargs):
        db.update_company(1, video_updated_at=2)
        return run(cmd, **kwargs)
    monkeypatch.setattr(rp.subprocess, 'run', upload)
    assert adapter.run(db.fetch_company(1)).status == 'done'


def test_enrich_projects_task3_address_before_verification(monkeypatch):
    db = FakePipelineDB([make_row(1, 'A', city='Berlin', company_updated_at=1)])
    def enrich(cmd, **kwargs):
        db.update_company(1, status=0, company_updated_at=2)
        return _Completed()

    def fill(cid):
        db.update_company(cid, postcode='10115', street='Test', house_no='1')

    monkeypatch.setattr(rp.subprocess, 'run', enrich)
    monkeypatch.setattr(db, 'fill_missing_address', fill, raising=False)
    adapter = rp.EnrichAdapter(db)
    assert adapter.run(db.fetch_company(1)).status == 'done'
    assert db.fetch_company(1)['city'] == 'Berlin'
    assert adapter.run(db.fetch_company(1)).status == 'failed'


def test_forced_link_requires_write_even_if_token_already_exists(monkeypatch):
    db = FakePipelineDB([complete_row(1, 'A', video_url='url', link_token='old',
                                     company_updated_at=1)])
    adapter = rp.LinkAdapter(db, force=True)
    monkeypatch.setattr(rp.subprocess, 'run', lambda *a, **kw: _Completed())
    assert adapter.run(db.fetch_company(1)).status == 'failed'

    def refresh(cmd, **kwargs):
        db.update_company(1, company_updated_at=2)
        return _Completed()
    monkeypatch.setattr(rp.subprocess, 'run', refresh)
    assert adapter.run(db.fetch_company(1)).status == 'done'
