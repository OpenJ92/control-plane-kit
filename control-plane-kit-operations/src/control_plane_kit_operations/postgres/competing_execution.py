"""Narrow evidence for retiring an expired, observational-only competing run."""


def _evidence_rows(connection, sql, params, *, records=1, cells=1, octets=1):
    from .configuration_evidence import _active_read
    read = _active_read(connection)
    if read is None:
        return connection.execute(sql, params).fetchall()
    return read.query(sql, params, records=records, cells=cells, octets=octets)


def validate_retirement_evidence(connection, original, later, observation_ids):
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

    validate_observation_history(connection, later, observation_ids)


def validate_observation_history(connection, later, observation_ids):
    run = later["run_id"]
    # Limit the decoded journal to the permitted observations. Any other
    # operation, retry, recovery, partial event pair or excess row fails closed.
    events = _evidence_rows(connection, """
        SELECT ordinal, event_type, payload->>'activity_id' FROM cpk_activity_events
        WHERE run_id = %s ORDER BY ordinal LIMIT %s
        """, (run, 3 + 2 * len(observation_ids)), records=3 + 2 * len(observation_ids),
        cells=3, octets=256 * (3 + 2 * len(observation_ids)))
    if events[:2] != [(1, "run_opened", None), (2, "run_started", None)] or len(events) % 2:
        raise ValueError("later run has an incomplete observation history")
    observed = []
    for index in range(2, len(events), 2):
        activity = events[index][2]
        if (activity not in observation_ids or activity in observed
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
        AND NOT EXISTS (
            SELECT 1 FROM cpk_execution_command_invocations WHERE run_id = %(run)s AND
              (disposition <> 'admitted' OR outcome IS DISTINCT FROM 'returned'
               OR kind NOT IN ('signed-health-transport', 'secret-resolution')
               OR NOT (activity_id = ANY(%(observed)s::text[]))))
        AND NOT EXISTS (SELECT 1 FROM cpk_configuration_claims WHERE run_id = %(run)s)
        AND NOT EXISTS (SELECT 1 FROM cpk_runtime_effect_origins WHERE run_id = %(run)s)
        AND NOT EXISTS (SELECT 1 FROM cpk_ingress_invocation_contexts WHERE run_id = %(run)s)
        """, dict(run=run, n=len(observed), observed=observed, request=later["request_id"]))[0][0]
    if not settled:
        raise ValueError("later run has unresolved or mutating effect evidence")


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
