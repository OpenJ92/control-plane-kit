CREATE TABLE cpk_activity_events (
    event_id text NOT NULL,
    run_id text NOT NULL,
    ordinal integer NOT NULL,
    event_type text NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_activity_events_kind_check CHECK ((event_type = ANY (ARRAY['request_admitted'::text, 'request_claimed'::text, 'request_claim_renewed'::text, 'request_claim_taken_over'::text, 'request_claim_abandoned'::text, 'run_opened'::text, 'run_started'::text, 'run_paused'::text, 'run_resumed'::text, 'step_started'::text, 'step_succeeded'::text, 'step_observation_not_ready'::text, 'step_observation_restarted'::text, 'step_failed'::text, 'step_unsupported'::text, 'step_uncertain'::text, 'step_uncertainty_resolved_succeeded'::text, 'step_uncertainty_resolved_failed'::text, 'step_uncertainty_abandoned'::text, 'step_compensation_started'::text, 'step_compensation_succeeded'::text, 'step_compensation_failed'::text, 'step_compensation_unsupported'::text, 'step_compensation_uncertain'::text, 'step_compensation_uncertainty_resolved_succeeded'::text, 'step_compensation_uncertainty_resolved_failed'::text, 'step_compensation_uncertainty_abandoned'::text, 'recovery_decision_recorded'::text, 'run_compensation_started'::text, 'run_compensation_succeeded'::text, 'run_compensation_failed'::text, 'run_uncompensated_failure_accepted'::text, 'run_succeeded'::text, 'run_failed'::text, 'run_cancelled'::text, 'current_graph_advanced'::text]))),
    CONSTRAINT cpk_activity_events_ordinal_check CHECK ((ordinal > 0)),
    CONSTRAINT cpk_activity_events_shape_check CHECK (((((event_type = ANY (ARRAY['step_started'::text, 'step_succeeded'::text, 'step_observation_not_ready'::text, 'step_observation_restarted'::text, 'step_failed'::text, 'step_unsupported'::text, 'step_uncertain'::text, 'step_uncertainty_resolved_succeeded'::text, 'step_uncertainty_resolved_failed'::text, 'step_uncertainty_abandoned'::text, 'step_compensation_started'::text, 'step_compensation_succeeded'::text, 'step_compensation_failed'::text, 'step_compensation_unsupported'::text, 'step_compensation_uncertain'::text, 'step_compensation_uncertainty_resolved_succeeded'::text, 'step_compensation_uncertainty_resolved_failed'::text, 'step_compensation_uncertainty_abandoned'::text])) AND (NULLIF((payload ->> 'activity_id'::text), ''::text) IS NOT NULL)) OR ((event_type = ANY (ARRAY['request_admitted'::text, 'request_claimed'::text, 'request_claim_renewed'::text, 'request_claim_taken_over'::text, 'request_claim_abandoned'::text, 'run_opened'::text, 'run_started'::text, 'run_paused'::text, 'run_resumed'::text, 'recovery_decision_recorded'::text, 'run_compensation_started'::text, 'run_compensation_succeeded'::text, 'run_compensation_failed'::text, 'run_uncompensated_failure_accepted'::text, 'run_succeeded'::text, 'run_failed'::text, 'run_cancelled'::text, 'current_graph_advanced'::text])) AND ((payload ->> 'activity_id'::text) IS NULL))) AND (((event_type = 'recovery_decision_recorded'::text) AND (payload ? 'recovery'::text) AND (jsonb_typeof((payload -> 'recovery'::text)) = 'object'::text)) OR ((event_type <> 'recovery_decision_recorded'::text) AND ((NOT (payload ? 'recovery'::text)) OR ((payload -> 'recovery'::text) = 'null'::jsonb))))))
);

CREATE INDEX cpk_activity_events_current_graph_advancement ON cpk_activity_events USING btree (run_id, event_id) WHERE (event_type = 'current_graph_advanced'::text);

CREATE TABLE cpk_activity_plans (
    plan_id text NOT NULL,
    session_id text NOT NULL,
    base_graph_id text NOT NULL,
    desired_graph_id text NOT NULL,
    base_realized_projection_id text NOT NULL,
    desired_realized_projection_id text NOT NULL,
    desired_graph_revision bigint DEFAULT 0 NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_activity_plans_desired_graph_revision_check CHECK ((desired_graph_revision >= 0)),
    CONSTRAINT cpk_activity_plans_status_check CHECK ((status = ANY (ARRAY['planned'::text, 'superseded'::text, 'cancelled'::text])))
);

