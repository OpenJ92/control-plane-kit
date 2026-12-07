"""Observed evidence transport, not a query allowance or execution authority.

Counts physical rows fetched by the evidence reader, including repeated SQL
projections. It excludes unrelated SQL, provider work and its own persistence.
No sample is fabricated for a process interrupted before receipt completion.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
import inspect
import json

from control_plane_kit_core.planning import ActivityId


@dataclass(frozen=True)
class ExecutionEvidenceReads:
    state: str
    fetched_rows: int
    unattributed_rows: int
    overflow_rows: int
    activities: tuple[tuple[str, int], ...] = ()

    def __post_init__(self):
        if self.state not in ('complete', 'partial') or type(self.state) is not str:
            raise ValueError('evidence read measurement is invalid')
        counts = (self.fetched_rows, self.unattributed_rows, self.overflow_rows)
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError('evidence read count is invalid')
        if type(self.activities) is not tuple or len(self.activities) > 16:
            raise ValueError('evidence activity measurement is invalid')
        keys = []
        for entry in self.activities:
            if type(entry) is not tuple or len(entry) != 2:
                raise ValueError('evidence activity measurement is invalid')
            key, count = entry
            ActivityId(key)
            if type(count) is not int or count < 0:
                raise ValueError('evidence activity count is invalid')
            keys.append(key)
        if keys != sorted(set(keys)) or self.fetched_rows != self.unattributed_rows + self.overflow_rows + sum(n for _, n in self.activities):
            raise ValueError('evidence read totals are incongruent')

    def descriptor(self):
        return dict(state=self.state, fetched_rows=self.fetched_rows,
            unattributed_rows=self.unattributed_rows, overflow_rows=self.overflow_rows,
            activities=[dict(activity_id=key, fetched_rows=n) for key, n in self.activities])

    @classmethod
    def from_descriptor(cls, value):
        if type(value) is not dict or set(value) != {'state', 'fetched_rows', 'unattributed_rows', 'overflow_rows', 'activities'} or type(value['activities']) is not list:
            raise ValueError('evidence read measurement is malformed')
        entries = []
        for item in value['activities']:
            if type(item) is not dict or set(item) != {'activity_id', 'fetched_rows'}:
                raise ValueError('evidence activity measurement is malformed')
            entries.append((item['activity_id'], item['fetched_rows']))
        return cls(value['state'], value['fetched_rows'], value['unattributed_rows'], value['overflow_rows'], tuple(entries))


def with_evidence_reads(payload, measurement, *, maximum_bytes):
    """Telemetry cannot make an otherwise valid historical payload unwritable."""
    if measurement is None:
        return payload
    value = measurement
    while True:
        candidate = {**payload, 'evidence_reads': value.descriptor()}
        if len(json.dumps(candidate, ensure_ascii=True).encode('ascii')) <= maximum_bytes:
            return candidate
        if not value.activities:
            return payload
        value = replace(value, activities=value.activities[:-1],
            overflow_rows=value.overflow_rows + value.activities[-1][1])


@dataclass
class _Measurement:
    context: object
    total: int = 0
    unattributed: int = 0
    overflow: int = 0
    activities: dict = field(default_factory=dict)
    activity: str | None = None
    partial: bool = False

    def snapshot(self, *, partial=False):
        return ExecutionEvidenceReads('partial' if partial or self.partial else 'complete',
            self.total, self.unattributed, self.overflow, tuple(sorted(self.activities.items())))


_ACTIVE = ContextVar('cpk_execution_evidence_measurement', default=None)


def _current():
    from ._configuration_preparation import _execution_context
    value = _ACTIVE.get()
    return value if value is not None and value.context == _execution_context() else None


@contextmanager
def measure_execution_reads():
    from ._configuration_preparation import _execution_context
    value = _Measurement(_execution_context())
    token = _ACTIVE.set(value)
    try:
        yield value
    finally:
        _ACTIVE.reset(token)


def measured_execution(command):
    if inspect.iscoroutinefunction(command):
        @wraps(command)
        async def asynchronous(*args, **kwargs):
            with measure_execution_reads():
                return await command(*args, **kwargs)
        return asynchronous
    @wraps(command)
    def synchronous(*args, **kwargs):
        with measure_execution_reads():
            return command(*args, **kwargs)
    return synchronous


def select_evidence_activity(activity):
    value = _current()
    if value is not None:
        value.activity = activity


@contextmanager
def activity_evidence_reads(activity):
    value = _current()
    previous = None if value is None else value.activity
    select_evidence_activity(activity)
    try:
        yield
    finally:
        select_evidence_activity(previous)


def fetched_evidence_rows(count):
    value = _current()
    if value is None or count == 0:
        return
    value.total += count
    if value.activity is None:
        value.unattributed += count
    elif value.activity in value.activities or len(value.activities) < 16:
        value.activities[value.activity] = value.activities.get(value.activity, 0) + count
    else:
        value.overflow += count


def incomplete_evidence_fetch():
    value = _current()
    if value is not None:
        value.partial = True


def current_evidence_reads(*, partial=False):
    value = _current()
    return None if value is None else value.snapshot(partial=partial)
