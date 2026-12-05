"""Narrow evidence for retiring an expired, observational-only competing run."""


def _evidence_rows(connection, sql, params, *, records=1, cells=1, octets=1):
    from .configuration_evidence import _active_read
    read = _active_read(connection)
    if read is None:
        return connection.execute(sql, params).fetchall()
    return read.query(sql, params, records=records, cells=cells, octets=octets)


def validate_retirement_evidence(connection, original, later, operations_by_id):
    # Only the original has reached a still-undispatched replacement. Its exact
    # claims and provider identity are revalidated separately at handoff.
    pending = connection.execute("""
        SELECT count(*) = 1 AND bool_and(i.disposition = 'planned' AND i.outcome IS NULL
               AND i.decision_at IS NULL AND a.status = 'started')
        FROM cpk_execution_command_invocations i
        JOIN cpk_effect_attempts a USING (run_id, activity_id, attempt)
        WHERE i.run_id = %s AND i.kind = 'prepared-runtime-dispatch'
        """, (original["run_id"],)).fetchone()[0]
    if not pending:
        raise ValueError("original dispatch is missing or already admitted")

    validate_observation_history(connection, later, operations_by_id)


def validate_observation_history(connection, later, operations_by_id):
    run = later["run_id"]
    # Limit the decoded journal to the permitted observations. Any other
    # operation, retry, recovery, partial event pair or excess row fails closed.
    events = _evidence_rows(connection, """
        SELECT ordinal, event_type, payload->>'activity_id' FROM cpk_activity_events
        WHERE run_id = %s ORDER BY ordinal LIMIT %s
        """, (run, 3 + 2 * len(operations_by_id)), records=3 + 2 * len(operations_by_id),
        cells=3, octets=256 * (3 + 2 * len(operations_by_id)))
    if events[:2] != [(1, "run_opened", None), (2, "run_started", None)] or len(events) % 2:
        raise ValueError("later run has an incomplete observation history")
    observed = []
    for index in range(2, len(events), 2):
        activity = events[index][2]
        if (activity not in operations_by_id or activity in observed
                or events[index:index + 2] != [(index + 1, "step_started", activity),
                                               (index + 2, "step_succeeded", activity)]):
            raise ValueError("later run contains an unsettled or non-observational activity")
        observed.append(activity)
    # A pending *command* without a provider invocation can be fenced. An
    # admitted operation with a missing/ambiguous result cannot.
    settled = _evidence_rows(connection, """
        SELECT (SELECT count(*) FROM cpk_effect_attempts WHERE run_id = %(run)s) = %(n)s
        AND NOT EXISTS (
            SELECT 1 FROM cpk_effect_attempts a
            LEFT JOIN cpk_effect_attempt_outcomes o USING (run_id, activity_id, attempt)
            JOIN cpk_activity_events e ON e.event_id = a.latest_event_id
            WHERE a.run_id = %(run)s AND (a.attempt <> 1 OR a.status <> 'succeeded'
                OR NOT (a.activity_id = ANY(%(observed)s::text[]))
                OR e.event_type <> 'step_succeeded' OR e.payload->>'activity_id' IS DISTINCT FROM a.activity_id
                OR o.status IS DISTINCT FROM a.status OR o.outcome_fingerprint IS DISTINCT FROM a.outcome_fingerprint
                OR o.request_id IS DISTINCT FROM %(request)s))
        AND NOT EXISTS (SELECT 1 FROM cpk_configuration_claims WHERE run_id = %(run)s)
        AND NOT EXISTS (SELECT 1 FROM cpk_runtime_effect_origins WHERE run_id = %(run)s)
        AND NOT EXISTS (SELECT 1 FROM cpk_ingress_invocation_contexts WHERE run_id = %(run)s)
        """, dict(run=run, n=len(observed), observed=observed, request=later["request_id"]))[0][0]
    if not settled:
        raise ValueError("later run has unresolved or mutating effect evidence")
    _require_observation_invocations(connection, run, {activity_id: operations_by_id[activity_id] for activity_id in observed})


