"""Workspace and full-actor scoped, one-way standalone health observation history."""
from dataclasses import dataclass
import re

from psycopg.types.json import Jsonb
from control_plane_kit_core.identity import PrincipalIdentity, PrincipalKind
from control_plane_kit_core.node_control import NodeHealthReadKind
from control_plane_kit_core.node_health_read_results import NodeHealthReadOutcome
from control_plane_kit_core.receiver_health_reads import ReceiverHealthReadRequestCodec
from .current_data_validation import CurrentRowDrift
from .temporal import decode_postgres_timestamp, encode_postgres_timestamp


STAGES = ('reserved', 'transit-admitted', 'transit-returned', 'workload-admitted', 'workload-returned',
          'send-admitted', 'send-returned')
FAILURES = frozenset(('authorization-changed', 'current-changed', 'gateway-unavailable', 'transport-failed',
                      'deadline-expired', 'malformed-response', 'signing-unavailable', 'interrupted', 'clock-regressed'))
_COLUMNS = ('observation_id', 'workspace_id', 'actor_issuer', 'actor_kind', 'actor_subject', 'idempotency_key',
            'graph_id', 'projection_id', 'intent', 'stage', 'requested_at', 'completed_at', 'outcome', 'reason')
_SELECT = 'SELECT ' + ', '.join(_COLUMNS) + ' FROM cpk_current_health_observations '
_SCOPE = 'workspace_id=%s AND actor_issuer=%s AND actor_kind=%s AND actor_subject=%s'
_INPUTS = ('node_id', 'provider_socket_name', 'health_kind')
_INTENT_KEYS = {*_INPUTS, 'current_revision', 'request_digest', 'request', 'authority_fingerprint'}


def _scope(context):
    actor = context.principal.identity
    return context.workspace_id, actor.issuer, actor.kind.value, actor.subject_id


def require_identifier(value, maximum=200):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}', value) or len(value) > maximum:
        raise ValueError('invalid observation identifier')


@dataclass(frozen=True, slots=True, repr=False)
class CurrentHealthObservation:
    observation_id: str
    workspace_id: str
    actor: PrincipalIdentity
    idempotency_key: str
    graph_id: str
    projection_id: str
    intent: dict
    stage: str
    requested_at: str
    completed_at: str | None
    outcome: str | None
    reason: str | None

    def __post_init__(self):
        if type(self.intent) is not dict or set(self.intent) != _INTENT_KEYS:
            raise ValueError('invalid health observation intent')
        if self.actor.kind is not PrincipalKind.OPERATOR:
            raise ValueError('invalid health observation actor')
        for item in (self.observation_id, self.idempotency_key, self.intent['node_id'], self.intent['provider_socket_name']):
            require_identifier(item)
        NodeHealthReadKind(self.intent['health_kind'])
        if type(self.intent['current_revision']) is not int or self.intent['current_revision'] < 1:
            raise ValueError('invalid observed revision')
        for name in ('request_digest', 'authority_fingerprint'):
            if not isinstance(self.intent[name], str) or not re.fullmatch('[0-9a-f]{64}', self.intent[name]):
                raise ValueError('invalid observation binding')
        request = ReceiverHealthReadRequestCodec().decode(self.intent['request'])
        if ((request.target.workspace_id.value, request.target.node_id.value, request.target.provider_socket_name.value,
                request.authority_context.authored_graph_id, request.authority_context.realized_projection_id,
                request.request_id, request.kind.value, request.canonical_digest().value) !=
                (self.workspace_id, self.intent['node_id'], self.intent['provider_socket_name'], self.graph_id,
                 self.projection_id, self.observation_id, self.intent['health_kind'], self.intent['request_digest'])):
            raise ValueError('incongruent observation request')
        if self.stage == 'observed':
            NodeHealthReadOutcome(self.outcome)
            if self.completed_at is None or self.reason is not None:
                raise ValueError('invalid observation completion')
        elif self.stage in ('failed', 'uncertain'):
            if self.reason not in FAILURES or self.completed_at is None or self.outcome is not None:
                raise ValueError('invalid observation failure')
        elif self.stage not in STAGES or (self.reason, self.outcome, self.completed_at) != (None, None, None):
            raise ValueError('invalid observation phase')

    def public(self):
        pending = self.stage in STAGES
        # A process exit after transport admission can leave no completion evidence.
        sent = self.stage in ('send-admitted', 'send-returned')
        return {'observation_id': self.observation_id, 'workspace_id': self.workspace_id,
                **{k: self.intent[k] for k in _INPUTS}, 'current_revision': self.intent['current_revision'],
                'current_graph_id': self.graph_id, 'current_projection_id': self.projection_id,
                'requested_at': self.requested_at, 'completed_at': self.completed_at,
                'status': ('uncertain' if sent else 'pending') if pending else self.stage,
                'reason': 'awaiting-dispatch-outcome' if sent else self.reason, 'outcome': self.outcome}


def _record(row):
    if row is None:
        return None
    identity = PrincipalIdentity(row[2], row[4], PrincipalKind(row[3]))
    return CurrentHealthObservation(row[0], row[1], identity, *row[5:10],
        decode_postgres_timestamp(row[10]), None if row[11] is None else decode_postgres_timestamp(row[11]), *row[12:])


class CurrentHealthObservationStore:
    def __init__(self, connection):
        self.connection = connection

    def by_key(self, context, key):
        return _record(self.connection.execute(_SELECT + 'WHERE ' + _SCOPE + ' AND idempotency_key=%s',
                         (*_scope(context), key)).fetchone())

    def get(self, context, observation_id, *, lock=False):
        return _record(self.connection.execute(_SELECT + 'WHERE ' + _SCOPE + ' AND observation_id=%s'
            + (' FOR UPDATE' if lock else ''), (*_scope(context), observation_id)).fetchone())

    def reserve(self, context, observation_id, key, graph_id, projection_id, intent, now):
        # The workspace lifecycle lock serializes all Current discovery and admission commands.
        row = self.connection.execute('INSERT INTO cpk_current_health_observations (' + ', '.join(_COLUMNS[:11])
            + ') VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING ' + ', '.join(_COLUMNS),
            (observation_id, *_scope(context), key, graph_id, projection_id, Jsonb(intent), 'reserved',
             encode_postgres_timestamp(now))).fetchone()
        return _record(row)

    def advance(self, observation, stage, *, now=None, reason=None, outcome=None):
        if observation.stage not in STAGES:
            raise ValueError('observation is terminal')
        if stage in STAGES and STAGES.index(stage) != STAGES.index(observation.stage) + 1:
            raise ValueError('observation step is out of order')
        if stage == 'observed' and observation.stage != 'send-returned':
            raise ValueError('missing acknowledged health dispatch')
        row = self.connection.execute('UPDATE cpk_current_health_observations SET stage=%s, completed_at=%s, '
            'reason=%s, outcome=%s WHERE observation_id=%s AND stage=%s RETURNING ' + ', '.join(_COLUMNS),
            (stage, None if now is None else encode_postgres_timestamp(now), reason, outcome,
             observation.observation_id, observation.stage)).fetchone()
        if row is None:
            raise ValueError('observation already advanced')
        return _record(row)


def validate_current_health_observations(connection):
    last = ''
    while True:
        rows = connection.execute(_SELECT + 'WHERE observation_id>%s ORDER BY observation_id LIMIT 32', (last,)).fetchall()
        try:
            for row in rows:
                _record(row)
        except (ValueError, TypeError, AttributeError):
            raise CurrentRowDrift from None
        if len(rows) < 32:
            return
        last = rows[-1][0]