CREATE TABLE cpk_activity_runs (
    run_id text NOT NULL,
    plan_id text NOT NULL,
    request_id text NOT NULL,
    attempt integer DEFAULT 1 NOT NULL,
    prior_run_id text,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    started_at timestamp with time zone,
    settled_at timestamp with time zone,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_activity_runs_attempt_check CHECK (((attempt > 0) AND (((attempt = 1) AND (prior_run_id IS NULL)) OR ((attempt > 1) AND (prior_run_id IS NOT NULL))) AND (prior_run_id IS DISTINCT FROM run_id))),
    CONSTRAINT cpk_activity_runs_run_id_check CHECK (((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_activity_runs_settlement_check CHECK ((((status = ANY (ARRAY['cancelled'::text, 'compensated'::text, 'partially_failed'::text, 'succeeded'::text, 'uncompensated_failure'::text])) AND (settled_at IS NOT NULL)) OR ((status <> ALL (ARRAY['cancelled'::text, 'compensated'::text, 'partially_failed'::text, 'succeeded'::text, 'uncompensated_failure'::text])) AND (settled_at IS NULL)))),
    CONSTRAINT cpk_activity_runs_started_check CHECK ((((status = 'claimed'::text) AND (started_at IS NULL)) OR ((status = ANY (ARRAY['cancelled'::text, 'compensated'::text, 'compensating'::text, 'failed'::text, 'partially_failed'::text, 'paused'::text, 'running'::text, 'succeeded'::text, 'uncompensated_failure'::text])) AND (started_at IS NOT NULL)))),
    CONSTRAINT cpk_activity_runs_status_check CHECK ((status = ANY (ARRAY['claimed'::text, 'running'::text, 'paused'::text, 'succeeded'::text, 'failed'::text, 'compensating'::text, 'compensated'::text, 'partially_failed'::text, 'uncompensated_failure'::text, 'cancelled'::text])))
);

CREATE TABLE cpk_execution_command_receipts (
    run_id text NOT NULL,
    idempotency_key text NOT NULL,
    intent_fingerprint text NOT NULL,
    worker_id text NOT NULL,
    authority_scopes jsonb NOT NULL,
    claim_generation bigint NOT NULL,
    max_effects text NOT NULL,
    admitted_at timestamp with time zone NOT NULL,
    initial_run jsonb NOT NULL,
    receipt_status text NOT NULL,
    completed_at timestamp with time zone,
    result jsonb,
    managed_intent jsonb,
    diagnostic jsonb,
    CONSTRAINT cpk_execution_command_receipts_diagnostic_check CHECK (((diagnostic IS NULL) OR ((receipt_status = 'incomplete'::text) AND (jsonb_typeof(diagnostic) = 'object'::text) AND (octet_length((diagnostic)::text) <= 1024)))),
    CONSTRAINT cpk_execution_command_receipts_managed_intent_check CHECK (((managed_intent IS NULL) OR ((jsonb_typeof(managed_intent) = 'object'::text) AND (octet_length((managed_intent)::text) <= 8192)))),
    CONSTRAINT cpk_execution_command_receipts_idempotency_key_check CHECK (((char_length(idempotency_key) >= 1) AND (char_length(idempotency_key) <= 200))),
    CONSTRAINT cpk_execution_command_receipts_intent_fingerprint_check CHECK (((intent_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_execution_command_receipts_worker_id_check CHECK (((char_length(worker_id) >= 1) AND (char_length(worker_id) <= 512))),
    CONSTRAINT cpk_execution_command_receipts_authority_scopes_check CHECK (((jsonb_typeof(authority_scopes) = 'array'::text) AND (jsonb_array_length(authority_scopes) >= 1) AND (jsonb_array_length(authority_scopes) <= 39) AND (octet_length((authority_scopes)::text) <= 2048))),
    CONSTRAINT cpk_execution_command_receipts_claim_generation_check CHECK (((claim_generation >= 1) AND (claim_generation <= 9223372036854775807))),
    CONSTRAINT cpk_execution_command_receipts_max_effects_check CHECK (((max_effects COLLATE "C") ~ '^[1-9][0-9]*$'::text)),
    CONSTRAINT cpk_execution_command_receipts_initial_run_check CHECK (((jsonb_typeof(initial_run) = 'object'::text) AND (octet_length((initial_run)::text) <= 16384))),
    CONSTRAINT cpk_execution_command_receipts_status_check CHECK ((receipt_status = ANY (ARRAY['incomplete'::text, 'completed'::text]))),
    CONSTRAINT cpk_execution_command_receipts_result_check CHECK (((result IS NULL) OR ((jsonb_typeof(result) = 'object'::text) AND (octet_length((result)::text) <= 16384)))),
    CONSTRAINT cpk_execution_command_receipts_shape_check CHECK ((((receipt_status = 'incomplete'::text) AND (completed_at IS NULL) AND (result IS NULL)) OR ((receipt_status = 'completed'::text) AND (completed_at IS NOT NULL) AND (result IS NOT NULL))))
);

CREATE TABLE cpk_failed_run_compensations (
    program_id text NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    run_id text NOT NULL,
    plan_id text NOT NULL,
    session_id text NOT NULL,
    action_id text NOT NULL,
    event_id text NOT NULL,
    actor_id text NOT NULL,
    reason text NOT NULL,
    source_failure jsonb NOT NULL,
    authority_reference_fingerprint text NOT NULL,
    command_fingerprint text NOT NULL,
    evidence_fingerprint text NOT NULL,
    program_fingerprint text NOT NULL,
    program_preimage bytea NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT cpk_failed_run_compensations_identity_check CHECK (((program_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_failed_run_compensations_reason_check CHECK ((reason = 'post-effect-failure'::text)),
    CONSTRAINT cpk_failed_run_compensations_fingerprint_check CHECK (((authority_reference_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (command_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (evidence_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (program_fingerprint ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT cpk_failed_run_compensations_preimage_check CHECK (((octet_length(program_preimage) >= 1) AND (octet_length(program_preimage) <= 1048576)))
);

CREATE TABLE cpk_failed_run_compensation_steps (
    program_id text NOT NULL,
    position integer NOT NULL,
    source_run_id text NOT NULL,
    source_activity_id text NOT NULL,
    source_attempt integer NOT NULL,
    source_request_fingerprint text NOT NULL,
    source_outcome_fingerprint text NOT NULL,
    source_completion_event_id text NOT NULL,
    source_completion_ordinal integer NOT NULL,
    operation jsonb NOT NULL,
    material_source text NOT NULL,
    CONSTRAINT cpk_failed_run_compensation_steps_position_check CHECK ((position > 0)),
    CONSTRAINT cpk_failed_run_compensation_steps_identity_check CHECK (((source_attempt > 0) AND ((source_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((source_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_failed_run_compensation_steps_fingerprint_check CHECK (((source_request_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (source_outcome_fingerprint ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT cpk_failed_run_compensation_steps_completion_check CHECK ((source_completion_ordinal > 0)),
    CONSTRAINT cpk_failed_run_compensation_steps_material_source_check CHECK ((material_source = ANY (ARRAY['base-graph'::text, 'desired-graph'::text])))
);

CREATE TABLE cpk_failed_run_compensation_attempt_bindings (
    program_id text NOT NULL,
    position integer NOT NULL,
    source_run_id text NOT NULL,
    source_activity_id text NOT NULL,
    source_attempt integer NOT NULL,
    inverse_run_id text NOT NULL,
    inverse_activity_id text NOT NULL,
    inverse_attempt integer NOT NULL,
    CONSTRAINT cpk_failed_run_compensation_attempt_bindings_identity_check CHECK (((position > 0) AND (source_attempt > 0) AND (source_attempt < 2147483647) AND (inverse_attempt = (source_attempt + 1)) AND (inverse_run_id = source_run_id) AND (inverse_activity_id = source_activity_id)))
);

CREATE TABLE cpk_effect_attempt_intents (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    request_fingerprint text NOT NULL,
    original_event_id text NOT NULL,
    original_event_run_id text NOT NULL,
    original_event_ordinal integer NOT NULL,
    preimage bytea NOT NULL,
    CONSTRAINT cpk_effect_attempt_intents_identity_check CHECK (((attempt > 0) AND ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_effect_attempt_intents_ownership_check CHECK ((original_event_run_id = run_id)),
    CONSTRAINT cpk_effect_attempt_intents_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_effect_attempt_intents_preimage_check CHECK (((octet_length(preimage) >= 1) AND (octet_length(preimage) <= 1048576)))
);

CREATE TABLE cpk_effect_attempts (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    request_fingerprint text NOT NULL,
    fence_worker_id text NOT NULL,
    fence_generation bigint NOT NULL,
    status text NOT NULL,
    outcome_fingerprint text,
    prior_run_id text,
    prior_activity_id text,
    prior_attempt integer,
    recovery_decision_id text,
    recovery_resolution text,
    recovery_uncertain_fingerprint text,
    recovery_evidence_fingerprint text,
    original_event_id text NOT NULL,
    original_event_run_id text NOT NULL,
    original_event_ordinal integer NOT NULL,
    latest_event_id text NOT NULL,
    latest_event_run_id text NOT NULL,
    latest_event_ordinal integer NOT NULL,
    CONSTRAINT cpk_effect_attempts_identity_check CHECK (((attempt > 0) AND ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_effect_attempts_fence_check CHECK (((fence_generation > 0) AND (char_length(fence_worker_id) >= 1) AND (char_length(fence_worker_id) <= 256))),
    CONSTRAINT cpk_effect_attempts_fingerprint_check CHECK (((request_fingerprint ~ '^[0-9a-f]{64}$'::text) AND ((outcome_fingerprint IS NULL) OR (outcome_fingerprint ~ '^[0-9a-f]{64}$'::text)) AND ((recovery_uncertain_fingerprint IS NULL) OR (recovery_uncertain_fingerprint ~ '^[0-9a-f]{64}$'::text)) AND ((recovery_evidence_fingerprint IS NULL) OR (recovery_evidence_fingerprint ~ '^[0-9a-f]{64}$'::text)))),
    CONSTRAINT cpk_effect_attempts_prior_check CHECK ((((prior_run_id IS NULL) AND (prior_activity_id IS NULL) AND (prior_attempt IS NULL) AND (attempt = 1)) OR ((prior_run_id IS NOT NULL) AND (prior_activity_id IS NOT NULL) AND (prior_attempt IS NOT NULL) AND (prior_run_id = run_id) AND (prior_activity_id = activity_id) AND (prior_attempt = (attempt - 1)) AND (attempt > 1)))),
    CONSTRAINT cpk_effect_attempts_state_check CHECK (((status = ANY (ARRAY['started'::text, 'succeeded'::text, 'failed'::text, 'unsupported'::text, 'uncertain'::text, 'not_ready'::text, 'abandoned'::text])) AND (((status = 'started'::text) AND (outcome_fingerprint IS NULL)) OR ((status <> 'started'::text) AND (outcome_fingerprint IS NOT NULL))))),
    CONSTRAINT cpk_effect_attempts_recovery_check CHECK ((((recovery_decision_id IS NULL) AND (recovery_resolution IS NULL) AND (recovery_uncertain_fingerprint IS NULL) AND (recovery_evidence_fingerprint IS NULL) AND (status <> 'abandoned'::text)) OR ((recovery_decision_id IS NOT NULL) AND (recovery_resolution IS NOT NULL) AND (char_length(recovery_decision_id) >= 1) AND (char_length(recovery_decision_id) <= 256) AND (((recovery_resolution = 'succeeded'::text) AND (status = 'succeeded'::text)) OR ((recovery_resolution = 'failed'::text) AND (status = 'failed'::text)) OR ((recovery_resolution = 'abandoned'::text) AND (status = 'abandoned'::text))) AND (recovery_uncertain_fingerprint IS NOT NULL) AND (recovery_evidence_fingerprint IS NOT NULL) AND (outcome_fingerprint = recovery_evidence_fingerprint)))),
    CONSTRAINT cpk_effect_attempts_event_progression_check CHECK (((original_event_run_id = run_id) AND (latest_event_run_id = run_id) AND (original_event_ordinal > 0) AND (latest_event_ordinal > 0) AND (char_length(original_event_id) >= 1) AND (char_length(original_event_id) <= 512) AND (char_length(latest_event_id) >= 1) AND (char_length(latest_event_id) <= 512) AND (((status = 'started'::text) AND ((latest_event_id, latest_event_run_id, latest_event_ordinal) = (original_event_id, original_event_run_id, original_event_ordinal))) OR ((status <> 'started'::text) AND (latest_event_ordinal > original_event_ordinal)))))
);

CREATE TABLE cpk_effect_attempt_outcomes (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    profile text NOT NULL,
    preimage bytea NOT NULL,
    request_fingerprint text NOT NULL,
    fence_worker_id text NOT NULL,
    fence_generation bigint NOT NULL,
    status text NOT NULL,
    outcome_fingerprint text NOT NULL,
    prior_run_id text,
    prior_activity_id text,
    prior_attempt integer,
    original_event_id text NOT NULL,
    original_event_run_id text NOT NULL,
    original_event_ordinal integer NOT NULL,
    direct_event_id text NOT NULL,
    direct_event_run_id text NOT NULL,
    direct_event_ordinal integer NOT NULL,
    observation_count integer NOT NULL,
    CONSTRAINT cpk_effect_attempt_outcomes_identity_check CHECK (((attempt > 0) AND ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_effect_attempt_outcomes_fence_check CHECK (((fence_generation > 0) AND (char_length(fence_worker_id) >= 1) AND (char_length(fence_worker_id) <= 256))),
    CONSTRAINT cpk_effect_attempt_outcomes_profile_check CHECK ((profile = ANY (ARRAY['execution-result'::text, 'provider-observation'::text, 'native-connection'::text]))),
    CONSTRAINT cpk_effect_attempt_outcomes_preimage_check CHECK (((octet_length(preimage) >= 1) AND (octet_length(preimage) <= 8192))),
    CONSTRAINT cpk_effect_attempt_outcomes_fingerprint_check CHECK (((request_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (outcome_fingerprint ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT cpk_effect_attempt_outcomes_prior_check CHECK ((((attempt = 1) AND (prior_run_id IS NULL) AND (prior_activity_id IS NULL) AND (prior_attempt IS NULL)) OR ((attempt > 1) AND (prior_run_id IS NOT NULL) AND (prior_activity_id IS NOT NULL) AND (prior_attempt IS NOT NULL) AND (prior_run_id = run_id) AND (prior_activity_id = activity_id) AND (prior_attempt = (attempt - 1))))),
    CONSTRAINT cpk_effect_attempt_outcomes_state_check CHECK ((((profile = 'native-connection'::text) AND (status = ANY (ARRAY['succeeded'::text, 'not_ready'::text])) AND (observation_count = 0)) OR ((profile <> 'native-connection'::text) AND (status = ANY (ARRAY['succeeded'::text, 'failed'::text, 'unsupported'::text, 'uncertain'::text]))))),
    CONSTRAINT cpk_effect_attempt_outcomes_event_progression_check CHECK (((original_event_run_id = run_id) AND (direct_event_run_id = run_id) AND (original_event_ordinal > 0) AND (direct_event_ordinal > original_event_ordinal) AND (char_length(original_event_id) >= 1) AND (char_length(original_event_id) <= 512) AND (char_length(direct_event_id) >= 1) AND (char_length(direct_event_id) <= 512))),
    CONSTRAINT cpk_effect_attempt_outcomes_observation_count_check CHECK (((observation_count >= 0) AND (observation_count <= 8192)))
);

CREATE TABLE cpk_effect_attempt_outcome_observations (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    observation_count integer NOT NULL,
    position integer NOT NULL,
    observation_id text NOT NULL,
    CONSTRAINT cpk_effect_attempt_outcome_observations_position_check CHECK (((position >= 0) AND (position < observation_count)))
);

CREATE TABLE cpk_approval_decisions (
    decision_id text NOT NULL,
    request_id text NOT NULL,
    actor_id text NOT NULL,
    decision text NOT NULL,
    scope text NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    comment text,
    idempotency_key text,
    intent_fingerprint text,
    CONSTRAINT cpk_approval_decisions_kind_check CHECK ((decision = ANY (ARRAY['approved'::text, 'rejected'::text]))),
    CONSTRAINT cpk_approval_decisions_scope_check CHECK ((scope = ANY (ARRAY['hub:instance:create'::text, 'hub:instance:read'::text, 'instance:workspace:read'::text, 'instance:workspace:edit'::text, 'plan:request'::text, 'plan:approve'::text, 'plan:approve-destructive'::text, 'plan:execute'::text, 'execution:operate'::text, 'runtime-authority:register'::text, 'runtime-authority:read'::text, 'runtime-authority:revoke'::text, 'runtime-authority:use'::text, 'runtime-authority-delivery:register'::text, 'runtime-authority-delivery:read'::text, 'runtime-authority-delivery:revoke'::text, 'ingress-authority:register'::text, 'ingress-authority:read'::text, 'ingress-authority:revoke'::text, 'ingress-authority:use'::text, 'secret-provider:register'::text, 'secret-provider:read'::text, 'secret-provider:use'::text, 'secret-provider:revoke'::text, 'delegation-key:generate'::text, 'delegation-key:register'::text, 'delegation-key:read'::text, 'delegation-key:activate'::text, 'delegation-key:retire'::text, 'delegation-key:revoke'::text, 'delegation-key:use'::text, 'delegation-key:rotate'::text, 'delegation-key:rotate-approve'::text, 'gateway-probe:use'::text])))
);

CREATE TABLE cpk_approval_requests (
    request_id text NOT NULL,
    session_id text NOT NULL,
    plan_id text,
    rotation_id text,
    subject_kind text NOT NULL,
    subject_payload jsonb NOT NULL,
    review_digest text NOT NULL,
    requested_by text NOT NULL,
    requested_at timestamp with time zone NOT NULL,
    required_scope text NOT NULL,
    max_risk text NOT NULL,
    destructive boolean NOT NULL,
    comment text,
    idempotency_key text,
    intent_fingerprint text,
    CONSTRAINT cpk_approval_requests_review_digest_check CHECK (((review_digest COLLATE "C") ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_approval_requests_risk_check CHECK ((max_risk = ANY (ARRAY['informational'::text, 'low'::text, 'medium'::text, 'high'::text, 'critical'::text]))),
    CONSTRAINT cpk_approval_requests_scope_check CHECK ((required_scope = ANY (ARRAY['hub:instance:create'::text, 'hub:instance:read'::text, 'instance:workspace:read'::text, 'instance:workspace:edit'::text, 'plan:request'::text, 'plan:approve'::text, 'plan:approve-destructive'::text, 'plan:execute'::text, 'execution:operate'::text, 'runtime-authority:register'::text, 'runtime-authority:read'::text, 'runtime-authority:revoke'::text, 'runtime-authority:use'::text, 'runtime-authority-delivery:register'::text, 'runtime-authority-delivery:read'::text, 'runtime-authority-delivery:revoke'::text, 'ingress-authority:register'::text, 'ingress-authority:read'::text, 'ingress-authority:revoke'::text, 'ingress-authority:use'::text, 'secret-provider:register'::text, 'secret-provider:read'::text, 'secret-provider:use'::text, 'secret-provider:revoke'::text, 'delegation-key:generate'::text, 'delegation-key:register'::text, 'delegation-key:read'::text, 'delegation-key:activate'::text, 'delegation-key:retire'::text, 'delegation-key:revoke'::text, 'delegation-key:use'::text, 'delegation-key:rotate'::text, 'delegation-key:rotate-approve'::text, 'gateway-probe:use'::text]))),
    CONSTRAINT cpk_approval_requests_subject_identity_check CHECK ((((subject_kind = 'activity-plan'::text) AND (plan_id IS NOT NULL) AND (rotation_id IS NULL)) OR ((subject_kind = 'gateway-key-rotation'::text) AND (plan_id IS NULL) AND (rotation_id IS NOT NULL)))),
    CONSTRAINT cpk_approval_requests_subject_kind_check CHECK ((subject_kind = ANY (ARRAY['activity-plan'::text, 'gateway-key-rotation'::text])))
);

CREATE TABLE cpk_cloudflare_ingress_resources (
    workspace_id text NOT NULL,
    runtime_id text NOT NULL,
    ingress_id text NOT NULL,
    epoch integer DEFAULT 1 NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    authority_ref text NOT NULL,
    provider_kind text NOT NULL,
    tunnel_name text NOT NULL,
    tunnel_id text NOT NULL,
    dns_record_id text NOT NULL,
    hostname text NOT NULL,
    zone_id text NOT NULL,
    lifecycle text NOT NULL,
    created_at timestamp(6) with time zone NOT NULL,
    observed_at timestamp(6) with time zone NOT NULL,
    source_run_id text NOT NULL,
    source_activity_id text NOT NULL,
    source_event_id text NOT NULL,
    removed_at timestamp(6) with time zone,
    removed_by_run_id text,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_cloudflare_ingress_resources_authority_ref_check CHECK ((authority_ref ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_cloudflare_ingress_resources_epoch_check CHECK ((epoch > 0)),
    CONSTRAINT cpk_cloudflare_ingress_resources_lifecycle_check CHECK ((lifecycle = ANY (ARRAY['ephemeral'::text, 'retained'::text, 'external'::text]))),
    CONSTRAINT cpk_cloudflare_ingress_resources_metadata_shape_check CHECK ((jsonb_typeof(metadata) = 'object'::text)),
    CONSTRAINT cpk_cloudflare_ingress_resources_provider_kind_check CHECK ((provider_kind = 'cloudflare'::text)),
    CONSTRAINT cpk_cloudflare_ingress_resources_removed_by_run_id_check CHECK (((removed_by_run_id IS NULL) OR ((removed_by_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_cloudflare_ingress_resources_removed_evidence_check CHECK ((((status = 'removed'::text) AND (removed_at IS NOT NULL) AND (removed_by_run_id IS NOT NULL)) OR ((status <> 'removed'::text) AND (removed_at IS NULL) AND (removed_by_run_id IS NULL)))),
    CONSTRAINT cpk_cloudflare_ingress_resources_source_run_id_check CHECK (((source_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_cloudflare_ingress_resources_status_check CHECK ((status = ANY (ARRAY['allocating'::text, 'active'::text, 'removing'::text, 'removed'::text, 'uncertain'::text, 'orphaned'::text])))
);

CREATE TABLE cpk_delegation_signing_keys (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    purpose text NOT NULL,
    issuer text NOT NULL,
    key_id text NOT NULL,
    algorithm text NOT NULL,
    public_key_pem text NOT NULL,
    public_fingerprint_sha256 text NOT NULL,
    private_key_reference text NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    activated_by text,
    activated_at timestamp(6) with time zone,
    retired_by text,
    retired_at timestamp(6) with time zone,
    revoked_by text,
    revoked_at timestamp(6) with time zone,
    CONSTRAINT cpk_delegation_signing_keys_activation_evidence_check CHECK (((activated_by IS NULL) = (activated_at IS NULL))),
    CONSTRAINT cpk_delegation_signing_keys_algorithm_check CHECK ((algorithm = 'ed25519'::text)),
    CONSTRAINT cpk_delegation_signing_keys_fingerprint_check CHECK ((public_fingerprint_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_delegation_signing_keys_issuer_check CHECK ((issuer ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_delegation_signing_keys_key_id_check CHECK ((key_id ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_delegation_signing_keys_private_reference_check CHECK ((private_key_reference ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_delegation_signing_keys_purpose_check CHECK ((purpose = ANY (ARRAY['gateway-probe'::text, 'workload-node-control'::text, 'workload-node-control-surface-read'::text, 'gateway-node-control-transit'::text, 'workload-node-health-read'::text, 'gateway-node-health-read-transit'::text, 'workload-http-verification-sample'::text, 'gateway-http-verification-sample-transit'::text]))),
    CONSTRAINT cpk_delegation_signing_keys_registration_check CHECK ((registration_id ~ '^dkey_[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_delegation_signing_keys_retirement_evidence_check CHECK (((retired_by IS NULL) = (retired_at IS NULL))),
    CONSTRAINT cpk_delegation_signing_keys_revocation_evidence_check CHECK (((revoked_by IS NULL) = (revoked_at IS NULL))),
    CONSTRAINT cpk_delegation_signing_keys_status_check CHECK ((status = ANY (ARRAY['verify-only'::text, 'active'::text, 'retired'::text, 'revoked'::text])))
);

CREATE TABLE cpk_execution_requests (
    request_id text NOT NULL,
    workspace_id text NOT NULL,
    session_id text NOT NULL,
    plan_id text NOT NULL,
    status text NOT NULL,
    requested_by text NOT NULL,
    requested_at timestamp with time zone NOT NULL,
    approval_request_id text NOT NULL,
    approval_decision_id text NOT NULL,
    idempotency_key text NOT NULL,
    intent_fingerprint text NOT NULL,
    claim_worker_id text,
    claim_generation bigint,
    claimed_at timestamp with time zone,
    lease_expires_at timestamp with time zone,
    receiver_scope_count integer NOT NULL,
    receiver_scope_digest text NOT NULL,
    CONSTRAINT cpk_execution_requests_receiver_scope_count_check CHECK (((receiver_scope_count >= 0) AND (receiver_scope_count <= 1024))),
    CONSTRAINT cpk_execution_requests_receiver_scope_digest_check CHECK (((receiver_scope_digest COLLATE "C") ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_execution_requests_claim_check CHECK ((((status = 'claimed'::text) AND (claim_worker_id IS NOT NULL) AND (claim_generation IS NOT NULL) AND (claimed_at IS NOT NULL) AND (lease_expires_at IS NOT NULL)) OR ((status <> 'claimed'::text) AND (claim_worker_id IS NULL) AND (claim_generation IS NULL) AND (claimed_at IS NULL) AND (lease_expires_at IS NULL)))),
    CONSTRAINT cpk_execution_requests_claim_generation_check CHECK (((claim_generation >= 1) AND (claim_generation <= 9223372036854775807))),
    CONSTRAINT cpk_execution_requests_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'claimed'::text, 'cancelled'::text, 'abandoned'::text])))
);

CREATE TABLE cpk_gateway_key_rotation_deployments (
    rotation_id text NOT NULL,
    phase text NOT NULL,
    status text NOT NULL,
    session_id text NOT NULL,
    plan_id text NOT NULL,
    approval_request_id text NOT NULL,
    approval_decision_id text NOT NULL,
    execution_request_id text NOT NULL,
    run_id text NOT NULL,
    base_authored_graph_id text NOT NULL,
    base_realized_projection_id text NOT NULL,
    desired_authored_graph_id text NOT NULL,
    desired_realized_projection_id text NOT NULL,
    desired_revision integer NOT NULL,
    prepared_at timestamp(6) with time zone NOT NULL,
    accepted_current_graph_id text,
    accepted_current_projection_id text,
    accepted_at timestamp(6) with time zone,
    CONSTRAINT cpk_gateway_key_rotation_deployments_acceptance_check CHECK ((((status = 'accepted'::text) AND (accepted_current_graph_id IS NOT NULL) AND (accepted_current_projection_id IS NOT NULL) AND (accepted_at IS NOT NULL)) OR ((status = 'prepared'::text) AND (accepted_current_graph_id IS NULL) AND (accepted_current_projection_id IS NULL) AND (accepted_at IS NULL)))),
    CONSTRAINT cpk_gateway_key_rotation_deployments_phase_check CHECK ((phase = ANY (ARRAY['overlap'::text, 'retirement'::text]))),
    CONSTRAINT cpk_gateway_key_rotation_deployments_revision_check CHECK ((desired_revision >= 0)),
    CONSTRAINT cpk_gateway_key_rotation_deployments_run_id_check CHECK (((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_gateway_key_rotation_deployments_status_check CHECK ((status = ANY (ARRAY['prepared'::text, 'accepted'::text])))
);

CREATE TABLE cpk_gateway_key_rotation_revocations (
    rotation_id text NOT NULL,
    provider_registration_id text NOT NULL,
    secret_reference text NOT NULL,
    provider_version_id text NOT NULL,
    provider_version_number integer NOT NULL,
    revocation_id text NOT NULL,
    correlation_id text NOT NULL,
    action_digest text NOT NULL,
    prepared_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_gateway_key_rotation_revocations_digest_check CHECK ((action_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_gateway_key_rotation_revocations_reference_check CHECK ((secret_reference ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_gateway_key_rotation_revocations_version_check CHECK ((provider_version_number > 0))
);

CREATE TABLE cpk_gateway_key_rotation_transitions (
    rotation_id text NOT NULL,
    transition_id text NOT NULL,
    from_status text NOT NULL,
    to_status text NOT NULL,
    from_version integer NOT NULL,
    to_version integer NOT NULL,
    transition_fingerprint text NOT NULL,
    advanced_by text NOT NULL,
    advanced_at timestamp(6) with time zone NOT NULL,
    failure_code text,
    CONSTRAINT cpk_gateway_key_rotation_transitions_fingerprint_check CHECK ((transition_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_gateway_key_rotation_transitions_from_status_check CHECK ((from_status = ANY (ARRAY['requested'::text, 'awaiting-approval'::text, 'approved'::text, 'generation-prepared'::text, 'key-generated'::text, 'overlap-deploying'::text, 'overlap-ready'::text, 'new-key-active'::text, 'draining-old-grants'::text, 'retirement-deploying'::text, 'retirement-ready'::text, 'old-key-retired'::text, 'revocation-prepared'::text, 'completed'::text, 'blocked'::text, 'rejected'::text]))),
    CONSTRAINT cpk_gateway_key_rotation_transitions_to_status_check CHECK ((to_status = ANY (ARRAY['requested'::text, 'awaiting-approval'::text, 'approved'::text, 'generation-prepared'::text, 'key-generated'::text, 'overlap-deploying'::text, 'overlap-ready'::text, 'new-key-active'::text, 'draining-old-grants'::text, 'retirement-deploying'::text, 'retirement-ready'::text, 'old-key-retired'::text, 'revocation-prepared'::text, 'completed'::text, 'blocked'::text, 'rejected'::text]))),
    CONSTRAINT cpk_gateway_key_rotation_transitions_version_check CHECK (((from_version > 0) AND (to_version = (from_version + 1))))
);

CREATE TABLE cpk_gateway_key_rotations (
    rotation_id text NOT NULL,
    workspace_id text NOT NULL,
    gateway_node_id text NOT NULL,
    purpose text NOT NULL,
    issuer text NOT NULL,
    old_key_id text NOT NULL,
    new_secret_reference text NOT NULL,
    key_generation_correlation text NOT NULL,
    maximum_grant_lifetime_seconds integer NOT NULL,
    clock_skew_seconds integer NOT NULL,
    correlation_id text NOT NULL,
    requested_by text NOT NULL,
    requested_at timestamp(6) with time zone NOT NULL,
    intent_fingerprint text NOT NULL,
    status text NOT NULL,
    version integer NOT NULL,
    approval_request_id text,
    approval_decision_id text,
    generation_provider_registration_id text,
    generation_action_digest text,
    new_key_id text,
    new_secret_version_id text,
    new_secret_version_number integer,
    new_key_activated_at timestamp(6) with time zone,
    drain_deadline_epoch bigint,
    old_key_retired_at timestamp(6) with time zone,
    old_secret_revoked_at timestamp(6) with time zone,
    failure_code text,
    updated_by text,
    updated_at timestamp(6) with time zone,
    CONSTRAINT cpk_gateway_key_rotations_activation_check CHECK (((new_key_activated_at IS NULL) = (drain_deadline_epoch IS NULL))),
    CONSTRAINT cpk_gateway_key_rotations_failure_check CHECK (((status = ANY (ARRAY['blocked'::text, 'rejected'::text])) = (failure_code IS NOT NULL))),
    CONSTRAINT cpk_gateway_key_rotations_fingerprint_check CHECK ((intent_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_gateway_key_rotations_generation_checkpoint_check CHECK (((generation_provider_registration_id IS NULL) = (generation_action_digest IS NULL))),
    CONSTRAINT cpk_gateway_key_rotations_generation_digest_check CHECK (((generation_action_digest IS NULL) OR ((generation_action_digest COLLATE "C") ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT cpk_gateway_key_rotations_generation_provider_check CHECK (((generation_provider_registration_id IS NULL) OR ((octet_length(generation_provider_registration_id) BETWEEN 1 AND 200) AND ((generation_provider_registration_id COLLATE "C") ~ '^[A-Za-z0-9]'::text) AND ((generation_provider_registration_id COLLATE "C") !~ '[^A-Za-z0-9._:-]'::text)))),
    CONSTRAINT cpk_gateway_key_rotations_lifetime_check CHECK (((maximum_grant_lifetime_seconds >= 1) AND (maximum_grant_lifetime_seconds <= 300))),
    CONSTRAINT cpk_gateway_key_rotations_purpose_check CHECK ((purpose = ANY (ARRAY['gateway-probe'::text, 'workload-node-control'::text, 'workload-node-control-surface-read'::text, 'gateway-node-control-transit'::text]))),
    CONSTRAINT cpk_gateway_key_rotations_retirement_check CHECK (((old_secret_revoked_at IS NULL) OR (old_key_retired_at IS NOT NULL))),
    CONSTRAINT cpk_gateway_key_rotations_secret_version_check CHECK ((((new_key_id IS NULL) = (new_secret_version_id IS NULL)) AND ((new_secret_version_id IS NULL) = (new_secret_version_number IS NULL)))),
    CONSTRAINT cpk_gateway_key_rotations_skew_check CHECK (((clock_skew_seconds >= 0) AND (clock_skew_seconds <= 60))),
    CONSTRAINT cpk_gateway_key_rotations_status_check CHECK ((status = ANY (ARRAY['requested'::text, 'awaiting-approval'::text, 'approved'::text, 'generation-prepared'::text, 'key-generated'::text, 'overlap-deploying'::text, 'overlap-ready'::text, 'new-key-active'::text, 'draining-old-grants'::text, 'retirement-deploying'::text, 'retirement-ready'::text, 'old-key-retired'::text, 'revocation-prepared'::text, 'completed'::text, 'blocked'::text, 'rejected'::text]))),
    CONSTRAINT cpk_gateway_key_rotations_version_check CHECK ((version > 0))
);

CREATE TABLE cpk_gateway_probe_attempts (
    probe_id text NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    actor_id text NOT NULL,
    current_graph_id text NOT NULL,
    gateway_node_id text NOT NULL,
    gateway_runtime_id text NOT NULL,
    access_path text DEFAULT 'runtime-private'::text NOT NULL,
    probe_kind text NOT NULL,
    target_id text NOT NULL,
    request_digest text NOT NULL,
    issuer text NOT NULL,
    key_id text NOT NULL,
    audience text NOT NULL,
    grant_jti text NOT NULL,
    issued_at bigint NOT NULL,
    expires_at bigint NOT NULL,
    status text NOT NULL,
    requested_at timestamp(6) with time zone NOT NULL,
    intent_fingerprint text NOT NULL,
    completed_at timestamp(6) with time zone,
    result_code text,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_gateway_probe_access_path_check CHECK ((access_path = ANY (ARRAY['runtime-private'::text, 'named-public-ingress'::text]))),
    CONSTRAINT cpk_gateway_probe_completion_check CHECK ((((status = 'intended'::text) AND (completed_at IS NULL) AND (result_code IS NULL)) OR ((status <> 'intended'::text) AND (completed_at IS NOT NULL) AND (result_code IS NOT NULL)))),
    CONSTRAINT cpk_gateway_probe_digest_check CHECK ((request_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_gateway_probe_kind_check CHECK ((probe_kind = ANY (ARRAY['http-status'::text, 'postgres-select-one'::text]))),
    CONSTRAINT cpk_gateway_probe_status_check CHECK ((status = ANY (ARRAY['intended'::text, 'succeeded'::text, 'rejected'::text, 'failed'::text]))),
    CONSTRAINT cpk_gateway_probe_time_check CHECK (((issued_at >= 0) AND (expires_at > issued_at)))
);

CREATE TABLE cpk_generated_ingress_secret_references (
    workspace_id text NOT NULL,
    purpose text NOT NULL,
    secret_ref text NOT NULL,
    recorded_at timestamp(6) with time zone NOT NULL,
    source_run_id text NOT NULL,
    source_activity_id text NOT NULL,
    source_event_id text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_generated_ingress_secret_references_metadata_shape_check CHECK ((jsonb_typeof(metadata) = 'object'::text)),
    CONSTRAINT cpk_generated_ingress_secret_references_purpose_check CHECK ((purpose = 'cloudflared-tunnel-token'::text)),
    CONSTRAINT cpk_generated_ingress_secret_references_ref_check CHECK ((secret_ref ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_generated_ingress_secret_references_source_run_id_check CHECK (((source_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))
);

CREATE TABLE cpk_graph_versions (
    graph_id text NOT NULL,
    workspace_id text NOT NULL,
    version integer NOT NULL,
    graph_descriptor jsonb NOT NULL,
    created_by text NOT NULL,
    created_at timestamp(6) with time zone NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_graph_versions_version_check CHECK ((version > 0))
);

CREATE TABLE cpk_image_pull_authorities (
    authority_id text NOT NULL,
    workspace_id text NOT NULL,
    authority jsonb NOT NULL,
    registry text NOT NULL,
    repository text,
    credential_reference text NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_image_pull_authorities_reference_check CHECK ((credential_reference ~~ 'secret://%'::text)),
    CONSTRAINT cpk_image_pull_authorities_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text])))
);

CREATE TABLE cpk_ingress_authorities (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    authority_ref text NOT NULL,
    provider_kind text NOT NULL,
    authority jsonb NOT NULL,
    credential_references jsonb DEFAULT '{}'::jsonb NOT NULL,
    allowed_hostname_pattern text NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_ingress_authorities_authority_shape_check CHECK ((jsonb_typeof(authority) = 'object'::text)),
    CONSTRAINT cpk_ingress_authorities_credential_shape_check CHECK ((jsonb_typeof(credential_references) = 'object'::text)),
    CONSTRAINT cpk_ingress_authorities_provider_kind_check CHECK ((provider_kind = 'cloudflare'::text)),
    CONSTRAINT cpk_ingress_authorities_reference_check CHECK ((authority_ref ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_ingress_authorities_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text])))
);

CREATE TABLE cpk_observations (
    observation_id text NOT NULL,
    workspace_id text NOT NULL,
    subject_id text NOT NULL,
    status text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    freshness text NOT NULL,
    graph_id text,
    probe_kind text,
    probe_outcome text,
    endpoint_context text,
    CONSTRAINT cpk_observations_correlation_check CHECK ((((graph_id IS NULL) AND (probe_kind IS NULL) AND (probe_outcome IS NULL)) OR ((graph_id IS NOT NULL) AND (probe_kind IS NOT NULL) AND (probe_outcome IS NOT NULL)))),
    CONSTRAINT cpk_observations_endpoint_context_check CHECK (((endpoint_context IS NULL) OR (endpoint_context = ANY (ARRAY['runtime-private'::text, 'host-local'::text, 'public'::text])))),
    CONSTRAINT cpk_observations_freshness_check CHECK ((freshness = ANY (ARRAY['fresh'::text, 'stale'::text]))),
    CONSTRAINT cpk_observations_probe_kind_check CHECK (((probe_kind IS NULL) OR (probe_kind = ANY (ARRAY['process'::text, 'transport'::text, 'application-health'::text, 'readiness'::text])))),
    CONSTRAINT cpk_observations_probe_outcome_check CHECK (((probe_outcome IS NULL) OR (probe_outcome = ANY (ARRAY['process-running'::text, 'process-stopped'::text, 'reachable'::text, 'refused'::text, 'timed-out'::text, 'healthy'::text, 'unhealthy'::text, 'malformed'::text, 'ready'::text, 'not-ready'::text, 'unknown'::text])))),
    CONSTRAINT cpk_observations_process_endpoint_check CHECK (((endpoint_context IS NULL) OR (probe_kind <> ALL (ARRAY['process'::text, 'readiness'::text])))),
    CONSTRAINT cpk_observations_status_check CHECK ((status = ANY (ARRAY['starting'::text, 'process_started'::text, 'reachable'::text, 'healthy'::text, 'unhealthy'::text, 'timed_out'::text, 'verified'::text, 'verification_failed'::text, 'unsupported'::text, 'rejected'::text, 'malformed'::text, 'unknown'::text])))
);

CREATE TABLE cpk_operation_actions (
    action_id text NOT NULL,
    session_id text NOT NULL,
    ordinal integer NOT NULL,
    action_type text NOT NULL,
    actor_id text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    idempotency_key text,
    intent_fingerprint text,
    CONSTRAINT cpk_operation_actions_ordinal_check CHECK ((ordinal > 0)),
    CONSTRAINT cpk_operation_actions_type_check CHECK ((action_type = ANY (ARRAY['create-workspace'::text, 'import-product-descriptor'::text, 'register-image-pull-authority'::text, 'register-runtime-authority'::text, 'revoke-runtime-authority'::text, 'register-runtime-authority-delivery'::text, 'revoke-runtime-authority-delivery'::text, 'register-ingress-authority'::text, 'revoke-ingress-authority'::text, 'register-secret-provider'::text, 'revoke-secret-provider'::text, 'register-secret-reference'::text, 'revoke-secret-reference'::text, 'register-delegation-key'::text, 'activate-delegation-key'::text, 'retire-delegation-key'::text, 'revoke-delegation-key'::text, 'start-operation-session'::text, 'close-operation-session'::text, 'cancel-operation-session'::text, 'record-operation-action'::text, 'set-desired-graph'::text, 'create-desired-topology-draft'::text, 'revise-desired-topology-draft'::text, 'select-desired-topology-draft'::text, 'delete-desired-topology-draft'::text, 'publish-desired-realized-projection'::text, 'request-activity-plan'::text, 'request-approval'::text, 'decide-approval'::text, 'request-gateway-probe'::text, 'admit-execution'::text, 'claim-run'::text, 'start-run'::text, 'pause-run'::text, 'resume-run'::text, 'complete-run'::text, 'fail-run'::text, 'begin-compensation'::text, 'complete-compensation'::text, 'fail-compensation'::text, 'cancel-run'::text, 'record-recovery-decision'::text, 'advance-current-graph'::text])))
);

CREATE INDEX cpk_operation_actions_current_graph_advancement ON cpk_operation_actions USING btree (session_id, (payload ->> 'run_id'::text), action_id) WHERE (action_type = 'advance-current-graph'::text);
CREATE INDEX cpk_operation_actions_receiver_cancel ON cpk_operation_actions USING btree (session_id, (payload ->> 'run_id'::text), action_id) WHERE (action_type = 'cancel-run'::text);

CREATE TABLE cpk_operation_sessions (
    session_id text NOT NULL,
    workspace_id text NOT NULL,
    actor_id text NOT NULL,
    title text NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    closed_at timestamp with time zone,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    idempotency_key text,
    intent_fingerprint text,
    CONSTRAINT cpk_operation_sessions_closed_check CHECK ((((status = 'open'::text) AND (closed_at IS NULL)) OR ((status = ANY (ARRAY['closed'::text, 'cancelled'::text])) AND (closed_at IS NOT NULL)))),
    CONSTRAINT cpk_operation_sessions_status_check CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text, 'cancelled'::text])))
);

CREATE TABLE cpk_node_control_attempts (
    attempt_id text NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    actor_subject text NOT NULL,
    current_graph_id text NOT NULL,
    current_realized_projection_id text NOT NULL,
    gateway_runtime_id text NOT NULL,
    transit_key_registration_id text NOT NULL,
    workload_key_registration_id text NOT NULL,
    transit_authorization_id text NOT NULL,
    workload_authorization_id text NOT NULL,
    transit_correlation_id text NOT NULL,
    workload_correlation_id text NOT NULL,
    request_bytes bytea NOT NULL,
    request_digest text NOT NULL,
    transit_grant_bytes bytea NOT NULL,
    transit_grant_digest text NOT NULL,
    workload_grant_bytes bytea NOT NULL,
    workload_grant_digest text NOT NULL,
    transit_issuer text NOT NULL,
    transit_key_id text NOT NULL,
    transit_jti text NOT NULL,
    workload_issuer text NOT NULL,
    workload_key_id text NOT NULL,
    workload_jti text NOT NULL,
    intended_at timestamp(6) with time zone NOT NULL,
    intent_fingerprint text NOT NULL,
    CONSTRAINT cpk_node_control_attempts_attempt_id_check CHECK (attempt_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_workspace_id_check CHECK (workspace_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_request_id_check CHECK (request_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_actor_subject_check CHECK (actor_subject ~ '^[a-z][a-z0-9._-]{0,127}$'),
    CONSTRAINT cpk_node_control_attempts_current_graph_id_check CHECK (current_graph_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_current_realized_projection_id_check CHECK (current_realized_projection_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_gateway_runtime_id_check CHECK (gateway_runtime_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_transit_key_registration_id_check CHECK (transit_key_registration_id ~ '^dkey_[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_workload_key_registration_id_check CHECK (workload_key_registration_id ~ '^dkey_[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_transit_authorization_id_check CHECK (transit_authorization_id ~ '^suse_[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_workload_authorization_id_check CHECK (workload_authorization_id ~ '^suse_[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_transit_correlation_id_check CHECK (transit_correlation_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_workload_correlation_id_check CHECK (workload_correlation_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_request_bytes_check CHECK (octet_length(request_bytes) BETWEEN 1 AND 16384),
    CONSTRAINT cpk_node_control_attempts_request_digest_check CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_transit_grant_bytes_check CHECK (octet_length(transit_grant_bytes) BETWEEN 1 AND 2834),
    CONSTRAINT cpk_node_control_attempts_transit_grant_digest_check CHECK (transit_grant_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_workload_grant_bytes_check CHECK (octet_length(workload_grant_bytes) BETWEEN 1 AND 2111),
    CONSTRAINT cpk_node_control_attempts_workload_grant_digest_check CHECK (workload_grant_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT cpk_node_control_attempts_transit_issuer_check CHECK (transit_issuer ~ '^[a-z][a-z0-9._-]{0,127}$'),
    CONSTRAINT cpk_node_control_attempts_transit_key_id_check CHECK (transit_key_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_transit_jti_check CHECK (transit_jti ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_workload_issuer_check CHECK (workload_issuer ~ '^[a-z][a-z0-9._-]{0,127}$'),
    CONSTRAINT cpk_node_control_attempts_workload_key_id_check CHECK (workload_key_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_workload_jti_check CHECK (workload_jti ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'),
    CONSTRAINT cpk_node_control_attempts_intent_fingerprint_check CHECK (intent_fingerprint ~ '^[0-9a-f]{64}$')
);

CREATE TABLE cpk_realized_graph_projections (
    projection_id text NOT NULL,
    workspace_id text NOT NULL,
    source_authored_graph_id text NOT NULL,
    projection_kind text NOT NULL,
    projection_key text NOT NULL,
    projection_digest text NOT NULL,
    graph_descriptor jsonb NOT NULL,
    created_by text NOT NULL,
    created_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_realized_graph_projection_digest_check CHECK ((projection_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_realized_graph_projection_kind_check CHECK ((projection_kind = ANY (ARRAY['identity'::text, 'delegation-verifier'::text])))
);

CREATE TABLE cpk_registered_products (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    product_reference jsonb NOT NULL,
    descriptor_sha256 text NOT NULL,
    descriptor_document jsonb NOT NULL,
    descriptor_content text NOT NULL,
    source jsonb NOT NULL,
    imported_by text NOT NULL,
    imported_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_registered_products_content_digest_check CHECK ((descriptor_sha256 = encode(sha256(convert_to(descriptor_content, 'UTF8'::name)), 'hex'::text))),
    CONSTRAINT cpk_registered_products_digest_check CHECK ((descriptor_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_registered_products_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text])))
);

CREATE TABLE cpk_runtime_authorities (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    authority_ref text NOT NULL,
    runtime_kind text NOT NULL,
    authority_kind text NOT NULL,
    authority jsonb NOT NULL,
    credential_references jsonb DEFAULT '{}'::jsonb NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_runtime_authorities_authority_kind_check CHECK ((authority_kind = ANY (ARRAY['local-docker-socket'::text, 'remote-docker-tls'::text]))),
    CONSTRAINT cpk_runtime_authorities_credential_shape_check CHECK ((jsonb_typeof(credential_references) = 'object'::text)),
    CONSTRAINT cpk_runtime_authorities_reference_check CHECK ((authority_ref ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_runtime_authorities_runtime_kind_check CHECK ((runtime_kind = ANY (ARRAY['docker'::text, 'external'::text, 'dry-run'::text, 'aws'::text, 'kubernetes'::text]))),
    CONSTRAINT cpk_runtime_authorities_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text])))
);

CREATE TABLE cpk_runtime_authority_deliveries (
    delivery_id text NOT NULL,
    workspace_id text NOT NULL,
    authority_ref text NOT NULL,
    delivery_kind text NOT NULL,
    delivery jsonb NOT NULL,
    secret_references jsonb DEFAULT '[]'::jsonb NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_runtime_authority_deliveries_delivery_shape_check CHECK ((jsonb_typeof(delivery) = 'object'::text)),
    CONSTRAINT cpk_runtime_authority_deliveries_reference_check CHECK ((authority_ref ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_runtime_authority_deliveries_secret_refs_shape_check CHECK ((jsonb_typeof(secret_references) = 'array'::text)),
    CONSTRAINT cpk_runtime_authority_deliveries_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text])))
);

CREATE TABLE cpk_secret_providers (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    provider_id text NOT NULL,
    provider_kind text NOT NULL,
    display_name text NOT NULL,
    endpoint_reference text NOT NULL,
    credential_reference text NOT NULL,
    allowed_reference_prefixes jsonb NOT NULL,
    allowed_intents jsonb NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    supersedes_registration_id text,
    revoked_by text,
    revoked_at timestamp(6) with time zone,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_secret_providers_credential_reference_check CHECK ((credential_reference ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_secret_providers_endpoint_reference_check CHECK ((endpoint_reference ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_secret_providers_id_check CHECK ((provider_id ~ '^[a-z][a-z0-9-]{0,62}$'::text)),
    CONSTRAINT cpk_secret_providers_intents_shape_check CHECK ((jsonb_typeof(allowed_intents) = 'array'::text)),
    CONSTRAINT cpk_secret_providers_kind_check CHECK ((provider_kind = 'control-plane-kit-secrets'::text)),
    CONSTRAINT cpk_secret_providers_metadata_shape_check CHECK ((jsonb_typeof(metadata) = 'object'::text)),
    CONSTRAINT cpk_secret_providers_prefixes_shape_check CHECK ((jsonb_typeof(allowed_reference_prefixes) = 'array'::text)),
    CONSTRAINT cpk_secret_providers_revocation_evidence_check CHECK ((((status = 'revoked'::text) AND (revoked_by IS NOT NULL) AND (revoked_at IS NOT NULL)) OR ((status <> 'revoked'::text) AND (revoked_by IS NULL) AND (revoked_at IS NULL)))),
    CONSTRAINT cpk_secret_providers_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text, 'superseded'::text])))
);

CREATE TABLE cpk_secret_references (
    registration_id text NOT NULL,
    workspace_id text NOT NULL,
    secret_reference text NOT NULL,
    provider_registration_id text NOT NULL,
    allowed_intents jsonb NOT NULL,
    admitted_by text NOT NULL,
    admitted_at timestamp(6) with time zone NOT NULL,
    status text NOT NULL,
    supersedes_registration_id text,
    revoked_by text,
    revoked_at timestamp(6) with time zone,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_secret_references_intents_shape_check CHECK ((jsonb_typeof(allowed_intents) = 'array'::text)),
    CONSTRAINT cpk_secret_references_metadata_shape_check CHECK ((jsonb_typeof(metadata) = 'object'::text)),
    CONSTRAINT cpk_secret_references_reference_check CHECK ((secret_reference ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_secret_references_revocation_evidence_check CHECK ((((status = 'revoked'::text) AND (revoked_by IS NOT NULL) AND (revoked_at IS NOT NULL)) OR ((status <> 'revoked'::text) AND (revoked_by IS NULL) AND (revoked_at IS NULL)))),
    CONSTRAINT cpk_secret_references_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text, 'superseded'::text])))
);

CREATE TABLE cpk_secret_use_authorizations (
    authorization_id text NOT NULL,
    workspace_id text NOT NULL,
    reference_registration_id text NOT NULL,
    provider_registration_id text NOT NULL,
    secret_reference text NOT NULL,
    use_intent text NOT NULL,
    actor_subject text NOT NULL,
    correlation_id text NOT NULL,
    requested_at timestamp(6) with time zone NOT NULL,
    intent_fingerprint text NOT NULL,
    operation_id text,
    session_id text,
    run_id text,
    activity_id text,
    effect_id text,
    probe_id text,
    authorization_kind text NOT NULL,
    selected_version_id text,
    request_fingerprint text,
    selection_fingerprint text,
    CONSTRAINT cpk_secret_use_authorizations_kind_check CHECK ((authorization_kind = ANY (ARRAY['operational'::text, 'consumer-version'::text]))),
    CONSTRAINT cpk_secret_use_authorizations_role_shape_check CHECK ((((authorization_kind = 'operational'::text) AND (selected_version_id IS NULL) AND (request_fingerprint IS NULL) AND (selection_fingerprint IS NULL)) OR ((authorization_kind = 'consumer-version'::text) AND (selected_version_id IS NOT NULL) AND (selected_version_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND (request_fingerprint IS NOT NULL) AND (request_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (selection_fingerprint IS NOT NULL) AND (selection_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (operation_id IS NOT NULL) AND (run_id IS NOT NULL) AND (activity_id IS NOT NULL) AND (effect_id IS NOT NULL) AND (probe_id IS NULL)))),
    CONSTRAINT cpk_secret_use_authorizations_activity_check CHECK (((activity_id IS NULL) OR (activity_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_secret_use_authorizations_actor_check CHECK ((actor_subject ~ '^[a-z][a-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_secret_use_authorizations_correlation_check CHECK ((correlation_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_secret_use_authorizations_effect_check CHECK (((effect_id IS NULL) OR (effect_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_secret_use_authorizations_fingerprint_check CHECK ((intent_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_secret_use_authorizations_id_check CHECK ((authorization_id ~ '^suse_[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_secret_use_authorizations_intent_check CHECK ((use_intent = ANY (ARRAY['application.control-token'::text, 'cloudflare.api-token'::text, 'cloudflare.tunnel-token'::text, 'docker.local-socket-access-marker'::text, 'docker.remote-tls.ca-certificate'::text, 'docker.remote-tls.client-certificate'::text, 'docker.remote-tls.client-key'::text, 'gateway.probe-signing-key'::text, 'oci.pull-credential'::text, 'postgres.password'::text, 'gateway.node-control-transit-signing-key'::text, 'workload.node-control-signing-key'::text, 'secrets.custody-root-key'::text, 'secrets.provider-credentials-document'::text, 'workload.node-health-read-signing-key'::text, 'gateway.node-health-read-transit-signing-key'::text, 'workload.http-verification-sample-signing-key'::text, 'gateway.http-verification-sample-transit-signing-key'::text]))),
    CONSTRAINT cpk_secret_use_authorizations_operation_check CHECK (((operation_id IS NULL) OR (operation_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_secret_use_authorizations_probe_check CHECK (((probe_id IS NULL) OR (probe_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_secret_use_authorizations_reference_check CHECK ((secret_reference ~ '^secret://[a-z][a-z0-9-]{0,62}/[A-Za-z0-9._/-]+$'::text)),
    CONSTRAINT cpk_secret_use_authorizations_run_check CHECK (((run_id IS NULL) OR ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_secret_use_authorizations_session_check CHECK (((session_id IS NULL) OR (session_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)))
);

CREATE TABLE cpk_workspaces (
    workspace_id text NOT NULL,
    name text NOT NULL,
    lifecycle text NOT NULL,
    current_graph_id text,
    desired_graph_id text,
    current_realized_projection_id text,
    desired_realized_projection_id text,
    desired_graph_revision bigint DEFAULT 0 NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cpk_workspaces_current_lineage_check CHECK (((current_graph_id IS NULL) = (current_realized_projection_id IS NULL))),
    CONSTRAINT cpk_workspaces_desired_graph_revision_check CHECK ((desired_graph_revision >= 0)),
    CONSTRAINT cpk_workspaces_desired_lineage_check CHECK (((desired_graph_id IS NULL) = (desired_realized_projection_id IS NULL))),
    CONSTRAINT cpk_workspaces_lifecycle_check CHECK ((lifecycle = ANY (ARRAY['created'::text, 'running'::text, 'paused'::text, 'stopped'::text, 'archived'::text, 'deconstructed'::text, 'deleted'::text, 'failed'::text])))
);

ALTER TABLE ONLY cpk_activity_events
    ADD CONSTRAINT cpk_activity_events_pkey PRIMARY KEY (event_id);

ALTER TABLE ONLY cpk_activity_events
    ADD CONSTRAINT cpk_activity_events_run_id_ordinal_key UNIQUE (run_id, ordinal);

ALTER TABLE ONLY cpk_activity_events
    ADD CONSTRAINT cpk_activity_events_event_id_run_id_ordinal_key UNIQUE (event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_activity_plans
    ADD CONSTRAINT cpk_activity_plans_pkey PRIMARY KEY (plan_id);

ALTER TABLE ONLY cpk_activity_plans
    ADD CONSTRAINT cpk_activity_plans_session_identity UNIQUE (plan_id, session_id);

ALTER TABLE ONLY cpk_activity_runs
    ADD CONSTRAINT cpk_activity_runs_pkey PRIMARY KEY (run_id);

ALTER TABLE ONLY cpk_activity_runs
    ADD CONSTRAINT cpk_activity_runs_run_id_request_id_key UNIQUE (run_id, request_id);

ALTER TABLE ONLY cpk_execution_command_receipts
    ADD CONSTRAINT cpk_execution_command_receipts_pkey PRIMARY KEY (run_id, idempotency_key);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_pkey PRIMARY KEY (run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_original_event_key UNIQUE (original_event_id, original_event_run_id, original_event_ordinal);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_commitment_key UNIQUE (run_id, activity_id, attempt, request_fingerprint, original_event_id);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_pkey PRIMARY KEY (run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_original_event_key UNIQUE (original_event_id, original_event_run_id, original_event_ordinal);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_latest_event_key UNIQUE (latest_event_id, latest_event_run_id, latest_event_ordinal);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_pkey PRIMARY KEY (run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_direct_event_key UNIQUE (direct_event_id, direct_event_run_id, direct_event_ordinal);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_membership_key UNIQUE (run_id, activity_id, attempt, workspace_id, observation_count);

ALTER TABLE ONLY cpk_effect_attempt_outcome_observations
    ADD CONSTRAINT cpk_effect_attempt_outcome_observations_pkey PRIMARY KEY (run_id, activity_id, attempt, position);

ALTER TABLE ONLY cpk_effect_attempt_outcome_observations
    ADD CONSTRAINT cpk_effect_attempt_outcome_observations_observation_key UNIQUE (observation_id) DEFERRABLE INITIALLY IMMEDIATE;

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_pkey PRIMARY KEY (program_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_run_key UNIQUE (run_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_action_key UNIQUE (action_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_event_key UNIQUE (event_id);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_pkey PRIMARY KEY (program_id, position);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_source_key UNIQUE (program_id, source_run_id, source_activity_id, source_attempt);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_binding_key UNIQUE (program_id, position, source_run_id, source_activity_id, source_attempt);

ALTER TABLE ONLY cpk_failed_run_compensation_attempt_bindings
    ADD CONSTRAINT cpk_failed_run_compensation_attempt_bindings_pkey PRIMARY KEY (program_id, position);

ALTER TABLE ONLY cpk_failed_run_compensation_attempt_bindings
    ADD CONSTRAINT cpk_failed_run_compensation_attempt_bindings_inverse_key UNIQUE (inverse_run_id, inverse_activity_id, inverse_attempt);

ALTER TABLE ONLY cpk_approval_decisions
    ADD CONSTRAINT cpk_approval_decisions_pkey PRIMARY KEY (decision_id);

ALTER TABLE ONLY cpk_approval_decisions
    ADD CONSTRAINT cpk_approval_decisions_request_id_key UNIQUE (request_id);

ALTER TABLE ONLY cpk_approval_decisions
    ADD CONSTRAINT cpk_approval_decisions_request_identity UNIQUE (decision_id, request_id);

ALTER TABLE ONLY cpk_approval_requests
    ADD CONSTRAINT cpk_approval_requests_pkey PRIMARY KEY (request_id);

ALTER TABLE ONLY cpk_cloudflare_ingress_resources
    ADD CONSTRAINT cpk_cloudflare_ingress_resources_pkey PRIMARY KEY (workspace_id, ingress_id, epoch);

ALTER TABLE ONLY cpk_delegation_signing_keys
    ADD CONSTRAINT cpk_delegation_signing_keys_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_delegation_signing_keys
    ADD CONSTRAINT cpk_delegation_signing_keys_registration_id_workspace_id_key UNIQUE (registration_id, workspace_id);

ALTER TABLE ONLY cpk_delegation_signing_keys
    ADD CONSTRAINT cpk_delegation_signing_keys_workspace_id_purpose_issuer_key_key UNIQUE (workspace_id, purpose, issuer, key_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_pkey PRIMARY KEY (request_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_plan_identity UNIQUE (request_id, plan_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_workspace_id_idempotency_key_key UNIQUE (workspace_id, idempotency_key);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_request_id_workspace_id_key UNIQUE (request_id, workspace_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_deployments
    ADD CONSTRAINT cpk_gateway_key_rotation_deployments_pkey PRIMARY KEY (rotation_id, phase);

ALTER TABLE ONLY cpk_gateway_key_rotation_revocations
    ADD CONSTRAINT cpk_gateway_key_rotation_revocations_pkey PRIMARY KEY (rotation_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_transitions
    ADD CONSTRAINT cpk_gateway_key_rotation_transitions_pkey PRIMARY KEY (rotation_id, transition_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_transitions
    ADD CONSTRAINT cpk_gateway_key_rotation_transitions_rotation_id_to_version_key UNIQUE (rotation_id, to_version);

ALTER TABLE ONLY cpk_gateway_key_rotations
    ADD CONSTRAINT cpk_gateway_key_rotations_pkey PRIMARY KEY (rotation_id);

ALTER TABLE ONLY cpk_gateway_key_rotations
    ADD CONSTRAINT cpk_gateway_key_rotations_workspace_id_correlation_id_key UNIQUE (workspace_id, correlation_id);

ALTER TABLE ONLY cpk_gateway_probe_attempts
    ADD CONSTRAINT cpk_gateway_probe_attempts_grant_jti_key UNIQUE (grant_jti);

ALTER TABLE ONLY cpk_gateway_probe_attempts
    ADD CONSTRAINT cpk_gateway_probe_attempts_pkey PRIMARY KEY (probe_id);

ALTER TABLE ONLY cpk_gateway_probe_attempts
    ADD CONSTRAINT cpk_gateway_probe_request_identity UNIQUE (workspace_id, request_id);

ALTER TABLE ONLY cpk_generated_ingress_secret_references
    ADD CONSTRAINT cpk_generated_ingress_secret_references_pkey PRIMARY KEY (workspace_id, purpose, source_run_id, source_activity_id, source_event_id);

ALTER TABLE ONLY cpk_graph_versions
    ADD CONSTRAINT cpk_graph_versions_pkey PRIMARY KEY (graph_id);

ALTER TABLE ONLY cpk_graph_versions
    ADD CONSTRAINT cpk_graph_versions_workspace_id_version_key UNIQUE (workspace_id, version);

ALTER TABLE ONLY cpk_graph_versions
    ADD CONSTRAINT cpk_graph_versions_workspace_identity UNIQUE (graph_id, workspace_id);

ALTER TABLE ONLY cpk_image_pull_authorities
    ADD CONSTRAINT cpk_image_pull_authorities_pkey PRIMARY KEY (authority_id);

ALTER TABLE ONLY cpk_ingress_authorities
    ADD CONSTRAINT cpk_ingress_authorities_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_observations
    ADD CONSTRAINT cpk_observations_pkey PRIMARY KEY (observation_id);

ALTER TABLE ONLY cpk_observations
    ADD CONSTRAINT cpk_observations_observation_id_workspace_id_key UNIQUE (observation_id, workspace_id);

ALTER TABLE ONLY cpk_operation_actions
    ADD CONSTRAINT cpk_operation_actions_pkey PRIMARY KEY (action_id);

ALTER TABLE ONLY cpk_operation_actions
    ADD CONSTRAINT cpk_operation_actions_session_id_ordinal_key UNIQUE (session_id, ordinal);

ALTER TABLE ONLY cpk_operation_sessions
    ADD CONSTRAINT cpk_operation_sessions_pkey PRIMARY KEY (session_id);

ALTER TABLE ONLY cpk_operation_sessions
    ADD CONSTRAINT cpk_operation_sessions_workspace_identity UNIQUE (session_id, workspace_id);

ALTER TABLE ONLY cpk_node_control_attempts
    ADD CONSTRAINT cpk_node_control_attempts_pkey PRIMARY KEY (attempt_id);
ALTER TABLE ONLY cpk_node_control_attempts
    ADD CONSTRAINT cpk_node_control_attempts_workspace_request_key UNIQUE (workspace_id, request_id);
ALTER TABLE ONLY cpk_node_control_attempts
    ADD CONSTRAINT cpk_node_control_attempts_transit_jti_key UNIQUE (transit_issuer, transit_jti);
ALTER TABLE ONLY cpk_node_control_attempts
    ADD CONSTRAINT cpk_node_control_attempts_workload_jti_key UNIQUE (workload_issuer, workload_jti);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projection_identity UNIQUE (workspace_id, source_authored_graph_id, projection_kind, projection_key);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projection_source_identity UNIQUE (projection_id, source_authored_graph_id);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projection_workspace_identity UNIQUE (projection_id, workspace_id);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projections_pkey PRIMARY KEY (projection_id);

ALTER TABLE ONLY cpk_registered_products
    ADD CONSTRAINT cpk_registered_products_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_registered_products
    ADD CONSTRAINT cpk_registered_products_workspace_id_descriptor_sha256_key UNIQUE (workspace_id, descriptor_sha256);

ALTER TABLE ONLY cpk_runtime_authorities
    ADD CONSTRAINT cpk_runtime_authorities_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_runtime_authority_deliveries
    ADD CONSTRAINT cpk_runtime_authority_deliveries_pkey PRIMARY KEY (delivery_id);

ALTER TABLE ONLY cpk_secret_providers
    ADD CONSTRAINT cpk_secret_providers_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_secret_providers
    ADD CONSTRAINT cpk_secret_providers_registration_id_workspace_id_key UNIQUE (registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_references
    ADD CONSTRAINT cpk_secret_references_pkey PRIMARY KEY (registration_id);

ALTER TABLE ONLY cpk_secret_references
    ADD CONSTRAINT cpk_secret_references_registration_id_workspace_id_key UNIQUE (registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_authorization_id_workspace_id_key UNIQUE (authorization_id, workspace_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_pkey PRIMARY KEY (authorization_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_workspace_id_correlation_id_key UNIQUE (workspace_id, correlation_id);

ALTER TABLE ONLY cpk_workspaces
    ADD CONSTRAINT cpk_workspaces_pkey PRIMARY KEY (workspace_id);

CREATE INDEX cpk_activity_plans_base_graph ON cpk_activity_plans USING btree (base_graph_id);
CREATE INDEX cpk_activity_plans_desired_graph ON cpk_activity_plans USING btree (desired_graph_id);

CREATE INDEX cpk_activity_plans_session_timeline ON cpk_activity_plans USING btree (session_id, created_at, plan_id);

CREATE UNIQUE INDEX cpk_activity_runs_active_request ON cpk_activity_runs USING btree (request_id) WHERE (status = ANY (ARRAY['claimed'::text, 'running'::text, 'paused'::text, 'compensating'::text]));

CREATE INDEX cpk_activity_runs_plan_timeline ON cpk_activity_runs USING btree (plan_id, created_at, run_id);

CREATE INDEX cpk_node_control_attempts_projection_source_idx ON cpk_node_control_attempts (current_realized_projection_id, current_graph_id);
CREATE INDEX cpk_node_control_attempts_projection_workspace_idx ON cpk_node_control_attempts (current_realized_projection_id, workspace_id);
CREATE INDEX cpk_node_control_attempts_transit_key_workspace_idx ON cpk_node_control_attempts (transit_key_registration_id, workspace_id);
CREATE INDEX cpk_node_control_attempts_workload_key_workspace_idx ON cpk_node_control_attempts (workload_key_registration_id, workspace_id);
CREATE INDEX cpk_node_control_attempts_transit_authorization_workspace_idx ON cpk_node_control_attempts (transit_authorization_id, workspace_id);
CREATE INDEX cpk_node_control_attempts_workload_authorization_workspace_idx ON cpk_node_control_attempts (workload_authorization_id, workspace_id);

CREATE UNIQUE INDEX cpk_activity_runs_request_attempt ON cpk_activity_runs USING btree (request_id, attempt);

CREATE UNIQUE INDEX cpk_approval_decisions_idempotency ON cpk_approval_decisions USING btree (request_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

CREATE UNIQUE INDEX cpk_approval_requests_idempotency ON cpk_approval_requests USING btree (session_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

CREATE INDEX cpk_approval_requests_pending_timeline ON cpk_approval_requests USING btree (requested_at, request_id);

CREATE UNIQUE INDEX cpk_approval_requests_rotation_identity ON cpk_approval_requests USING btree (rotation_id) WHERE (rotation_id IS NOT NULL);

CREATE INDEX cpk_approval_requests_session_timeline ON cpk_approval_requests USING btree (session_id, requested_at, request_id);

CREATE UNIQUE INDEX cpk_cloudflare_ingress_resources_active_key ON cpk_cloudflare_ingress_resources USING btree (workspace_id, ingress_id) WHERE (status = ANY (ARRAY['allocating'::text, 'active'::text, 'removing'::text]));

CREATE INDEX cpk_cloudflare_ingress_resources_workspace ON cpk_cloudflare_ingress_resources USING btree (workspace_id, observed_at DESC, ingress_id, epoch);

CREATE UNIQUE INDEX cpk_delegation_signing_keys_active_scope ON cpk_delegation_signing_keys USING btree (workspace_id, purpose, issuer) WHERE (status = 'active'::text);

CREATE INDEX cpk_delegation_signing_keys_verifier_set ON cpk_delegation_signing_keys USING btree (workspace_id, purpose, issuer, key_id) WHERE (status = ANY (ARRAY['active'::text, 'verify-only'::text]));

CREATE UNIQUE INDEX cpk_execution_requests_active_plan ON cpk_execution_requests USING btree (plan_id) WHERE (status = ANY (ARRAY['queued'::text, 'claimed'::text]));

CREATE INDEX cpk_failed_run_compensation_steps_source ON cpk_failed_run_compensation_steps USING btree (source_run_id, source_completion_ordinal DESC, source_activity_id);

CREATE UNIQUE INDEX cpk_gateway_key_rotations_nonterminal_binding ON cpk_gateway_key_rotations USING btree (workspace_id, gateway_node_id, purpose, issuer) WHERE (status <> ALL (ARRAY['completed'::text, 'blocked'::text, 'rejected'::text]));

CREATE INDEX cpk_gateway_probe_workspace_timeline ON cpk_gateway_probe_attempts USING btree (workspace_id, issued_at DESC, probe_id DESC);

CREATE UNIQUE INDEX cpk_generated_ingress_secret_references_secret_ref ON cpk_generated_ingress_secret_references USING btree (workspace_id, secret_ref);

CREATE INDEX cpk_image_pull_authorities_active_scope ON cpk_image_pull_authorities USING btree (workspace_id, registry, repository, status);

CREATE UNIQUE INDEX cpk_ingress_authorities_active_ref ON cpk_ingress_authorities USING btree (workspace_id, authority_ref) WHERE (status = 'active'::text);

CREATE INDEX cpk_observations_latest_subject ON cpk_observations USING btree (workspace_id, subject_id, observed_at DESC, observation_id DESC);

CREATE UNIQUE INDEX cpk_operation_actions_idempotency ON cpk_operation_actions USING btree (session_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

CREATE UNIQUE INDEX cpk_operation_sessions_idempotency ON cpk_operation_sessions USING btree (workspace_id, idempotency_key) WHERE (idempotency_key IS NOT NULL);

CREATE INDEX cpk_operation_sessions_open_timeline ON cpk_operation_sessions USING btree (workspace_id, created_at, session_id) WHERE (status = 'open'::text);

CREATE INDEX cpk_operation_sessions_workspace_timeline ON cpk_operation_sessions USING btree (workspace_id, created_at, session_id);

CREATE UNIQUE INDEX cpk_runtime_authorities_active_ref ON cpk_runtime_authorities USING btree (workspace_id, authority_ref) WHERE (status = 'active'::text);

CREATE UNIQUE INDEX cpk_runtime_authority_deliveries_active_ref ON cpk_runtime_authority_deliveries USING btree (workspace_id, authority_ref) WHERE (status = 'active'::text);

CREATE UNIQUE INDEX cpk_secret_providers_active_identity ON cpk_secret_providers USING btree (workspace_id, provider_id) WHERE (status = 'active'::text);

CREATE INDEX cpk_secret_providers_history ON cpk_secret_providers USING btree (workspace_id, provider_id, admitted_at, registration_id);

CREATE UNIQUE INDEX cpk_secret_references_active_reference ON cpk_secret_references USING btree (workspace_id, secret_reference) WHERE (status = 'active'::text);

CREATE INDEX cpk_secret_references_active_registration ON cpk_secret_references USING btree (workspace_id, registration_id) WHERE (status = 'active'::text);

CREATE INDEX cpk_secret_references_history ON cpk_secret_references USING btree (workspace_id, secret_reference, admitted_at, registration_id);

CREATE INDEX cpk_secret_use_authorizations_reference_history ON cpk_secret_use_authorizations USING btree (workspace_id, reference_registration_id, requested_at, authorization_id);

ALTER TABLE ONLY cpk_activity_events
    ADD CONSTRAINT cpk_activity_events_run_id_fkey FOREIGN KEY (run_id) REFERENCES cpk_activity_runs(run_id);

ALTER TABLE ONLY cpk_activity_plans
    ADD CONSTRAINT cpk_activity_plans_base_projection_source_fk FOREIGN KEY (base_realized_projection_id, base_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);

ALTER TABLE ONLY cpk_activity_plans
    ADD CONSTRAINT cpk_activity_plans_desired_projection_source_fk FOREIGN KEY (desired_realized_projection_id, desired_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);

ALTER TABLE ONLY cpk_activity_plans
    ADD CONSTRAINT cpk_activity_plans_session_id_fkey FOREIGN KEY (session_id) REFERENCES cpk_operation_sessions(session_id);

ALTER TABLE ONLY cpk_activity_runs
    ADD CONSTRAINT cpk_activity_runs_prior_run_id_fkey FOREIGN KEY (prior_run_id) REFERENCES cpk_activity_runs(run_id);

ALTER TABLE ONLY cpk_activity_runs
    ADD CONSTRAINT cpk_activity_runs_request_plan_fk FOREIGN KEY (request_id, plan_id) REFERENCES cpk_execution_requests(request_id, plan_id);

ALTER TABLE ONLY cpk_execution_command_receipts
    ADD CONSTRAINT cpk_execution_command_receipts_run_id_fkey FOREIGN KEY (run_id) REFERENCES cpk_activity_runs(run_id);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_run_id_fkey FOREIGN KEY (run_id) REFERENCES cpk_activity_runs(run_id);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_prior_fkey FOREIGN KEY (prior_run_id, prior_activity_id, prior_attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_original_event_fk FOREIGN KEY (original_event_id, original_event_run_id, original_event_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_latest_event_fk FOREIGN KEY (latest_event_id, latest_event_run_id, latest_event_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_run_request_fk FOREIGN KEY (run_id, request_id) REFERENCES cpk_activity_runs(run_id, request_id);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_request_workspace_fk FOREIGN KEY (request_id, workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id);

ALTER TABLE ONLY cpk_effect_attempt_intents
    ADD CONSTRAINT cpk_effect_attempt_intents_original_event_fk FOREIGN KEY (original_event_id, original_event_run_id, original_event_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_effect_attempts
    ADD CONSTRAINT cpk_effect_attempts_intent_evidence_fk FOREIGN KEY (run_id, activity_id, attempt, request_fingerprint, original_event_id) REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt, request_fingerprint, original_event_id);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_attempt_fk FOREIGN KEY (run_id, activity_id, attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_run_request_fk FOREIGN KEY (run_id, request_id) REFERENCES cpk_activity_runs(run_id, request_id);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_request_workspace_fk FOREIGN KEY (request_id, workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_original_event_fk FOREIGN KEY (original_event_id, original_event_run_id, original_event_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_effect_attempt_outcomes
    ADD CONSTRAINT cpk_effect_attempt_outcomes_direct_event_fk FOREIGN KEY (direct_event_id, direct_event_run_id, direct_event_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_effect_attempt_outcome_observations
    ADD CONSTRAINT cpk_effect_attempt_outcome_observations_outcome_fk FOREIGN KEY (run_id, activity_id, attempt, workspace_id, observation_count) REFERENCES cpk_effect_attempt_outcomes(run_id, activity_id, attempt, workspace_id, observation_count) DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE ONLY cpk_effect_attempt_outcome_observations
    ADD CONSTRAINT cpk_effect_attempt_outcome_observations_observation_fk FOREIGN KEY (observation_id, workspace_id) REFERENCES cpk_observations(observation_id, workspace_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_request_workspace_fk FOREIGN KEY (request_id, workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_run_request_fk FOREIGN KEY (run_id, request_id) REFERENCES cpk_activity_runs(run_id, request_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_plan_session_fk FOREIGN KEY (plan_id, session_id) REFERENCES cpk_activity_plans(plan_id, session_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_action_fk FOREIGN KEY (action_id) REFERENCES cpk_operation_actions(action_id);

ALTER TABLE ONLY cpk_failed_run_compensations
    ADD CONSTRAINT cpk_failed_run_compensations_event_fk FOREIGN KEY (event_id) REFERENCES cpk_activity_events(event_id);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_program_fk FOREIGN KEY (program_id) REFERENCES cpk_failed_run_compensations(program_id);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_source_outcome_fk FOREIGN KEY (source_run_id, source_activity_id, source_attempt) REFERENCES cpk_effect_attempt_outcomes(run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_failed_run_compensation_steps
    ADD CONSTRAINT cpk_failed_run_compensation_steps_completion_event_fk FOREIGN KEY (source_completion_event_id, source_run_id, source_completion_ordinal) REFERENCES cpk_activity_events(event_id, run_id, ordinal);

ALTER TABLE ONLY cpk_failed_run_compensation_attempt_bindings
    ADD CONSTRAINT cpk_failed_run_compensation_attempt_bindings_source_step_fk FOREIGN KEY (program_id, position, source_run_id, source_activity_id, source_attempt) REFERENCES cpk_failed_run_compensation_steps(program_id, position, source_run_id, source_activity_id, source_attempt);

ALTER TABLE ONLY cpk_failed_run_compensation_attempt_bindings
    ADD CONSTRAINT cpk_failed_run_compensation_attempt_bindings_inverse_attempt_fk FOREIGN KEY (inverse_run_id, inverse_activity_id, inverse_attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_approval_decisions
    ADD CONSTRAINT cpk_approval_decisions_request_id_fkey FOREIGN KEY (request_id) REFERENCES cpk_approval_requests(request_id);

ALTER TABLE ONLY cpk_approval_requests
    ADD CONSTRAINT cpk_approval_requests_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES cpk_activity_plans(plan_id);

ALTER TABLE ONLY cpk_approval_requests
    ADD CONSTRAINT cpk_approval_requests_rotation_fk FOREIGN KEY (rotation_id) REFERENCES cpk_gateway_key_rotations(rotation_id);

ALTER TABLE ONLY cpk_approval_requests
    ADD CONSTRAINT cpk_approval_requests_session_id_fkey FOREIGN KEY (session_id) REFERENCES cpk_operation_sessions(session_id);

ALTER TABLE ONLY cpk_cloudflare_ingress_resources
    ADD CONSTRAINT cpk_cloudflare_ingress_resources_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_delegation_signing_keys
    ADD CONSTRAINT cpk_delegation_signing_keys_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_approval_identity_fk FOREIGN KEY (approval_decision_id, approval_request_id) REFERENCES cpk_approval_decisions(decision_id, request_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_approval_request_id_fkey FOREIGN KEY (approval_request_id) REFERENCES cpk_approval_requests(request_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_plan_session_fk FOREIGN KEY (plan_id, session_id) REFERENCES cpk_activity_plans(plan_id, session_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_execution_requests
    ADD CONSTRAINT cpk_execution_requests_workspace_session_fk FOREIGN KEY (session_id, workspace_id) REFERENCES cpk_operation_sessions(session_id, workspace_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_deployments
    ADD CONSTRAINT cpk_gateway_key_rotation_deployments_rotation_id_fkey FOREIGN KEY (rotation_id) REFERENCES cpk_gateway_key_rotations(rotation_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_revocations
    ADD CONSTRAINT cpk_gateway_key_rotation_revocations_rotation_id_fkey FOREIGN KEY (rotation_id) REFERENCES cpk_gateway_key_rotations(rotation_id);

ALTER TABLE ONLY cpk_gateway_key_rotation_transitions
    ADD CONSTRAINT cpk_gateway_key_rotation_transitions_rotation_id_fkey FOREIGN KEY (rotation_id) REFERENCES cpk_gateway_key_rotations(rotation_id);

ALTER TABLE ONLY cpk_gateway_key_rotations
    ADD CONSTRAINT cpk_gateway_key_rotations_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_gateway_probe_attempts
    ADD CONSTRAINT cpk_gateway_probe_attempts_current_graph_id_fkey FOREIGN KEY (current_graph_id) REFERENCES cpk_graph_versions(graph_id);

ALTER TABLE ONLY cpk_gateway_probe_attempts
    ADD CONSTRAINT cpk_gateway_probe_attempts_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_generated_ingress_secret_references
    ADD CONSTRAINT cpk_generated_ingress_secret_references_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_graph_versions
    ADD CONSTRAINT cpk_graph_versions_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_image_pull_authorities
    ADD CONSTRAINT cpk_image_pull_authorities_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_ingress_authorities
    ADD CONSTRAINT cpk_ingress_authorities_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_observations
    ADD CONSTRAINT cpk_observations_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_operation_actions
    ADD CONSTRAINT cpk_operation_actions_session_id_fkey FOREIGN KEY (session_id) REFERENCES cpk_operation_sessions(session_id);

ALTER TABLE ONLY cpk_operation_sessions
    ADD CONSTRAINT cpk_operation_sessions_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_projection_source_fk FOREIGN KEY (current_realized_projection_id, current_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_projection_workspace_fk FOREIGN KEY (current_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_transit_key_workspace_fk FOREIGN KEY (transit_key_registration_id, workspace_id) REFERENCES cpk_delegation_signing_keys(registration_id, workspace_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_workload_key_workspace_fk FOREIGN KEY (workload_key_registration_id, workspace_id) REFERENCES cpk_delegation_signing_keys(registration_id, workspace_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_transit_authorization_workspace_fk FOREIGN KEY (transit_authorization_id, workspace_id) REFERENCES cpk_secret_use_authorizations(authorization_id, workspace_id);
ALTER TABLE ONLY cpk_node_control_attempts ADD CONSTRAINT cpk_node_control_attempts_workload_authorization_workspace_fk FOREIGN KEY (workload_authorization_id, workspace_id) REFERENCES cpk_secret_use_authorizations(authorization_id, workspace_id);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projection_source FOREIGN KEY (source_authored_graph_id, workspace_id) REFERENCES cpk_graph_versions(graph_id, workspace_id);

ALTER TABLE ONLY cpk_realized_graph_projections
    ADD CONSTRAINT cpk_realized_graph_projections_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_registered_products
    ADD CONSTRAINT cpk_registered_products_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_runtime_authorities
    ADD CONSTRAINT cpk_runtime_authorities_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_runtime_authority_deliveries
    ADD CONSTRAINT cpk_runtime_authority_deliveries_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_secret_providers
    ADD CONSTRAINT cpk_secret_providers_supersedes_fk FOREIGN KEY (supersedes_registration_id, workspace_id) REFERENCES cpk_secret_providers(registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_providers
    ADD CONSTRAINT cpk_secret_providers_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_secret_references
    ADD CONSTRAINT cpk_secret_references_provider_fk FOREIGN KEY (provider_registration_id, workspace_id) REFERENCES cpk_secret_providers(registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_references
    ADD CONSTRAINT cpk_secret_references_supersedes_fk FOREIGN KEY (supersedes_registration_id, workspace_id) REFERENCES cpk_secret_references(registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_references
    ADD CONSTRAINT cpk_secret_references_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_provider_fk FOREIGN KEY (provider_registration_id, workspace_id) REFERENCES cpk_secret_providers(registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_reference_fk FOREIGN KEY (reference_registration_id, workspace_id) REFERENCES cpk_secret_references(registration_id, workspace_id);

ALTER TABLE ONLY cpk_secret_use_authorizations
    ADD CONSTRAINT cpk_secret_use_authorizations_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);

ALTER TABLE ONLY cpk_workspaces
    ADD CONSTRAINT cpk_workspaces_current_projection_source_fk FOREIGN KEY (current_realized_projection_id, current_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);

ALTER TABLE ONLY cpk_workspaces
    ADD CONSTRAINT cpk_workspaces_current_realized_projection_fk FOREIGN KEY (current_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);

ALTER TABLE ONLY cpk_workspaces
    ADD CONSTRAINT cpk_workspaces_desired_projection_source_fk FOREIGN KEY (desired_realized_projection_id, desired_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);

ALTER TABLE ONLY cpk_workspaces
    ADD CONSTRAINT cpk_workspaces_desired_realized_projection_fk FOREIGN KEY (desired_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);

CREATE TABLE cpk_desired_topology_drafts (
    workspace_id text NOT NULL,
    draft_id text NOT NULL,
    title text NOT NULL,
    head_revision bigint NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    deleted_by text,
    deleted_at timestamp with time zone
);

CREATE TABLE cpk_desired_topology_draft_revisions (
    workspace_id text NOT NULL,
    draft_id text NOT NULL,
    revision bigint NOT NULL,
    graph_id text NOT NULL,
    created_by text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

ALTER TABLE ONLY cpk_graph_versions ADD CONSTRAINT cpk_graph_versions_workspace_graph_key UNIQUE (workspace_id, graph_id);
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_pkey PRIMARY KEY (workspace_id, draft_id);
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_tombstone_check CHECK (((deleted_by IS NULL) = (deleted_at IS NULL)));
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_pkey PRIMARY KEY (workspace_id, draft_id, revision);
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_graph_key UNIQUE (workspace_id, graph_id);
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_revision_check CHECK ((revision > 0));
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_head_check CHECK ((head_revision > 0));
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_title_check CHECK (((char_length(title) >= 1) AND (char_length(title) <= 512) AND (btrim(title) <> ''::text)));
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_workspace_fkey FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id);
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_graph_fkey FOREIGN KEY (workspace_id, graph_id) REFERENCES cpk_graph_versions(workspace_id, graph_id);
ALTER TABLE ONLY cpk_desired_topology_drafts ADD CONSTRAINT cpk_desired_topology_drafts_head_fkey FOREIGN KEY (workspace_id, draft_id, head_revision) REFERENCES cpk_desired_topology_draft_revisions(workspace_id, draft_id, revision) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_draft_fkey FOREIGN KEY (workspace_id, draft_id) REFERENCES cpk_desired_topology_drafts(workspace_id, draft_id);
CREATE INDEX cpk_desired_topology_drafts_chronology ON cpk_desired_topology_drafts USING btree (workspace_id, created_at, draft_id);

CREATE TABLE cpk_saved_preparation_sources (
    session_id text NOT NULL,
    workspace_id text NOT NULL,
    draft_id text NOT NULL,
    revision bigint NOT NULL,
    CONSTRAINT cpk_saved_preparation_sources_pkey PRIMARY KEY (session_id),
    CONSTRAINT cpk_saved_preparation_sources_session_fkey FOREIGN KEY (session_id, workspace_id) REFERENCES cpk_operation_sessions(session_id, workspace_id),
    CONSTRAINT cpk_saved_preparation_sources_revision_fkey FOREIGN KEY (workspace_id, draft_id, revision) REFERENCES cpk_desired_topology_draft_revisions(workspace_id, draft_id, revision)
);
CREATE INDEX cpk_saved_preparation_sources_revision ON cpk_saved_preparation_sources (workspace_id, draft_id, revision, session_id);

CREATE TABLE cpk_health_effect_preparations (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    logical_request_id text NOT NULL,
    request_fingerprint text NOT NULL,
    original_event_id text NOT NULL,
    base_realized_projection_id text NOT NULL,
    desired_realized_projection_id text NOT NULL,
    transit_key_registration_id text NOT NULL,
    workload_key_registration_id text NOT NULL,
    transit_authorization_id text NOT NULL,
    workload_authorization_id text NOT NULL,
    transit_issuer text NOT NULL,
    transit_jti text NOT NULL,
    workload_issuer text NOT NULL,
    workload_jti text NOT NULL,
    preimage bytea NOT NULL,
    CONSTRAINT cpk_health_effect_preparations_identity_check CHECK (((attempt > 0) AND ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_health_effect_preparations_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_preimage_check CHECK (((octet_length(preimage) >= 1) AND (octet_length(preimage) <= 16384))),
    CONSTRAINT cpk_health_effect_preparations_workspace_id_check CHECK (((char_length(workspace_id) >= 1) AND (char_length(workspace_id) <= 512) AND (workspace_id !~ '[[:cntrl:]]'::text))),
    CONSTRAINT cpk_health_effect_preparations_original_event_id_check CHECK (((char_length(original_event_id) >= 1) AND (char_length(original_event_id) <= 512) AND (original_event_id !~ '[[:cntrl:]]'::text))),
    CONSTRAINT cpk_health_effect_preparations_base_projection_check CHECK (((char_length(base_realized_projection_id) >= 1) AND (char_length(base_realized_projection_id) <= 512) AND (base_realized_projection_id !~ '[[:cntrl:]]'::text))),
    CONSTRAINT cpk_health_effect_preparations_desired_projection_check CHECK (((char_length(desired_realized_projection_id) >= 1) AND (char_length(desired_realized_projection_id) <= 512) AND (desired_realized_projection_id !~ '[[:cntrl:]]'::text))),
    CONSTRAINT cpk_health_effect_preparations_logical_request_id_check CHECK (((logical_request_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_transit_issuer_check CHECK (((transit_issuer COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_transit_jti_check CHECK (((transit_jti COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_workload_issuer_check CHECK (((workload_issuer COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_workload_jti_check CHECK (((workload_jti COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_transit_key_check CHECK ((transit_key_registration_id ~ '^dkey_[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_transit_authorization_id_check CHECK ((transit_authorization_id ~ '^suse_[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_workload_key_check CHECK ((workload_key_registration_id ~ '^dkey_[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_health_effect_preparations_workload_authorization_id_check CHECK ((workload_authorization_id ~ '^suse_[0-9a-f]{64}$'::text))
);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_pkey PRIMARY KEY (run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_request_key UNIQUE (workspace_id, logical_request_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_transit_jti_key UNIQUE (transit_issuer, transit_jti);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_workload_jti_key UNIQUE (workload_issuer, workload_jti);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_attempt_fk FOREIGN KEY (run_id, activity_id, attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_intent_fk FOREIGN KEY (run_id, activity_id, attempt, request_fingerprint, original_event_id) REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt, request_fingerprint, original_event_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_base_projection_fk FOREIGN KEY (base_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_desired_projection_fk FOREIGN KEY (desired_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_transit_key_fk FOREIGN KEY (transit_key_registration_id, workspace_id) REFERENCES cpk_delegation_signing_keys(registration_id, workspace_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_transit_authorization_fk FOREIGN KEY (transit_authorization_id, workspace_id) REFERENCES cpk_secret_use_authorizations(authorization_id, workspace_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_workload_key_fk FOREIGN KEY (workload_key_registration_id, workspace_id) REFERENCES cpk_delegation_signing_keys(registration_id, workspace_id);

ALTER TABLE ONLY cpk_health_effect_preparations
    ADD CONSTRAINT cpk_health_effect_preparations_workload_authorization_fk FOREIGN KEY (workload_authorization_id, workspace_id) REFERENCES cpk_secret_use_authorizations(authorization_id, workspace_id);

CREATE TABLE cpk_graph_receiver_introductions (
    workspace_id text NOT NULL,
    receiver_id text NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    provider_socket_name text NOT NULL,
    introducing_graph_id text NOT NULL,
    introducing_realized_projection_id text NOT NULL,
    introducing_action_id text NOT NULL,
    introducing_session_id text NOT NULL,
    introducing_draft_id text,
    first_accepted_action_id text,
    first_accepted_session_id text,
    retired_action_id text,
    retired_session_id text
);

CREATE TABLE cpk_graph_receiver_bindings (
    workspace_id text NOT NULL,
    graph_id text NOT NULL,
    realized_projection_id text NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    provider_socket_name text NOT NULL,
    receiver_id text NOT NULL,
    selected_configuration_digest text NOT NULL,
    declaration_identity text NOT NULL
);

ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_pkey PRIMARY KEY (workspace_id, receiver_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_receiver_key UNIQUE (receiver_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_scope_key UNIQUE (workspace_id, receiver_id, runtime_id, node_id, provider_socket_name);
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_pkey PRIMARY KEY (workspace_id, graph_id, realized_projection_id, node_id, provider_socket_name);
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_receiver_key UNIQUE (workspace_id, graph_id, realized_projection_id, receiver_id);
ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_operation_actions_action_session_key UNIQUE (action_id, session_id);
ALTER TABLE ONLY cpk_desired_topology_draft_revisions ADD CONSTRAINT cpk_desired_topology_draft_revisions_draft_graph_key UNIQUE (workspace_id, draft_id, graph_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_receiver_check CHECK ((receiver_id ~ '^[0-9a-f]{32}$'::text));
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_acceptance_pair_check CHECK (((first_accepted_action_id IS NULL) = (first_accepted_session_id IS NULL)));
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_retirement_pair_check CHECK (((retired_action_id IS NULL) = (retired_session_id IS NULL)));
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_retirement_accepted_check CHECK (((retired_action_id IS NULL) OR (first_accepted_action_id IS NOT NULL)));
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_retirement_action_check CHECK (((retired_action_id IS NULL) OR (retired_action_id <> first_accepted_action_id)));
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_configuration_digest_check CHECK ((selected_configuration_digest ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_declaration_identity_check CHECK ((declaration_identity ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_graph_fkey FOREIGN KEY (workspace_id, introducing_graph_id) REFERENCES cpk_graph_versions(workspace_id, graph_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_projection_workspace_fkey FOREIGN KEY (introducing_realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_projection_source_fkey FOREIGN KEY (introducing_realized_projection_id, introducing_graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_origin_action_fkey FOREIGN KEY (introducing_action_id, introducing_session_id) REFERENCES cpk_operation_actions(action_id, session_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_origin_workspace_fkey FOREIGN KEY (introducing_session_id, workspace_id) REFERENCES cpk_operation_sessions(session_id, workspace_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_accepted_action_fkey FOREIGN KEY (first_accepted_action_id, first_accepted_session_id) REFERENCES cpk_operation_actions(action_id, session_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_accepted_workspace_fkey FOREIGN KEY (first_accepted_session_id, workspace_id) REFERENCES cpk_operation_sessions(session_id, workspace_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_retired_action_fkey FOREIGN KEY (retired_action_id, retired_session_id) REFERENCES cpk_operation_actions(action_id, session_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_retired_workspace_fkey FOREIGN KEY (retired_session_id, workspace_id) REFERENCES cpk_operation_sessions(session_id, workspace_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_draft_fkey FOREIGN KEY (workspace_id, introducing_draft_id, introducing_graph_id) REFERENCES cpk_desired_topology_draft_revisions(workspace_id, draft_id, graph_id);
ALTER TABLE ONLY cpk_graph_receiver_introductions ADD CONSTRAINT cpk_graph_receiver_introductions_original_binding_fkey FOREIGN KEY (workspace_id, introducing_graph_id, introducing_realized_projection_id, receiver_id) REFERENCES cpk_graph_receiver_bindings(workspace_id, graph_id, realized_projection_id, receiver_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_graph_fkey FOREIGN KEY (workspace_id, graph_id) REFERENCES cpk_graph_versions(workspace_id, graph_id);
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_projection_workspace_fkey FOREIGN KEY (realized_projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_projection_source_fkey FOREIGN KEY (realized_projection_id, graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);
ALTER TABLE ONLY cpk_graph_receiver_bindings ADD CONSTRAINT cpk_graph_receiver_bindings_scope_fkey FOREIGN KEY (workspace_id, receiver_id, runtime_id, node_id, provider_socket_name) REFERENCES cpk_graph_receiver_introductions(workspace_id, receiver_id, runtime_id, node_id, provider_socket_name);

CREATE TABLE cpk_execution_receiver_scopes (
    request_id text NOT NULL,
    workspace_id text NOT NULL,
    scope_ordinal integer NOT NULL,
    scope_kind text NOT NULL,
    runtime_id text NOT NULL,
    node_id text,
    CONSTRAINT cpk_execution_receiver_scopes_pkey PRIMARY KEY (request_id, scope_ordinal),
    CONSTRAINT cpk_execution_receiver_scopes_request_workspace_fk FOREIGN KEY (request_id, workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id),
    CONSTRAINT cpk_execution_receiver_scopes_position_check CHECK (((scope_ordinal >= 0) AND (scope_ordinal <= 1023))),
    CONSTRAINT cpk_execution_receiver_scopes_kind_check CHECK ((scope_kind = ANY (ARRAY['node'::text, 'runtime'::text]))),
    CONSTRAINT cpk_execution_receiver_scopes_runtime_check CHECK (((btrim(runtime_id) <> ''::text) AND (octet_length(runtime_id) <= 2048))),
    CONSTRAINT cpk_execution_receiver_scopes_node_check CHECK ((((scope_kind = 'runtime'::text) AND (node_id IS NULL)) OR ((scope_kind = 'node'::text) AND (node_id IS NOT NULL) AND (btrim(node_id) <> ''::text) AND (octet_length(node_id) <= 2048)))),
    CONSTRAINT cpk_execution_receiver_scopes_key_bytes_check CHECK (((btrim(request_id) <> ''::text) AND (btrim(workspace_id) <> ''::text) AND ((((octet_length(workspace_id) + octet_length(runtime_id)) + octet_length(request_id)) + octet_length(COALESCE(node_id, ''::text))) <= 1024)))
);
CREATE UNIQUE INDEX cpk_execution_receiver_scopes_runtime_lookup ON cpk_execution_receiver_scopes USING btree (workspace_id, runtime_id, request_id) WHERE (scope_kind = 'runtime'::text);
CREATE UNIQUE INDEX cpk_execution_receiver_scopes_node_lookup ON cpk_execution_receiver_scopes USING btree (workspace_id, runtime_id, node_id, request_id) WHERE (scope_kind = 'node'::text);
CREATE INDEX cpk_execution_receiver_scopes_runtime_nodes_lookup ON cpk_execution_receiver_scopes USING btree (workspace_id, runtime_id, request_id, node_id) WHERE (scope_kind = 'node'::text);

CREATE TABLE cpk_effect_configuration_refs (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    artifact_id text NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    ref_preimage bytea NOT NULL,
    ref_digest text NOT NULL,
    request_fingerprint text NOT NULL,
    original_event_id text NOT NULL,
    birth_run_id text NOT NULL,
    birth_activity_id text NOT NULL,
    birth_attempt integer NOT NULL,
    birth_artifact_id text NOT NULL,
    is_birth boolean NOT NULL,
    CONSTRAINT cpk_configuration_refs_scope_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id),
    CONSTRAINT cpk_configuration_refs_pkey PRIMARY KEY (run_id, activity_id, attempt, artifact_id),
    CONSTRAINT cpk_configuration_refs_intent_fk FOREIGN KEY (run_id, activity_id, attempt, request_fingerprint, original_event_id)
        REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt, request_fingerprint, original_event_id),
    CONSTRAINT cpk_configuration_refs_birth_fk FOREIGN KEY (birth_run_id, birth_activity_id, birth_attempt, birth_artifact_id)
        REFERENCES cpk_effect_configuration_refs(run_id, activity_id, attempt, artifact_id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT cpk_configuration_refs_birth_check CHECK (is_birth = ((run_id = birth_run_id) AND (activity_id = birth_activity_id) AND (attempt = birth_attempt) AND (artifact_id = birth_artifact_id))),
    CONSTRAINT cpk_configuration_refs_preimage_check CHECK ((octet_length(ref_preimage) >= 1) AND (octet_length(ref_preimage) <= 65536)),
    CONSTRAINT cpk_configuration_refs_digest_check CHECK (ref_digest ~ '^[0-9a-f]{64}$')
);
CREATE UNIQUE INDEX cpk_configuration_refs_birth ON cpk_effect_configuration_refs(workspace_id, allocation_id) WHERE is_birth;
CREATE INDEX cpk_configuration_refs_allocation ON cpk_effect_configuration_refs(workspace_id, allocation_id, run_id, activity_id, attempt, artifact_id);
CREATE INDEX cpk_configuration_refs_slot ON cpk_effect_configuration_refs(workspace_id, runtime_id, node_id, artifact_id, run_id, activity_id, attempt);

CREATE TABLE cpk_configuration_claims (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    artifact_id text NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    CONSTRAINT cpk_configuration_claims_runtime_check CHECK ((runtime_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    CONSTRAINT cpk_configuration_claims_node_check CHECK ((node_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    CONSTRAINT cpk_configuration_claims_scope_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id),
    CONSTRAINT cpk_configuration_claims_pkey PRIMARY KEY (run_id, activity_id, attempt, artifact_id),
    CONSTRAINT cpk_configuration_claims_ref_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id)
        REFERENCES cpk_effect_configuration_refs(run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id) DEFERRABLE INITIALLY DEFERRED
);
ALTER TABLE cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_claim_fk
    FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id)
    REFERENCES cpk_configuration_claims(run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id) DEFERRABLE INITIALLY DEFERRED;
CREATE INDEX cpk_configuration_claims_slot ON cpk_configuration_claims(workspace_id, runtime_id, node_id, artifact_id, run_id, activity_id, attempt);
CREATE INDEX cpk_configuration_claims_protecting ON cpk_configuration_claims(workspace_id, allocation_id, run_id, activity_id, attempt, artifact_id);

CREATE TABLE cpk_workspace_initializations (
    workspace_id text NOT NULL,
    profile text NOT NULL,
    initial_graph_id text NOT NULL,
    initial_projection_id text NOT NULL,
    graph_descriptor_sha256 text NOT NULL,
    projection_digest text NOT NULL,
    configuration_slot_count integer NOT NULL,
    created_by text NOT NULL,
    creation_idempotency_key text NOT NULL,
    CONSTRAINT cpk_workspace_initializations_pkey PRIMARY KEY (workspace_id),
    CONSTRAINT cpk_workspace_initializations_profile_check CHECK (profile = 'workspace-initialization.v1'),
    CONSTRAINT cpk_workspace_initializations_graph_digest_check CHECK (graph_descriptor_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT cpk_workspace_initializations_projection_digest_check CHECK (projection_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT cpk_workspace_initializations_empty_check CHECK (configuration_slot_count = 0),
    CONSTRAINT cpk_workspace_initializations_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id),
    CONSTRAINT cpk_workspace_initializations_graph_fk FOREIGN KEY (workspace_id, initial_graph_id)
        REFERENCES cpk_graph_versions(workspace_id, graph_id),
    CONSTRAINT cpk_workspace_initializations_projection_fk FOREIGN KEY (initial_projection_id, workspace_id)
        REFERENCES cpk_realized_graph_projections(projection_id, workspace_id),
    CONSTRAINT cpk_workspace_initializations_projection_source_fk FOREIGN KEY (initial_projection_id, initial_graph_id)
        REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id)
);

ALTER TABLE ONLY cpk_activity_plans ADD CONSTRAINT cpk_plan_revision_identity UNIQUE (plan_id, desired_graph_revision);

ALTER TABLE ONLY cpk_operation_actions ADD COLUMN advancement_workspace_id text;

ALTER TABLE ONLY cpk_operation_actions ADD COLUMN advancement_request_id text;

ALTER TABLE ONLY cpk_operation_actions ADD COLUMN advancement_plan_id text;

ALTER TABLE ONLY cpk_operation_actions ADD COLUMN advancement_run_id text;

ALTER TABLE ONLY cpk_operation_actions ADD COLUMN advancement_revision bigint;

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_locator CHECK ((((action_type = 'advance-current-graph'::text) AND (advancement_workspace_id IS NOT NULL) AND (advancement_request_id IS NOT NULL) AND (advancement_plan_id IS NOT NULL) AND (advancement_run_id IS NOT NULL) AND (advancement_revision IS NOT NULL) AND (advancement_revision >= 0)) OR ((action_type <> 'advance-current-graph'::text) AND (advancement_workspace_id IS NULL) AND (advancement_request_id IS NULL) AND (advancement_plan_id IS NULL) AND (advancement_run_id IS NULL) AND (advancement_revision IS NULL))));

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_run_fk FOREIGN KEY (advancement_run_id, advancement_request_id) REFERENCES cpk_activity_runs(run_id, request_id);

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_request_plan_fk FOREIGN KEY (advancement_request_id, advancement_plan_id) REFERENCES cpk_execution_requests(request_id, plan_id);

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_request_workspace_fk FOREIGN KEY (advancement_request_id, advancement_workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id);

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_plan_session_fk FOREIGN KEY (advancement_plan_id, session_id) REFERENCES cpk_activity_plans(plan_id, session_id);

ALTER TABLE ONLY cpk_operation_actions ADD CONSTRAINT cpk_action_advancement_revision_fk FOREIGN KEY (advancement_plan_id, advancement_revision) REFERENCES cpk_activity_plans(plan_id, desired_graph_revision);

CREATE INDEX cpk_action_advancement_workspace_revision ON cpk_operation_actions USING btree (advancement_workspace_id, advancement_revision DESC, action_id) WHERE (action_type = 'advance-current-graph'::text);

ALTER TABLE ONLY cpk_activity_events ADD COLUMN advancement_workspace_id text;

ALTER TABLE ONLY cpk_activity_events ADD COLUMN advancement_request_id text;

ALTER TABLE ONLY cpk_activity_events ADD COLUMN advancement_plan_id text;

ALTER TABLE ONLY cpk_activity_events ADD COLUMN advancement_revision bigint;

ALTER TABLE ONLY cpk_activity_events ADD CONSTRAINT cpk_event_advancement_locator CHECK ((((event_type = 'current_graph_advanced'::text) AND (advancement_workspace_id IS NOT NULL) AND (advancement_request_id IS NOT NULL) AND (advancement_plan_id IS NOT NULL) AND (advancement_revision IS NOT NULL) AND (advancement_revision >= 0)) OR ((event_type <> 'current_graph_advanced'::text) AND (advancement_workspace_id IS NULL) AND (advancement_request_id IS NULL) AND (advancement_plan_id IS NULL) AND (advancement_revision IS NULL))));

ALTER TABLE ONLY cpk_activity_events ADD CONSTRAINT cpk_event_advancement_run_fk FOREIGN KEY (run_id, advancement_request_id) REFERENCES cpk_activity_runs(run_id, request_id);

ALTER TABLE ONLY cpk_activity_events ADD CONSTRAINT cpk_event_advancement_request_plan_fk FOREIGN KEY (advancement_request_id, advancement_plan_id) REFERENCES cpk_execution_requests(request_id, plan_id);

ALTER TABLE ONLY cpk_activity_events ADD CONSTRAINT cpk_event_advancement_request_workspace_fk FOREIGN KEY (advancement_request_id, advancement_workspace_id) REFERENCES cpk_execution_requests(request_id, workspace_id);

ALTER TABLE ONLY cpk_activity_events ADD CONSTRAINT cpk_event_advancement_revision_fk FOREIGN KEY (advancement_plan_id, advancement_revision) REFERENCES cpk_activity_plans(plan_id, desired_graph_revision);

CREATE INDEX cpk_event_advancement_workspace_revision ON cpk_activity_events USING btree (advancement_workspace_id, advancement_revision DESC, event_id) WHERE (event_type = 'current_graph_advanced'::text);

CREATE TABLE cpk_configuration_acceptances (
    workspace_id text NOT NULL,
    pinned_revision bigint NOT NULL,
    graph_id text NOT NULL,
    projection_id text NOT NULL,
    projection_digest text NOT NULL,
    action_id text NOT NULL,
    event_id text NOT NULL,
    run_id text NOT NULL,
    request_id text NOT NULL,
    plan_id text NOT NULL,
    slot_count integer NOT NULL,
    slot_digest text NOT NULL,
    installation_sources_preimage text NOT NULL,
    installation_source_count integer NOT NULL,
    installation_sources_digest text NOT NULL
);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_pkey PRIMARY KEY (workspace_id, pinned_revision);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_action_key UNIQUE (action_id);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_event_key UNIQUE (event_id);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_revision_check CHECK ((pinned_revision >= 0));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_count_check CHECK (((slot_count >= 0) AND (slot_count <= 256)));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_acceptance_installation_preimage_check CHECK ((octet_length(installation_sources_preimage) <= 1048576));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_acceptance_installation_count_check CHECK (((installation_source_count >= 0) AND (installation_source_count <= 1024)));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_acceptance_installation_digest_check CHECK ((installation_sources_digest ~ '^[0-9a-f]{64}$'::text));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_slot_digest_check CHECK ((slot_digest ~ '^[0-9a-f]{64}$'::text));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_projection_digest_check CHECK ((projection_digest ~ '^[0-9a-f]{64}$'::text));

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_action_fk FOREIGN KEY (action_id) REFERENCES cpk_operation_actions(action_id);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_event_fk FOREIGN KEY (event_id) REFERENCES cpk_activity_events(event_id);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_projection_workspace_fk FOREIGN KEY (projection_id, workspace_id) REFERENCES cpk_realized_graph_projections(projection_id, workspace_id);

ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_projection_source_fk FOREIGN KEY (projection_id, graph_id) REFERENCES cpk_realized_graph_projections(projection_id, source_authored_graph_id);

CREATE TABLE cpk_configuration_accepted_slots (
    workspace_id text NOT NULL,
    pinned_revision bigint NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    artifact_id text NOT NULL,
    source_run_id text NOT NULL,
    source_activity_id text NOT NULL,
    source_attempt integer NOT NULL,
    source_artifact_id text NOT NULL,
    birth_run_id text NOT NULL,
    birth_activity_id text NOT NULL,
    birth_attempt integer NOT NULL,
    birth_artifact_id text NOT NULL,
    full_ref_digest text NOT NULL
);

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_pkey PRIMARY KEY (workspace_id, pinned_revision, runtime_id, node_id, artifact_id);

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_digest_check CHECK ((full_ref_digest ~ '^[0-9a-f]{64}$'::text));

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_acceptance_fk FOREIGN KEY (workspace_id, pinned_revision) REFERENCES cpk_configuration_acceptances(workspace_id, pinned_revision);

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_source_fk FOREIGN KEY (source_run_id, source_activity_id, source_attempt, source_artifact_id) REFERENCES cpk_effect_configuration_refs(run_id, activity_id, attempt, artifact_id);

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_birth_fk FOREIGN KEY (birth_run_id, birth_activity_id, birth_attempt, birth_artifact_id) REFERENCES cpk_effect_configuration_refs(run_id, activity_id, attempt, artifact_id);

ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_configuration_accepted_slots_outcome_fk FOREIGN KEY (source_run_id, source_activity_id, source_attempt) REFERENCES cpk_effect_attempt_outcomes(run_id, activity_id, attempt);

CREATE INDEX cpk_configuration_slots_inverse ON cpk_configuration_accepted_slots USING btree (workspace_id, pinned_revision, full_ref_digest);

CREATE TABLE cpk_configuration_invocation_completions (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    request_fingerprint text NOT NULL,
    selection_fingerprint text NOT NULL,
    outcome_fingerprint text NOT NULL,
    CONSTRAINT cpk_configuration_completions_pkey PRIMARY KEY (run_id, activity_id, attempt),
    CONSTRAINT cpk_configuration_completions_identity_check CHECK (((attempt > 0) AND ((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_configuration_completions_workspace_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128))),
    CONSTRAINT cpk_configuration_completions_digest_check CHECK (((request_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (selection_fingerprint ~ '^[0-9a-f]{64}$'::text) AND (outcome_fingerprint ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT cpk_configuration_completions_intent_fk FOREIGN KEY (run_id, activity_id, attempt) REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt)
);

ALTER TABLE ONLY cpk_effect_attempt_outcomes ADD CONSTRAINT cpk_effect_outcomes_completion_key UNIQUE (run_id, activity_id, attempt, workspace_id, request_fingerprint, outcome_fingerprint);
ALTER TABLE ONLY cpk_configuration_invocation_completions ADD CONSTRAINT cpk_configuration_completions_outcome_fk FOREIGN KEY (run_id, activity_id, attempt, workspace_id, request_fingerprint, outcome_fingerprint) REFERENCES cpk_effect_attempt_outcomes(run_id, activity_id, attempt, workspace_id, request_fingerprint, outcome_fingerprint);

ALTER TABLE ONLY cpk_runtime_authorities ADD CONSTRAINT cpk_runtime_authorities_cleanup_key UNIQUE (registration_id, workspace_id, authority_ref, runtime_kind);
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_birth_material_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, ref_digest);
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_allocation_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_invocation_completions ADD CONSTRAINT cpk_configuration_completions_exact_key UNIQUE (run_id, activity_id, attempt, workspace_id, request_fingerprint, selection_fingerprint, outcome_fingerprint);
CREATE TABLE cpk_configuration_cleanup_reservations (
    cleanup_run_id text NOT NULL,
    cleanup_activity_id text NOT NULL,
    cleanup_attempt integer NOT NULL,
    workspace_id text NOT NULL,
    request_id text NOT NULL,
    request_fingerprint text NOT NULL,
    original_event_id text NOT NULL,
    plan_id text NOT NULL,
    approval_request_id text NOT NULL,
    approval_decision_id text NOT NULL,
    proposal_fingerprint text NOT NULL,
    runtime_id text NOT NULL,
    runtime_kind text NOT NULL,
    authority_ref text NOT NULL,
    registration_id text NOT NULL,
    candidate_count integer NOT NULL,
    invocation_count integer NOT NULL,
    claim_count integer NOT NULL,
    derivation_profile text DEFAULT 'configuration-cleanup-v1'::text NOT NULL
);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_pkey PRIMARY KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_workspace_key UNIQUE (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_intent_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, request_fingerprint, original_event_id) REFERENCES cpk_effect_attempt_intents (run_id, activity_id, attempt, request_fingerprint, original_event_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_run_fk FOREIGN KEY (cleanup_run_id, request_id) REFERENCES cpk_activity_runs (run_id, request_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_request_fk FOREIGN KEY (request_id, workspace_id) REFERENCES cpk_execution_requests (request_id, workspace_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_plan_fk FOREIGN KEY (request_id, plan_id) REFERENCES cpk_execution_requests (request_id, plan_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_approval_fk FOREIGN KEY (approval_decision_id, approval_request_id) REFERENCES cpk_approval_decisions (decision_id, request_id);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_authority_fk FOREIGN KEY (registration_id, workspace_id, authority_ref, runtime_kind) REFERENCES cpk_runtime_authorities (registration_id, workspace_id, authority_ref, runtime_kind);
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_counts_check CHECK ((((derivation_profile = 'configuration-cleanup-v1'::text) AND ((candidate_count >= 1) AND (candidate_count <= 32) AND (invocation_count >= 1) AND (invocation_count <= 256) AND (claim_count >= candidate_count) AND (claim_count <= 256) AND (claim_count >= invocation_count))) OR ((derivation_profile = 'configuration-cleanup-v2'::text) AND (candidate_count >= 1) AND (candidate_count <= 32) AND (invocation_count >= 0) AND (invocation_count <= claim_count) AND (claim_count <= 256) AND ((invocation_count = 0) = (claim_count = 0)))));
CREATE TABLE cpk_configuration_cleanup_members (
    cleanup_run_id text NOT NULL,
    cleanup_activity_id text NOT NULL,
    cleanup_attempt integer NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL,
    birth_run_id text NOT NULL,
    birth_activity_id text NOT NULL,
    birth_attempt integer NOT NULL,
    birth_artifact_id text NOT NULL,
    full_ref_digest text NOT NULL
);
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_pkey PRIMARY KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_allocation_key UNIQUE (workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_reservation_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id) REFERENCES cpk_configuration_cleanup_reservations (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id);
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_birth_fk FOREIGN KEY (birth_run_id, birth_activity_id, birth_attempt, birth_artifact_id, workspace_id, allocation_id, full_ref_digest) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, ref_digest);
CREATE TABLE cpk_configuration_invocation_closures (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    cleanup_run_id text NOT NULL,
    cleanup_activity_id text NOT NULL,
    cleanup_attempt integer NOT NULL,
    workspace_id text NOT NULL,
    request_fingerprint text NOT NULL,
    selection_fingerprint text NOT NULL,
    outcome_fingerprint text NOT NULL
);
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_pkey PRIMARY KEY (run_id, activity_id, attempt);
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_cleanup_key UNIQUE (run_id, activity_id, attempt, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id);
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_reservation_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id) REFERENCES cpk_configuration_cleanup_reservations (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id);
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_completion_fk FOREIGN KEY (run_id, activity_id, attempt, workspace_id, request_fingerprint, selection_fingerprint, outcome_fingerprint) REFERENCES cpk_configuration_invocation_completions (run_id, activity_id, attempt, workspace_id, request_fingerprint, selection_fingerprint, outcome_fingerprint);
CREATE INDEX cpk_invocation_closures_cleanup ON cpk_configuration_invocation_closures USING btree (cleanup_run_id, cleanup_activity_id, cleanup_attempt, run_id, activity_id, attempt);
CREATE TABLE cpk_configuration_claim_closures (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    artifact_id text NOT NULL,
    cleanup_run_id text NOT NULL,
    cleanup_activity_id text NOT NULL,
    cleanup_attempt integer NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL
);
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_pkey PRIMARY KEY (run_id, activity_id, attempt, artifact_id);
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_locator_key UNIQUE (run_id, activity_id, attempt, artifact_id, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_invocation_fk FOREIGN KEY (run_id, activity_id, attempt, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id) REFERENCES cpk_configuration_invocation_closures (run_id, activity_id, attempt, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id);
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_member_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id) REFERENCES cpk_configuration_cleanup_members (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_ref_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id);
CREATE INDEX cpk_claim_closures_cleanup ON cpk_configuration_claim_closures USING btree (cleanup_run_id, cleanup_activity_id, cleanup_attempt, run_id, activity_id, attempt, artifact_id);
CREATE TABLE cpk_configuration_cleanup_member_outcomes (
    cleanup_run_id text NOT NULL,
    cleanup_activity_id text NOT NULL,
    cleanup_attempt integer NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL,
    request_fingerprint text NOT NULL,
    outcome_fingerprint text NOT NULL,
    status text NOT NULL,
    reason text
);
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_pkey PRIMARY KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_member_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id) REFERENCES cpk_configuration_cleanup_members (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_outcome_fk FOREIGN KEY (cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, request_fingerprint, outcome_fingerprint) REFERENCES cpk_effect_attempt_outcomes (run_id, activity_id, attempt, workspace_id, request_fingerprint, outcome_fingerprint);
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_status_check CHECK ((status = ANY (ARRAY['removed'::text, 'already-absent'::text, 'retained-in-use'::text, 'refused'::text, 'unknown'::text])));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_reason_check CHECK ((((status = ANY (ARRAY['removed'::text, 'already-absent'::text])) AND (reason IS NULL)) OR ((status <> ALL (ARRAY['removed'::text, 'already-absent'::text])) AND (reason IS NOT NULL) AND (reason = ANY (ARRAY['in-use'::text, 'ownership-mismatch'::text, 'provenance-unproven'::text, 'authority-refused'::text, 'provider-uncertain'::text, 'not-attempted'::text])))));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_cleanup_run_id_check CHECK (((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_cleanup_activity_id_check CHECK (((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_cleanup_attempt_check CHECK ((cleanup_attempt > 0));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_request_id_check CHECK (((octet_length(request_id) >= 1) AND (octet_length(request_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_original_event_id_check CHECK (((octet_length(original_event_id) >= 1) AND (octet_length(original_event_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_plan_id_check CHECK (((octet_length(plan_id) >= 1) AND (octet_length(plan_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_approval_request_id_check CHECK (((octet_length(approval_request_id) >= 1) AND (octet_length(approval_request_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_approval_decision_id_check CHECK (((octet_length(approval_decision_id) >= 1) AND (octet_length(approval_decision_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_proposal_fingerprint_check CHECK ((proposal_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_runtime_id_check CHECK (((octet_length(runtime_id) >= 1) AND (octet_length(runtime_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_authority_ref_check CHECK (((octet_length(authority_ref) >= 1) AND (octet_length(authority_ref) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_reservations ADD CONSTRAINT cpk_cleanup_reservations_registration_id_check CHECK (((octet_length(registration_id) >= 1) AND (octet_length(registration_id) <= 2048)));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_cleanup_run_id_check CHECK (((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_cleanup_activity_id_check CHECK (((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_cleanup_attempt_check CHECK ((cleanup_attempt > 0));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_allocation_id_check CHECK (((octet_length(allocation_id) >= 1) AND (octet_length(allocation_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_birth_run_id_check CHECK (((birth_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_birth_activity_id_check CHECK (((birth_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_birth_attempt_check CHECK ((birth_attempt > 0));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_birth_artifact_id_check CHECK (((octet_length(birth_artifact_id) >= 1) AND (octet_length(birth_artifact_id) <= 63)));
ALTER TABLE ONLY cpk_configuration_cleanup_members ADD CONSTRAINT cpk_cleanup_members_full_ref_digest_check CHECK ((full_ref_digest ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_run_id_check CHECK (((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_activity_id_check CHECK (((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_attempt_check CHECK ((attempt > 0));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_cleanup_run_id_check CHECK (((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_cleanup_activity_id_check CHECK (((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_cleanup_attempt_check CHECK ((cleanup_attempt > 0));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_selection_fingerprint_check CHECK ((selection_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_invocation_closures ADD CONSTRAINT cpk_invocation_closures_outcome_fingerprint_check CHECK ((outcome_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_run_id_check CHECK (((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_activity_id_check CHECK (((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_attempt_check CHECK ((attempt > 0));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_artifact_id_check CHECK (((octet_length(artifact_id) >= 1) AND (octet_length(artifact_id) <= 63)));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_cleanup_run_id_check CHECK (((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_cleanup_activity_id_check CHECK (((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_cleanup_attempt_check CHECK ((cleanup_attempt > 0));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_claim_closures ADD CONSTRAINT cpk_claim_closures_allocation_id_check CHECK (((octet_length(allocation_id) >= 1) AND (octet_length(allocation_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_cleanup_run_id_check CHECK (((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_cleanup_activity_id_check CHECK (((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_cleanup_attempt_check CHECK ((cleanup_attempt > 0));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_allocation_id_check CHECK (((octet_length(allocation_id) >= 1) AND (octet_length(allocation_id) <= 128)));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_cleanup_member_outcomes ADD CONSTRAINT cpk_cleanup_member_outcomes_outcome_fingerprint_check CHECK ((outcome_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN cleanup_run_id text;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN cleanup_activity_id text;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN cleanup_attempt integer;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN accepted_revision bigint;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN disposition_kind text GENERATED ALWAYS AS (CASE WHEN accepted_revision IS NOT NULL THEN 'accepted-current' WHEN cleanup_run_id IS NOT NULL THEN 'cleanup-closed' ELSE 'outstanding' END) STORED NOT NULL;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_accepted_revision_check CHECK ((accepted_revision >= 0) AND (accepted_revision <= 9007199254740991));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_disposition_shape_check CHECK ((accepted_revision IS NULL) OR ((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL)));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD COLUMN protective boolean GENERATED ALWAYS AS (((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL) AND (accepted_revision IS NULL))) STORED NOT NULL;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_cleanup_shape_check CHECK ((((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL)) OR ((cleanup_run_id IS NOT NULL) AND (cleanup_activity_id IS NOT NULL) AND (cleanup_attempt IS NOT NULL))));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_cleanup_identity_check CHECK (((cleanup_attempt > 0) AND ((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_closure_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id) REFERENCES cpk_configuration_claim_closures (run_id, activity_id, attempt, artifact_id, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_disposition_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind);
CREATE INDEX cpk_configuration_refs_active_allocation ON cpk_effect_configuration_refs USING btree (workspace_id, allocation_id, run_id, activity_id, attempt, artifact_id) WHERE protective;
CREATE INDEX cpk_configuration_refs_active_slot ON cpk_effect_configuration_refs USING btree (workspace_id, runtime_id, node_id, artifact_id, run_id, activity_id, attempt) WHERE protective;
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN cleanup_run_id text;
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN cleanup_activity_id text;
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN cleanup_attempt integer;
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN accepted_revision bigint;
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN disposition_kind text GENERATED ALWAYS AS (CASE WHEN accepted_revision IS NOT NULL THEN 'accepted-current' WHEN cleanup_run_id IS NOT NULL THEN 'cleanup-closed' ELSE 'outstanding' END) STORED NOT NULL;
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_accepted_revision_check CHECK ((accepted_revision >= 0) AND (accepted_revision <= 9007199254740991));
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_disposition_shape_check CHECK ((accepted_revision IS NULL) OR ((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL)));
ALTER TABLE ONLY cpk_configuration_claims ADD COLUMN protective boolean GENERATED ALWAYS AS (((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL) AND (accepted_revision IS NULL))) STORED NOT NULL;
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_cleanup_shape_check CHECK ((((cleanup_run_id IS NULL) AND (cleanup_activity_id IS NULL) AND (cleanup_attempt IS NULL)) OR ((cleanup_run_id IS NOT NULL) AND (cleanup_activity_id IS NOT NULL) AND (cleanup_attempt IS NOT NULL))));
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_cleanup_identity_check CHECK (((cleanup_attempt > 0) AND ((cleanup_run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text) AND ((cleanup_activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)));
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_closure_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id) REFERENCES cpk_configuration_claim_closures (run_id, activity_id, attempt, artifact_id, cleanup_run_id, cleanup_activity_id, cleanup_attempt, workspace_id, allocation_id);
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_disposition_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind);
CREATE INDEX cpk_configuration_claims_active_allocation ON cpk_configuration_claims USING btree (workspace_id, allocation_id, run_id, activity_id, attempt, artifact_id) WHERE protective;
CREATE INDEX cpk_configuration_claims_active_slot ON cpk_configuration_claims USING btree (workspace_id, runtime_id, node_id, artifact_id, run_id, activity_id, attempt) WHERE protective;
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_disposition_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind) REFERENCES cpk_configuration_claims (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_disposition_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id, disposition_kind) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE cpk_configuration_claim_transfers (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    artifact_id text NOT NULL,
    workspace_id text NOT NULL,
    allocation_id text NOT NULL,
    runtime_id text NOT NULL,
    node_id text NOT NULL,
    ref_digest text NOT NULL,
    request_fingerprint text NOT NULL,
    selection_fingerprint text NOT NULL,
    outcome_fingerprint text NOT NULL,
    acceptance_revision bigint NOT NULL
);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_pkey PRIMARY KEY (run_id, activity_id, attempt, artifact_id);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_revision_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, acceptance_revision);
ALTER TABLE ONLY cpk_configuration_acceptances ADD CONSTRAINT cpk_configuration_acceptances_run_key UNIQUE (workspace_id, pinned_revision, run_id);
ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_accepted_slots_source_key UNIQUE (workspace_id, pinned_revision, runtime_id, node_id, artifact_id, source_run_id, source_activity_id, source_attempt, full_ref_digest);
ALTER TABLE ONLY cpk_configuration_accepted_slots ADD CONSTRAINT cpk_accepted_slots_artifact_check CHECK ((source_artifact_id = artifact_id));
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_accepted_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision);
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_accepted_key UNIQUE (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_material_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, ref_digest) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, ref_digest);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_scope_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, runtime_id, node_id);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_completion_fk FOREIGN KEY (run_id, activity_id, attempt, workspace_id, request_fingerprint, selection_fingerprint, outcome_fingerprint) REFERENCES cpk_configuration_invocation_completions (run_id, activity_id, attempt, workspace_id, request_fingerprint, selection_fingerprint, outcome_fingerprint);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_acceptance_fk FOREIGN KEY (workspace_id, acceptance_revision, run_id) REFERENCES cpk_configuration_acceptances (workspace_id, pinned_revision, run_id);
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_slot_fk FOREIGN KEY (workspace_id, acceptance_revision, runtime_id, node_id, artifact_id, run_id, activity_id, attempt, ref_digest) REFERENCES cpk_configuration_accepted_slots (workspace_id, pinned_revision, runtime_id, node_id, artifact_id, source_run_id, source_activity_id, source_attempt, full_ref_digest);
ALTER TABLE ONLY cpk_effect_configuration_refs ADD CONSTRAINT cpk_configuration_refs_transfer_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision) REFERENCES cpk_configuration_claim_transfers (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, acceptance_revision) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_ref_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, acceptance_revision) REFERENCES cpk_effect_configuration_refs (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_configuration_claims ADD CONSTRAINT cpk_configuration_claims_transfer_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision) REFERENCES cpk_configuration_claim_transfers (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, acceptance_revision) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_claim_fk FOREIGN KEY (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, acceptance_revision) REFERENCES cpk_configuration_claims (run_id, activity_id, attempt, artifact_id, workspace_id, allocation_id, accepted_revision) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_run_id_check CHECK (((run_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_activity_id_check CHECK (((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_attempt_check CHECK ((attempt > 0));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_artifact_id_check CHECK (((artifact_id COLLATE "C") ~ '^[a-z][a-z0-9-]{0,62}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_workspace_id_check CHECK (((workspace_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_allocation_id_check CHECK (((allocation_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_runtime_id_check CHECK (((runtime_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_node_id_check CHECK (((node_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_ref_digest_check CHECK ((ref_digest ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_selection_fingerprint_check CHECK ((selection_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_outcome_fingerprint_check CHECK ((outcome_fingerprint ~ '^[0-9a-f]{64}$'::text));
ALTER TABLE ONLY cpk_configuration_claim_transfers ADD CONSTRAINT cpk_claim_transfers_acceptance_revision_check CHECK (((acceptance_revision >= 0) AND (acceptance_revision <= '9007199254740991'::bigint)));

CREATE TABLE cpk_delegation_key_generation_attempts (
    workspace_id text NOT NULL,
    command_kind text NOT NULL,
    request_id text NOT NULL,
    intent_descriptor jsonb NOT NULL,
    intent_fingerprint text NOT NULL,
    state text NOT NULL,
    fence bigint NOT NULL,
    claim_kind text,
    receipt_descriptor jsonb,
    reference_registration_id text,
    key_registration_id text,
    created_at timestamp(6) with time zone NOT NULL,
    updated_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_delegation_key_generation_attempts_workspace_check CHECK ((workspace_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_delegation_key_generation_attempts_kind_check CHECK ((command_kind = 'delegation-key.generate'::text)),
    CONSTRAINT cpk_delegation_key_generation_attempts_request_check CHECK ((request_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_delegation_key_generation_attempts_intent_check CHECK (((jsonb_typeof(intent_descriptor) = 'object'::text) AND (octet_length((intent_descriptor)::text) <= 16384))),
    CONSTRAINT cpk_delegation_key_generation_attempts_fingerprint_check CHECK ((intent_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_delegation_key_generation_attempts_state_check CHECK ((state = ANY (ARRAY['intended'::text, 'dispatching'::text, 'uncertain'::text, 'receipt-recorded'::text, 'admitted'::text, 'refused'::text, 'failed-definite'::text]))),
    CONSTRAINT cpk_delegation_key_generation_attempts_fence_check CHECK ((fence >= 0)),
    CONSTRAINT cpk_delegation_key_generation_attempts_claim_check CHECK ((claim_kind = ANY (ARRAY['initial'::text, 'reconcile-provider'::text, 'reconcile-admission'::text]))),
    CONSTRAINT cpk_delegation_key_generation_attempts_dispatch_check CHECK ((((state = 'intended'::text) AND (fence = 0) AND (claim_kind IS NULL)) OR ((state <> 'intended'::text) AND (fence > 0) AND (claim_kind IS NOT NULL)))),
    CONSTRAINT cpk_delegation_key_generation_attempts_receipt_check CHECK (((jsonb_typeof(receipt_descriptor) = 'object'::text) AND (octet_length((receipt_descriptor)::text) <= 16384))),
    CONSTRAINT cpk_delegation_key_generation_attempts_receipt_state_check CHECK (((state = ANY (ARRAY['receipt-recorded'::text, 'admitted'::text])) = (receipt_descriptor IS NOT NULL))),
    CONSTRAINT cpk_delegation_key_generation_attempts_admission_check CHECK ((((state = 'admitted'::text) = (reference_registration_id IS NOT NULL)) AND ((state = 'admitted'::text) = (key_registration_id IS NOT NULL)))),
    CONSTRAINT cpk_delegation_key_generation_attempts_admission_claim_check CHECK (((claim_kind <> 'reconcile-admission'::text) OR (receipt_descriptor IS NOT NULL))),
    CONSTRAINT cpk_delegation_key_generation_attempts_time_check CHECK ((updated_at >= created_at)),
    CONSTRAINT cpk_delegation_key_generation_attempts_pkey PRIMARY KEY (workspace_id, command_kind, request_id),
    CONSTRAINT cpk_delegation_key_generation_attempts_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces (workspace_id),
    CONSTRAINT cpk_delegation_key_generation_attempts_reference_fk FOREIGN KEY (reference_registration_id, workspace_id) REFERENCES cpk_secret_references (registration_id, workspace_id),
    CONSTRAINT cpk_delegation_key_generation_attempts_key_fk FOREIGN KEY (key_registration_id, workspace_id) REFERENCES cpk_delegation_signing_keys (registration_id, workspace_id)
);

CREATE TABLE cpk_secret_material_provision_attempts (
    workspace_id text NOT NULL,
    command_kind text NOT NULL,
    request_id text NOT NULL,
    provider_registration_id text NOT NULL,
    intent_descriptor jsonb NOT NULL,
    intent_fingerprint text NOT NULL,
    state text NOT NULL,
    receipt_descriptor jsonb,
    reference_registration_id text,
    created_at timestamp(6) with time zone NOT NULL,
    updated_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_secret_material_provision_attempts_admission_check CHECK (((state = 'admitted'::text) = (reference_registration_id IS NOT NULL))),
    CONSTRAINT cpk_secret_material_provision_attempts_fingerprint_check CHECK ((intent_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_secret_material_provision_attempts_intent_check CHECK (((jsonb_typeof(intent_descriptor) = 'object'::text) AND (octet_length((intent_descriptor)::text) <= 16384))),
    CONSTRAINT cpk_secret_material_provision_attempts_kind_check CHECK ((command_kind = 'secret-material.provision'::text)),
    CONSTRAINT cpk_secret_material_provision_attempts_pkey PRIMARY KEY (workspace_id, command_kind, request_id),
    CONSTRAINT cpk_secret_material_provision_attempts_provider_fk FOREIGN KEY (provider_registration_id, workspace_id) REFERENCES cpk_secret_providers (registration_id, workspace_id),
    CONSTRAINT cpk_secret_material_provision_attempts_receipt_check CHECK (((jsonb_typeof(receipt_descriptor) = 'object'::text) AND (octet_length((receipt_descriptor)::text) <= 16384))),
    CONSTRAINT cpk_secret_material_provision_attempts_receipt_state_check CHECK (((state = ANY (ARRAY['receipt-recorded'::text, 'admitted'::text])) = (receipt_descriptor IS NOT NULL))),
    CONSTRAINT cpk_secret_material_provision_attempts_reference_fk FOREIGN KEY (reference_registration_id, workspace_id) REFERENCES cpk_secret_references (registration_id, workspace_id),
    CONSTRAINT cpk_secret_material_provision_attempts_request_check CHECK ((request_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_secret_material_provision_attempts_state_check CHECK ((state = ANY (ARRAY['intended'::text, 'dispatching'::text, 'uncertain'::text, 'receipt-recorded'::text, 'admitted'::text, 'refused'::text, 'failed-definite'::text]))),
    CONSTRAINT cpk_secret_material_provision_attempts_time_check CHECK ((updated_at >= created_at)),
    CONSTRAINT cpk_secret_material_provision_attempts_workspace_check CHECK ((workspace_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text)),
    CONSTRAINT cpk_secret_material_provision_attempts_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces (workspace_id)
);

CREATE TABLE cpk_workspace_permission_installation (
    singleton boolean NOT NULL,
    installation_id text NOT NULL,
    receipt jsonb NOT NULL,
    CONSTRAINT cpk_workspace_permission_installation_pkey PRIMARY KEY (singleton),
    CONSTRAINT cpk_workspace_permission_installation_unique_0 UNIQUE (installation_id),
    CONSTRAINT cpk_workspace_permission_installation_singleton_check CHECK (singleton),
    CONSTRAINT cpk_workspace_permission_installation_receipt_check CHECK (((jsonb_typeof(receipt) = 'object'::text) AND (octet_length((receipt)::text) <= 32768))),
    CONSTRAINT cpk_workspace_permission_installation_installation_id_check CHECK (((octet_length(installation_id) >= 1) AND (octet_length(installation_id) <= 512)))
);

CREATE TABLE cpk_workspace_permissions (
    installation_id text NOT NULL,
    workspace_id text NOT NULL,
    issuer text NOT NULL,
    subject_id text NOT NULL,
    kind text NOT NULL,
    scopes jsonb NOT NULL,
    revision bigint NOT NULL,
    CONSTRAINT cpk_workspace_permissions_pkey PRIMARY KEY (installation_id, workspace_id, issuer, subject_id, kind),
    CONSTRAINT cpk_workspace_permissions_kind_check CHECK ((kind = ANY (ARRAY['operator'::text, 'service'::text, 'worker'::text]))),
    CONSTRAINT cpk_workspace_permissions_scopes_check CHECK (((jsonb_typeof(scopes) = 'array'::text) AND (octet_length((scopes)::text) <= 8192))),
    CONSTRAINT cpk_workspace_permissions_revision_check CHECK ((revision >= 0)),
    CONSTRAINT cpk_workspace_permissions_installation_id_check CHECK (((octet_length(installation_id) >= 1) AND (octet_length(installation_id) <= 512))),
    CONSTRAINT cpk_workspace_permissions_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 512))),
    CONSTRAINT cpk_workspace_permissions_issuer_check CHECK (((octet_length(issuer) >= 1) AND (octet_length(issuer) <= 512))),
    CONSTRAINT cpk_workspace_permissions_subject_id_check CHECK (((octet_length(subject_id) >= 1) AND (octet_length(subject_id) <= 512))),
    CONSTRAINT cpk_workspace_permissions_kind_bound_check CHECK (((octet_length(kind) >= 1) AND (octet_length(kind) <= 512))),
    CONSTRAINT cpk_workspace_permissions_fk_0 FOREIGN KEY (installation_id) REFERENCES cpk_workspace_permission_installation (installation_id),
    CONSTRAINT cpk_workspace_permissions_fk_1 FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces (workspace_id)
);

CREATE TABLE cpk_workspace_permission_receipts (
    installation_id text NOT NULL,
    workspace_id text NOT NULL,
    issuer text NOT NULL,
    subject_id text NOT NULL,
    kind text NOT NULL,
    idempotency_key text NOT NULL,
    revision bigint NOT NULL,
    intent_fingerprint text NOT NULL,
    receipt jsonb NOT NULL,
    CONSTRAINT cpk_workspace_permission_receipts_pkey PRIMARY KEY (installation_id, workspace_id, issuer, subject_id, kind, idempotency_key),
    CONSTRAINT cpk_workspace_permission_receipts_unique_0 UNIQUE (installation_id, workspace_id, issuer, subject_id, kind, revision),
    CONSTRAINT cpk_workspace_permission_receipts_receipt_check CHECK (((jsonb_typeof(receipt) = 'object'::text) AND (octet_length((receipt)::text) <= 16384))),
    CONSTRAINT cpk_workspace_permission_receipts_installation_id_check CHECK (((octet_length(installation_id) >= 1) AND (octet_length(installation_id) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_issuer_check CHECK (((octet_length(issuer) >= 1) AND (octet_length(issuer) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_subject_id_check CHECK (((octet_length(subject_id) >= 1) AND (octet_length(subject_id) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_kind_check CHECK (((octet_length(kind) >= 1) AND (octet_length(kind) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_idempotency_key_check CHECK (((octet_length(idempotency_key) >= 1) AND (octet_length(idempotency_key) <= 200))),
    CONSTRAINT cpk_workspace_permission_receipts_intent_fingerprint_check CHECK (((octet_length(intent_fingerprint) >= 1) AND (octet_length(intent_fingerprint) <= 512))),
    CONSTRAINT cpk_workspace_permission_receipts_fk_0 FOREIGN KEY (installation_id, workspace_id, issuer, subject_id, kind) REFERENCES cpk_workspace_permissions (installation_id, workspace_id, issuer, subject_id, kind)
);

CREATE TABLE cpk_workspace_administration_receipts (
    installation_id text NOT NULL,
    issuer text NOT NULL,
    subject_id text NOT NULL,
    kind text NOT NULL,
    idempotency_key text NOT NULL,
    workspace_id text NOT NULL,
    intent_fingerprint text NOT NULL,
    receipt jsonb NOT NULL,
    CONSTRAINT cpk_workspace_administration_receipts_pkey PRIMARY KEY (installation_id, issuer, subject_id, kind, idempotency_key),
    CONSTRAINT cpk_workspace_administration_receipts_receipt_check CHECK (((jsonb_typeof(receipt) = 'object'::text) AND (octet_length((receipt)::text) <= 16384))),
    CONSTRAINT cpk_workspace_administration_receipts_installation_id_check CHECK (((octet_length(installation_id) >= 1) AND (octet_length(installation_id) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_issuer_check CHECK (((octet_length(issuer) >= 1) AND (octet_length(issuer) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_subject_id_check CHECK (((octet_length(subject_id) >= 1) AND (octet_length(subject_id) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_kind_check CHECK (((octet_length(kind) >= 1) AND (octet_length(kind) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_idempotency_key_check CHECK (((octet_length(idempotency_key) >= 1) AND (octet_length(idempotency_key) <= 200))),
    CONSTRAINT cpk_workspace_administration_receipts_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_intent_fingerprint_check CHECK (((octet_length(intent_fingerprint) >= 1) AND (octet_length(intent_fingerprint) <= 512))),
    CONSTRAINT cpk_workspace_administration_receipts_fk_0 FOREIGN KEY (installation_id) REFERENCES cpk_workspace_permission_installation (installation_id),
    CONSTRAINT cpk_workspace_administration_receipts_fk_1 FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces (workspace_id)
);
CREATE TABLE cpk_managed_runtime_assignments (
    assignment_id text NOT NULL,
    installation_id text NOT NULL,
    workspace_id text NOT NULL,
    runtime_id text NOT NULL,
    authority_ref text NOT NULL,
    registration_id text NOT NULL,
    capability_id text NOT NULL,
    status text NOT NULL,
    revision bigint NOT NULL,
    runtime_kind text DEFAULT 'docker'::text NOT NULL,
    CONSTRAINT cpk_managed_runtime_assignments_pkey PRIMARY KEY (assignment_id),
    CONSTRAINT cpk_managed_runtime_assignments_scope_key UNIQUE (installation_id, workspace_id, runtime_id, authority_ref),
    CONSTRAINT cpk_managed_runtime_assignments_assignment_id_check CHECK (((octet_length(assignment_id) >= 1) AND (octet_length(assignment_id) <= 512))),
    CONSTRAINT cpk_managed_runtime_assignments_installation_id_check CHECK (((octet_length(installation_id) >= 1) AND (octet_length(installation_id) <= 512))),
    CONSTRAINT cpk_managed_runtime_assignments_workspace_id_check CHECK (((octet_length(workspace_id) >= 1) AND (octet_length(workspace_id) <= 512))),
    CONSTRAINT cpk_managed_runtime_assignments_runtime_id_check CHECK (((octet_length(runtime_id) >= 1) AND (octet_length(runtime_id) <= 512))),
    CONSTRAINT cpk_managed_runtime_assignments_authority_ref_check CHECK (((octet_length(authority_ref) >= 1) AND (octet_length(authority_ref) <= 128))),
    CONSTRAINT cpk_managed_runtime_assignments_registration_id_check CHECK (((octet_length(registration_id) >= 1) AND (octet_length(registration_id) <= 512))),
    CONSTRAINT cpk_managed_runtime_assignments_capability_id_check CHECK (((octet_length(capability_id) >= 1) AND (octet_length(capability_id) <= 128))),
    CONSTRAINT cpk_managed_runtime_assignments_status_check CHECK ((status = ANY (ARRAY['active'::text, 'revoked'::text]))),
    CONSTRAINT cpk_managed_runtime_assignments_revision_check CHECK ((revision >= 0)),
    CONSTRAINT cpk_managed_runtime_assignments_runtime_kind_check CHECK ((runtime_kind = 'docker'::text)),
    CONSTRAINT cpk_managed_runtime_assignments_installation_fk FOREIGN KEY (installation_id) REFERENCES cpk_workspace_permission_installation (installation_id),
    CONSTRAINT cpk_managed_runtime_assignments_registration_fk FOREIGN KEY (registration_id, workspace_id, authority_ref, runtime_kind) REFERENCES cpk_runtime_authorities (registration_id, workspace_id, authority_ref, runtime_kind)
);

CREATE TABLE cpk_managed_runtime_assignment_receipts (
    assignment_id text NOT NULL,
    revision bigint NOT NULL,
    idempotency_key text,
    intent_fingerprint text,
    receipt jsonb NOT NULL,
    CONSTRAINT cpk_managed_runtime_assignment_receipts_pkey PRIMARY KEY (assignment_id, revision),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_command_key UNIQUE (assignment_id, idempotency_key),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_revision_check CHECK ((revision > 0)),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_idempotency_key_check CHECK (((octet_length(idempotency_key) >= 1) AND (octet_length(idempotency_key) <= 200))),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_fingerprint_check CHECK ((intent_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_command_shape_check CHECK (((idempotency_key IS NULL) = (intent_fingerprint IS NULL))),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_receipt_check CHECK (((jsonb_typeof(receipt) = 'object'::text) AND (octet_length((receipt)::text) <= 32768))),
    CONSTRAINT cpk_managed_runtime_assignment_receipts_assignment_fk FOREIGN KEY (assignment_id) REFERENCES cpk_managed_runtime_assignments (assignment_id)
);
CREATE TABLE cpk_execution_command_invocations (
    invocation_id text NOT NULL,
    version integer NOT NULL,
    run_id text NOT NULL,
    command_key text NOT NULL,
    parent_fingerprint text NOT NULL,
    workspace_id text NOT NULL,
    activity_id text NOT NULL,
    kind text NOT NULL,
    slot_key text NOT NULL,
    target_fingerprint text NOT NULL,
    attempt integer,
    original_event_id text,
    request_fingerprint text,
    authorization_id text,
    disposition text NOT NULL,
    decision_at timestamp(6) with time zone,
    outcome text,
    completed_at timestamp(6) with time zone,
    descriptor jsonb NOT NULL,
    CONSTRAINT cpk_execution_command_invocations_pkey PRIMARY KEY (invocation_id),
    CONSTRAINT cpk_invocations_slot_key UNIQUE (run_id, command_key, activity_id, kind, slot_key),
    CONSTRAINT cpk_invocations_version_check CHECK ((version = 1)),
    CONSTRAINT cpk_invocations_identity_check CHECK ((((invocation_id COLLATE "C") ~ '^[0-9a-f]{64}$'::text) AND ((parent_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'::text) AND ((target_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'::text) AND ((activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'::text))),
    CONSTRAINT cpk_invocations_kind_check CHECK ((kind = ANY (ARRAY['endpoint-observation'::text, 'secret-resolution'::text, 'signed-health-transport'::text, 'prepared-runtime-dispatch'::text, 'reconciliation-observation'::text, 'ordinary-verification-acquisition'::text, 'ordinary-verification-check'::text, 'ingress-provider-create'::text, 'ingress-custody-write'::text, 'ingress-custody-revoke'::text, 'ingress-provider-remove'::text]))),
    CONSTRAINT cpk_invocations_slot_check CHECK (((((kind = 'secret-resolution'::text) AND (authorization_id IS NOT NULL) AND ((authorization_id COLLATE "C") ~ '^suse_[0-9a-f]{64}$'::text) AND (slot_key = authorization_id)) OR ((kind = 'ordinary-verification-check'::text) AND (authorization_id IS NULL) AND (slot_key = target_fingerprint)) OR ((kind <> ALL (ARRAY['secret-resolution'::text, 'ordinary-verification-check'::text])) AND (authorization_id IS NULL) AND (slot_key = 'singleton'::text))) IS TRUE)),
    CONSTRAINT cpk_invocations_attempt_check CHECK (((((attempt IS NULL) AND (original_event_id IS NULL) AND (request_fingerprint IS NULL)) OR ((attempt > 0) AND (original_event_id IS NOT NULL) AND ((request_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'::text))) IS TRUE)),
    CONSTRAINT cpk_invocations_final_attempt_check CHECK (((kind <> ALL (ARRAY['signed-health-transport'::text, 'prepared-runtime-dispatch'::text, 'reconciliation-observation'::text, 'ordinary-verification-acquisition'::text, 'ordinary-verification-check'::text])) OR (attempt IS NOT NULL))),
    CONSTRAINT cpk_invocations_state_check CHECK (((((disposition = 'planned'::text) AND (kind = ANY (ARRAY['signed-health-transport'::text, 'prepared-runtime-dispatch'::text, 'ordinary-verification-acquisition'::text])) AND (decision_at IS NULL) AND (outcome IS NULL) AND (completed_at IS NULL)) OR ((disposition = 'denied'::text) AND (decision_at IS NOT NULL) AND (outcome IS NULL) AND (completed_at IS NULL)) OR ((disposition = 'admitted'::text) AND (decision_at IS NOT NULL) AND (((outcome = 'pending'::text) AND (completed_at IS NULL)) OR ((outcome = ANY (ARRAY['returned'::text, 'failed'::text, 'unknown'::text])) AND (completed_at IS NOT NULL))))) IS TRUE)),
    CONSTRAINT cpk_invocations_descriptor_check CHECK (((jsonb_typeof(descriptor) = 'object'::text) AND (octet_length((descriptor)::text) <= 8192))),
    CONSTRAINT cpk_invocations_parent_fk FOREIGN KEY (run_id, command_key) REFERENCES cpk_execution_command_receipts(run_id, idempotency_key),
    CONSTRAINT cpk_invocations_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id),
    CONSTRAINT cpk_invocations_attempt_fk FOREIGN KEY (run_id, activity_id, attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt),
    CONSTRAINT cpk_invocations_intent_fk FOREIGN KEY (run_id, activity_id, attempt, request_fingerprint, original_event_id) REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt, request_fingerprint, original_event_id),
    CONSTRAINT cpk_invocations_authorization_fk FOREIGN KEY (authorization_id, workspace_id) REFERENCES cpk_secret_use_authorizations(authorization_id, workspace_id)
);
CREATE INDEX cpk_invocations_command_page ON cpk_execution_command_invocations (run_id, command_key, invocation_id);

CREATE TABLE cpk_runtime_effect_origins (
    run_id text NOT NULL,
    activity_id text NOT NULL,
    attempt integer NOT NULL,
    workspace_id text NOT NULL,
    command_key text NOT NULL,
    parent_fingerprint text NOT NULL,
    request_fingerprint text NOT NULL,
    original_event_id text NOT NULL,
    runtime_registration_id text NOT NULL,
    descriptor jsonb NOT NULL,
    CONSTRAINT cpk_runtime_effect_origins_pkey PRIMARY KEY (run_id, activity_id, attempt),
    CONSTRAINT cpk_runtime_origins_attempt_check CHECK ((attempt > 0)),
    CONSTRAINT cpk_runtime_origins_descriptor_check CHECK (((jsonb_typeof(descriptor) = 'object'::text) AND (octet_length((descriptor)::text) <= 8192))),
    CONSTRAINT cpk_runtime_origins_parent_fk FOREIGN KEY (run_id, command_key) REFERENCES cpk_execution_command_receipts(run_id, idempotency_key),
    CONSTRAINT cpk_runtime_origins_workspace_fk FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id),
    CONSTRAINT cpk_runtime_origins_intent_fk FOREIGN KEY (run_id, activity_id, attempt, request_fingerprint, original_event_id) REFERENCES cpk_effect_attempt_intents(run_id, activity_id, attempt, request_fingerprint, original_event_id),
    CONSTRAINT cpk_runtime_origins_attempt_fk FOREIGN KEY (run_id, activity_id, attempt) REFERENCES cpk_effect_attempts(run_id, activity_id, attempt),
    CONSTRAINT cpk_runtime_origins_registration_fk FOREIGN KEY (runtime_registration_id) REFERENCES cpk_runtime_authorities(registration_id)
);

CREATE TABLE cpk_ingress_invocation_contexts (
    context_id text NOT NULL,
    version integer NOT NULL,
    run_id text NOT NULL,
    command_key text NOT NULL,
    parent_fingerprint text NOT NULL,
    workspace_id text NOT NULL,
    ingress_id text NOT NULL,
    activity_id text NOT NULL,
    original_event_id text NOT NULL,
    ingress_registration_id text NOT NULL,
    created_at timestamp(6) with time zone NOT NULL,
    descriptor jsonb NOT NULL,
    CONSTRAINT cpk_ingress_contexts_pkey PRIMARY KEY (context_id),
    CONSTRAINT cpk_ingress_contexts_slot_key
        UNIQUE (run_id, command_key, activity_id),
    CONSTRAINT cpk_ingress_contexts_event_key
        UNIQUE (workspace_id, run_id, original_event_id),
    CONSTRAINT cpk_ingress_contexts_version_check CHECK (version = 1),
    CONSTRAINT cpk_ingress_contexts_identity_check CHECK (
        (context_id COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND (parent_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND (activity_id COLLATE "C") ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'
        AND octet_length(ingress_id) BETWEEN 1 AND 2048
    ),
    CONSTRAINT cpk_ingress_contexts_descriptor_check CHECK (
        jsonb_typeof(descriptor) = 'object'
        AND octet_length(descriptor::text) <= 32768
    ),
    CONSTRAINT cpk_ingress_contexts_parent_fk
        FOREIGN KEY (run_id, command_key)
        REFERENCES cpk_execution_command_receipts(run_id, idempotency_key),
    CONSTRAINT cpk_ingress_contexts_workspace_fk
        FOREIGN KEY (workspace_id) REFERENCES cpk_workspaces(workspace_id),
    CONSTRAINT cpk_ingress_contexts_event_fk
        FOREIGN KEY (original_event_id) REFERENCES cpk_activity_events(event_id),
    CONSTRAINT cpk_ingress_contexts_registration_fk
        FOREIGN KEY (ingress_registration_id)
        REFERENCES cpk_ingress_authorities(registration_id)
);

CREATE TABLE cpk_ingress_invocation_results (
    invocation_id text NOT NULL,
    context_id text NOT NULL,
    recorded_at timestamp(6) with time zone NOT NULL,
    descriptor jsonb NOT NULL,
    CONSTRAINT cpk_ingress_results_pkey PRIMARY KEY (invocation_id),
    CONSTRAINT cpk_ingress_results_identity_check CHECK (
        (invocation_id COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND (context_id COLLATE "C") ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT cpk_ingress_results_descriptor_check CHECK (
        jsonb_typeof(descriptor) = 'object'
        AND octet_length(descriptor::text) <= 8192
    ),
    CONSTRAINT cpk_ingress_results_invocation_fk
        FOREIGN KEY (invocation_id)
        REFERENCES cpk_execution_command_invocations(invocation_id),
    CONSTRAINT cpk_ingress_results_context_fk
        FOREIGN KEY (context_id)
        REFERENCES cpk_ingress_invocation_contexts(context_id)
);

CREATE INDEX cpk_ingress_results_context_page
    ON cpk_ingress_invocation_results (context_id, invocation_id);

CREATE TABLE cpk_provider_policy_commands (
    command_id text NOT NULL,
    installation_id text NOT NULL,
    caller_issuer text NOT NULL,
    caller_subject_id text NOT NULL,
    caller_kind text NOT NULL,
    logical_provider_id text NOT NULL,
    binding_id text NOT NULL,
    provider_id text NOT NULL,
    idempotency_key text NOT NULL,
    request_fingerprint text NOT NULL,
    provider_correlation text NOT NULL,
    operation text NOT NULL,
    intent_descriptor jsonb NOT NULL,
    dispatch_claimed_at timestamp(6) with time zone,
    created_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_provider_policy_commands_pkey PRIMARY KEY (command_id),
    CONSTRAINT cpk_provider_policy_commands_scope_key UNIQUE
        (installation_id, caller_issuer, caller_subject_id, caller_kind,
         logical_provider_id, idempotency_key),
    CONSTRAINT cpk_provider_policy_commands_correlation_key UNIQUE (provider_correlation),
    CONSTRAINT cpk_provider_policy_commands_identity_check CHECK (
        (command_id COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND octet_length(installation_id) BETWEEN 1 AND 512
        AND octet_length(caller_issuer) BETWEEN 1 AND 512
        AND octet_length(caller_subject_id) BETWEEN 1 AND 512
        AND caller_kind IN ('operator', 'service', 'worker')
        AND octet_length(logical_provider_id) BETWEEN 1 AND 128
        AND octet_length(binding_id) BETWEEN 1 AND 200
        AND octet_length(provider_id) BETWEEN 1 AND 512
        AND octet_length(idempotency_key) BETWEEN 1 AND 200
        AND (request_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND octet_length(provider_correlation) BETWEEN 1 AND 128
    ),
    CONSTRAINT cpk_provider_policy_commands_operation_check CHECK (
        operation IN ('grant', 'revoke')
    ),
    CONSTRAINT cpk_provider_policy_commands_intent_check CHECK (
        jsonb_typeof(intent_descriptor) = 'object'
        AND octet_length(intent_descriptor::text) <= 8192
    ),
    CONSTRAINT cpk_provider_policy_commands_time_check CHECK (
        dispatch_claimed_at IS NULL OR dispatch_claimed_at >= created_at
    )
);

CREATE TABLE cpk_provider_policy_outcome_observations (
    observation_id text NOT NULL,
    command_id text NOT NULL,
    source text NOT NULL,
    evidence_fingerprint text NOT NULL,
    descriptor jsonb NOT NULL,
    observed_at timestamp(6) with time zone NOT NULL,
    CONSTRAINT cpk_provider_policy_observations_pkey PRIMARY KEY (observation_id),
    CONSTRAINT cpk_provider_policy_observations_evidence_key
        UNIQUE (command_id, evidence_fingerprint),
    CONSTRAINT cpk_provider_policy_observations_identity_check CHECK (
        (observation_id COLLATE "C") ~ '^[0-9a-f]{64}$'
        AND (evidence_fingerprint COLLATE "C") ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT cpk_provider_policy_observations_source_check CHECK (
        source IN ('initial-response', 'command-result-read')
    ),
    CONSTRAINT cpk_provider_policy_observations_descriptor_check CHECK (
        jsonb_typeof(descriptor) = 'object'
        AND octet_length(descriptor::text) <= 8192
    ),
    CONSTRAINT cpk_provider_policy_observations_command_fk FOREIGN KEY (command_id)
        REFERENCES cpk_provider_policy_commands(command_id)
);

CREATE INDEX cpk_provider_policy_observations_command_page
    ON cpk_provider_policy_outcome_observations (command_id, observed_at, observation_id);
CREATE TABLE cpk_current_health_observations (
    observation_id text NOT NULL,
    workspace_id text NOT NULL,
    actor_issuer text NOT NULL,
    actor_kind text NOT NULL,
    actor_subject text NOT NULL,
    idempotency_key text NOT NULL,
    graph_id text NOT NULL,
    projection_id text NOT NULL,
    intent jsonb NOT NULL,
    stage text NOT NULL,
    requested_at timestamp(6) with time zone NOT NULL,
    completed_at timestamp(6) with time zone,
    outcome text,
    reason text,
    CONSTRAINT cpk_current_health_pkey PRIMARY KEY (observation_id),
    CONSTRAINT cpk_current_health_caller_key UNIQUE (workspace_id,actor_issuer,actor_kind,actor_subject,idempotency_key),
    CONSTRAINT cpk_current_health_graph_fk FOREIGN KEY (graph_id,workspace_id) REFERENCES cpk_graph_versions (graph_id,workspace_id),
    CONSTRAINT cpk_current_health_projection_fk FOREIGN KEY (projection_id,graph_id) REFERENCES cpk_realized_graph_projections (projection_id,source_authored_graph_id),
    CONSTRAINT cpk_current_health_intent_check CHECK (jsonb_typeof(intent) = 'object' AND octet_length(intent::text) <= 8192),
    CONSTRAINT cpk_current_health_stage_check CHECK (stage IN ('reserved','transit-admitted','transit-returned','workload-admitted','workload-returned','send-admitted','send-returned','observed','failed','uncertain')),
    CONSTRAINT cpk_current_health_finish_check CHECK (
        (stage = 'observed' AND completed_at IS NOT NULL AND outcome IS NOT NULL AND reason IS NULL) OR
        (stage IN ('failed','uncertain') AND completed_at IS NOT NULL AND reason IS NOT NULL AND outcome IS NULL) OR
        (stage NOT IN ('observed','failed','uncertain') AND completed_at IS NULL AND outcome IS NULL AND reason IS NULL)),
    CONSTRAINT cpk_current_health_time_check CHECK (completed_at IS NULL OR completed_at >= requested_at)
);
