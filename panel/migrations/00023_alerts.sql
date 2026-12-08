-- The "needs attention" catalog (ТЗ §10.1 alerts: code, severity, resource,
-- first and last detection, repeat count, state, next action; ADR-0026 п. 9;
-- A2 step 10г-2). One row per code and resource: a repeat updates it, counts
-- and opens it again. An Administrator acknowledges an open alert, naming
-- how many occurrences were seen, so a newer one is never acknowledged
-- unseen. The texts and the next action live in the application's catalog
-- by code. Details are short public values: never a secret.

-- +goose Up
CREATE TABLE mimas.alerts (
    id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    code            text        NOT NULL,
    severity        text        NOT NULL,
    resource_kind   text        NOT NULL,
    resource_id     text        NOT NULL,
    state           text        NOT NULL DEFAULT 'open',
    first_seen_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    occurrences     bigint      NOT NULL DEFAULT 1,
    details         jsonb       NOT NULL DEFAULT '{}',
    acknowledged_by uuid        REFERENCES mimas.admins (id),
    acknowledged_at timestamptz,
    CONSTRAINT alerts_code CHECK (code ~ '^[a-z_]+(\.[a-z_]+)+$' AND char_length(code) <= 64),
    CONSTRAINT alerts_severity CHECK (severity IN ('info', 'warning', 'critical')),
    CONSTRAINT alerts_resource CHECK (char_length(resource_kind) BETWEEN 1 AND 32 AND char_length(resource_id) BETWEEN 1 AND 128),
    CONSTRAINT alerts_state CHECK (state IN ('open', 'acknowledged', 'resolved')),
    CONSTRAINT alerts_occurrences CHECK (occurrences >= 1),
    CONSTRAINT alerts_seen CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT alerts_details CHECK (jsonb_typeof(details) = 'object' AND octet_length(details::text) <= 2048),
    CONSTRAINT alerts_acknowledged CHECK ((acknowledged_by IS NULL) = (acknowledged_at IS NULL)
        AND (state <> 'acknowledged' OR acknowledged_at IS NOT NULL)
        AND (state <> 'open' OR acknowledged_at IS NULL)),
    CONSTRAINT alerts_one_per_resource UNIQUE (code, resource_kind, resource_id)
);
CREATE INDEX alerts_state_order ON mimas.alerts (state, first_seen_at, id);
COMMENT ON COLUMN mimas.alerts.id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.code IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.severity IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.resource_kind IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.resource_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.state IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.first_seen_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.last_seen_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.occurrences IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.details IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.acknowledged_by IS 'mimas:class=public';
COMMENT ON COLUMN mimas.alerts.acknowledged_at IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.alerts;
