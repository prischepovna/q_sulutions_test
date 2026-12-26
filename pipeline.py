"""Pure stage model, gate predicates and planning for the Task 7 pipeline.

This module deliberately has no database, browser or subprocess imports: the
gates and the per-company planner are pure functions of a company row and its
``pipeline_state`` rows, so they can be unit-tested without a live stack.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

ENRICH = 'enrich'
RECORD = 'record'
LINK = 'link'
STAGES: tuple[str, ...] = (ENRICH, RECORD, LINK)
STAGE_SET = frozenset(STAGES)

STATE_STATUSES = frozenset({'pending', 'running', 'done', 'skipped', 'failed'})
# done and ordinary skipped rows are terminal and never re-run without --force.
# A stage skipped only because its predecessor was blocked is NOT terminal: the
# predecessor is retried on the next invocation, and if it succeeds the blocked
# downstream stage must be allowed to run.
TERMINAL_STATUSES = frozenset({'done', 'skipped'})

ADDRESS_FIELDS: tuple[str, ...] = ('postcode', 'city', 'street', 'house_no')
NO_WEBSITE_STATUS = 5
RETRYABLE_STATUS = 4


@dataclass
class StageResult:
    """Contract returned by every stage adapter."""

    stage: str
    status: str  # 'done' | 'skipped' | 'failed'
    message: str = ''
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class PlannedStage:
    """One entry of a company's ordered plan.

    ``action`` is ``'run'`` or ``'skip'``. For skips, ``reason`` is one of:
    - ``'state'``      — pipeline_state already terminal (done/skipped);
    - ``'gate'``       — the stage is already satisfied in the live DB row;
    - ``'no_website'`` — company.status == 5 (NO_WEBSITE), cannot enrich/record;
    - ``'blocked'``    — an upstream stage is impossible/blocked.
    """

    stage: str
    action: str
    reason: str = ''

    def __str__(self) -> str:
        if self.action == 'run':
            return f'{self.stage}: run'
        return f'{self.stage}: skip ({self.reason})'


def _get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def is_non_empty(value: Any) -> bool:
    """Task 3 completeness: NULL or blank/whitespace-only counts as empty."""
    return value is not None and str(value).strip() != ''


def address_complete(row: Any) -> bool:
    """Complete address <=> postcode, city, street, house_no all non-empty."""
    return all(is_non_empty(_get(row, name)) for name in ADDRESS_FIELDS)


# ---------------------------------------------------------------------------
# Gate predicates (pure functions of the live DB row, never of pipeline_state)
# ---------------------------------------------------------------------------

def enrich_due(row: Any) -> bool:
    """Enrich is due when the address is incomplete or status is not 0."""
    return _get(row, 'status') != 0 or not address_complete(row)


def record_due(row: Any) -> bool:
    """Record is due when the company has no uploaded video yet."""
    return not is_non_empty(_get(row, 'video_url'))


def link_due(row: Any) -> bool:
    """Link is due when a video exists but no shareable link_token was minted."""
    return is_non_empty(_get(row, 'video_url')) and not is_non_empty(_get(row, 'link_token'))


def is_due(stage: str, row: Any) -> bool:
    if stage == ENRICH:
        return enrich_due(row)
    if stage == RECORD:
        return record_due(row)
    if stage == LINK:
        return link_due(row)
    raise ValueError(f'unknown stage: {stage!r}')


def is_retryable_status(status: Any) -> bool:
    """Task 3: only status=4 (ERROR / network/API path) is transient."""
    return status == RETRYABLE_STATUS


def evaluate_enrich(row: Any) -> StageResult:
    """Classify an enrich outcome from the re-read DB row (never exit code)."""
    if address_complete(row):
        return StageResult(ENRICH, 'done', 'address complete')
    status = _get(row, 'status')
    if is_retryable_status(status):
        return StageResult(
            ENRICH, 'failed', 'transport/API error',
            {'retryable': True, 'status': status},
        )
    return StageResult(
        ENRICH, 'failed', f'status={status}',
        {'retryable': False, 'status': status},
    )


# ---------------------------------------------------------------------------
# Pipeline state helpers
# ---------------------------------------------------------------------------

def _parse_detail(detail: Any) -> dict:
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except (TypeError, ValueError):
            detail = {}
    if isinstance(detail, Mapping):
        return dict(detail)
    return {}


def _state_entry(status: Any, detail: Any = None, error: Any = None) -> dict:
    return {
        'status': status,
        'detail': _parse_detail(detail),
        'error': error,
    }


def normalize_state(state_rows: Any) -> dict[str, dict]:
    """Accept a {stage: status|row} mapping or an iterable of state rows."""
    if not state_rows:
        return {}
    result: dict[str, dict] = {}
    if isinstance(state_rows, Mapping):
        for stage, value in state_rows.items():
            if stage not in STAGE_SET:
                continue
            if isinstance(value, str):
                result[stage] = _state_entry(value)
            elif isinstance(value, Mapping):
                result[stage] = _state_entry(
                    value.get('status'), value.get('detail'), value.get('error'))
            else:
                result[stage] = _state_entry(
                    getattr(value, 'status', None),
                    getattr(value, 'detail', None),
                    getattr(value, 'error', None),
                )
        return result

    if isinstance(state_rows, Iterable):
        for row in state_rows:
            if isinstance(row, Mapping):
                stage = row.get('stage')
                status = row.get('status')
                detail = row.get('detail')
                error = row.get('error')
            elif isinstance(row, (tuple, list)) and len(row) >= 2:
                stage, status = row[0], row[1]
                detail = row[2] if len(row) > 2 else None
                error = None
            else:
                stage = getattr(row, 'stage', None)
                status = getattr(row, 'status', None)
                detail = getattr(row, 'detail', None)
                error = getattr(row, 'error', None)
            if stage in STAGE_SET:
                result[stage] = _state_entry(status, detail, error)
    return result


def is_terminal_state(status: Any, detail: Any = None) -> bool:
    """done/skipped terminal; skipped only because of 'blocked' may retry."""
    if status == 'done':
        return True
    if status == 'skipped':
        reason = _parse_detail(detail).get('reason')
        return reason != 'blocked'
    return False


# ---------------------------------------------------------------------------
# Pure per-company planner
# ---------------------------------------------------------------------------

def _select_stages(stages: Iterable[str] | None, from_stage: str | None) -> list[str]:
    if stages is None:
        requested = list(STAGES)
    else:
        wanted = set(stages)
        unknown = wanted - STAGE_SET
        if unknown:
            raise ValueError(f'unknown stage(s): {sorted(unknown)}')
        requested = [stage for stage in STAGES if stage in wanted]
    if from_stage is not None:
        if from_stage not in STAGE_SET:
            raise ValueError(f'unknown stage: {from_stage!r}')
        start_index = STAGES.index(from_stage)
        requested = [s for s in requested if STAGES.index(s) >= start_index]
    return requested


def plan_stages(
    row: Any,
    state_rows: Any = None,
    *,
    stages: Iterable[str] | None = None,
    from_stage: str | None = None,
    force: bool = False,
    force_stage: str | Iterable[str] | None = None,
) -> list[PlannedStage]:
    """Return the ordered [PlannedStage, ...] for one company.

    Pure: uses only the company row, its state rows and the run flags. The
    link stage is planned when either a video already exists with no token or
    a record stage is planned in this same run (the video will exist by then).
    """
    requested = _select_stages(stages, from_stage)

    forced: set[str] = set()
    if force:
        forced.update(requested)
    if force_stage:
        stages_to_force = [force_stage] if isinstance(force_stage, str) else list(force_stage)
        for stage in stages_to_force:
            if stage not in STAGE_SET:
                raise ValueError(f'unknown stage: {stage!r}')
            forced.add(stage)
        if not force:
            requested = [stage for stage in requested if stage in forced]

    state = normalize_state(state_rows)
    company_status = _get(row, 'status')
    has_video = is_non_empty(_get(row, 'video_url'))
    has_token = is_non_empty(_get(row, 'link_token'))

    plan: list[PlannedStage] = []
    blocked = False
    record_will_run = False

    for stage in requested:
        if blocked:
            plan.append(PlannedStage(stage, 'skip', 'blocked'))
            continue

        if company_status == NO_WEBSITE_STATUS and stage in (ENRICH, RECORD):
            plan.append(PlannedStage(stage, 'skip', 'no_website'))
            if stage == RECORD and not has_video:
                blocked = True
            continue

        if stage == ENRICH:
            gate = enrich_due(row)
        elif stage == RECORD:
            gate = record_due(row)
        else:  # LINK
            if has_token:
                gate = False
            elif has_video:
                gate = True
            else:
                # No video yet: link becomes runnable only if record is planned.
                gate = record_will_run

        # A missing prerequisite is temporary, including on a link-only run.
        if stage == LINK and not (has_video or record_will_run):
            plan.append(PlannedStage(stage, 'skip', 'blocked'))
            continue

        if stage in forced:
            plan.append(PlannedStage(stage, 'run'))
            if stage == RECORD:
                record_will_run = True
            continue

        existing = state.get(stage)
        # Recover legacy gate skips written before the video existed.
        late_video = (stage == LINK and gate and existing
                      and existing['status'] == 'skipped'
                      and existing['detail'].get('reason') == 'gate')
        if existing and not late_video and is_terminal_state(existing['status'], existing['detail']):
            plan.append(PlannedStage(stage, 'skip', 'state'))
            continue

        if not gate:
            plan.append(PlannedStage(stage, 'skip', 'gate'))
            continue

        plan.append(PlannedStage(stage, 'run'))
        if stage == RECORD:
            record_will_run = True

    return plan


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------

def report_status_for_result(result_status: str, detail: Mapping | None = None) -> str:
    """Map a StageResult status to the report vocabulary.

    A stage skipped because it was blocked is reported as 'blocked', not
    'skipped'; in pipeline_state it stays status='skipped' with
    detail.reason='blocked' (blocked is not a failure).
    """
    if result_status == 'skipped' and (detail or {}).get('reason') == 'blocked':
        return 'blocked'
    return result_status


def empty_summary() -> dict[str, dict[str, int]]:
    return {
        stage: {'done': 0, 'skipped': 0, 'failed': 0, 'blocked': 0}
        for stage in STAGES
    }


def count_report_status(summary: dict[str, dict[str, int]], stage: str, report_status: str) -> None:
    bucket = summary.get(stage)
    if bucket is None:
        bucket = summary[stage] = {'done': 0, 'skipped': 0, 'failed': 0, 'blocked': 0}
    bucket[report_status] = bucket.get(report_status, 0) + 1
