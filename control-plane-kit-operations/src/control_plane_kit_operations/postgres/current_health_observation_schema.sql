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