def _require_observation_invocations(connection, run_id, observed):
    """Match every observed operation to the exact durable provider-call slots it required."""
    from control_plane_kit_core.planning import ManagementBootstrapStage, ObserveManagementBootstrap
    from control_plane_kit_operations.runtime_management_targets import (
        is_native_connection_operation, is_signed_management_health_operation,
    )

    signed = []
    local = []
    for activity_id, operation in observed.items():
        if is_native_connection_operation(operation):
            continue
        if not is_signed_management_health_operation(operation):
            raise ValueError("retired execution contains an unknown observation")
        signed.append(activity_id)
        if (type(operation) is ObserveManagementBootstrap
                and operation.stage is ManagementBootstrapStage.GATEWAY_LOCAL_READY):
            local.append(activity_id)

    complete, = _evidence_rows(connection, """
        WITH preparations AS (
            SELECT activity_id, attempt, workspace_id, original_event_id, request_fingerprint,
                   transit_authorization_id, workload_authorization_id
            FROM cpk_health_effect_preparations WHERE run_id = %(run)s
        ), expected AS (
            SELECT p.activity_id, p.attempt, p.workspace_id, p.original_event_id, p.request_fingerprint,
                   slot.kind, COALESCE(slot.authorization_id, 'singleton') AS slot_key, slot.authorization_id
            FROM preparations p
            CROSS JOIN LATERAL (VALUES
                ('secret-resolution', p.transit_authorization_id),
                ('secret-resolution', p.workload_authorization_id),
                ('signed-health-transport', NULL),
                ('endpoint-observation', NULL)
            ) slot(kind, authorization_id)
            WHERE slot.kind <> 'endpoint-observation' OR p.activity_id = ANY(%(local)s::text[])
        ), calls AS (
            SELECT * FROM cpk_execution_command_invocations WHERE run_id = %(run)s
        ), actual AS (
            SELECT activity_id, attempt, workspace_id, original_event_id, request_fingerprint,
                   kind, slot_key, authorization_id
            FROM calls WHERE disposition = 'admitted' AND outcome = 'returned'
        )
        SELECT (SELECT count(*) FROM preparations) = cardinality(%(signed)s::text[])
          AND NOT EXISTS (SELECT 1 FROM preparations WHERE attempt <> 1 OR NOT (activity_id = ANY(%(signed)s::text[])))
          AND NOT EXISTS (SELECT 1 FROM calls
                          WHERE (disposition = 'admitted' AND outcome = 'returned') IS NOT TRUE)
          AND NOT EXISTS (SELECT 1 FROM calls GROUP BY activity_id
                          HAVING count(DISTINCT (command_key, parent_fingerprint)) <> 1)
          AND NOT EXISTS (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
          AND NOT EXISTS (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
        """, dict(run=run_id, signed=signed, local=local))[0]
    if not complete:
        raise ValueError("retired execution lacks exact observation call evidence")


def require_undispatched_commands(connection, binding):
    # Only the known, completed zero-effect answer may survive on the empty
    # journal. SQL NULL (including a missing result field) must refuse.
    conflict = _evidence_rows(connection, """
        SELECT EXISTS (SELECT 1 FROM cpk_execution_command_receipts WHERE run_id = %(run_id)s
            AND (receipt_status = 'completed' AND completed_at IS NOT NULL
                 AND result->>'status' = 'unsupported'
                 AND result->'effects_attempted' = '0'::jsonb
                 AND initial_run->>'run_id' = %(run_id)s
                 AND initial_run->>'plan_id' = %(plan_id)s
                 AND initial_run->>'request_id' = %(request_id)s
                 AND result->'run' = initial_run) IS NOT TRUE)
        """, binding)[0][0]
    if conflict:
        raise ValueError("worker command is pending or its effect is uncertain")
