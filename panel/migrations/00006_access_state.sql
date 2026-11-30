-- Access State of engine instances (ADR-0011, ADR-0020, MIM-CFG-004): a
-- monotonic version and a hash of the normalized set of rights per engine
-- instance, deltas by version, and what the node confirmed. No secrets.

-- +goose Up
CREATE TABLE mimas.engine_instances (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id    uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    name       text        NOT NULL,
    engine     text        NOT NULL DEFAULT 'xray',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT engine_instances_name CHECK (name ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
    CONSTRAINT engine_instances_engine CHECK (engine IN ('xray')),
    CONSTRAINT engine_instances_node_name UNIQUE (node_id, name)
);

CREATE TABLE mimas.access_states (
    engine_instance_id uuid        PRIMARY KEY REFERENCES mimas.engine_instances (id) ON DELETE RESTRICT,
    seq                bigint      NOT NULL,
    hash               text        NOT NULL,
    -- Deltas exist for the versions after base_seq; base_hash is the hash at it.
    base_seq           bigint      NOT NULL,
    base_hash          text        NOT NULL,
    applied_seq        bigint      NOT NULL DEFAULT 0,
    applied_hash       text,
    applied_at         timestamptz,
    CONSTRAINT access_states_seq CHECK (seq >= 1 AND base_seq BETWEEN 1 AND seq AND applied_seq BETWEEN 0 AND seq),
    CONSTRAINT access_states_hash CHECK (hash ~ '^[0-9a-f]{64}$' AND base_hash ~ '^[0-9a-f]{64}$'
        AND (applied_hash IS NULL OR applied_hash ~ '^[0-9a-f]{64}$')),
    CONSTRAINT access_states_applied CHECK ((applied_seq = 0) = (applied_hash IS NULL) AND (applied_seq = 0) = (applied_at IS NULL))
);

-- One row per right that is or was in the set of the instance. entry is the
-- canonical JSON of the right while it is in the set, NULL once removed;
-- changed_seq is the version that last changed it.
CREATE TABLE mimas.access_entries (
    engine_instance_id uuid   NOT NULL REFERENCES mimas.access_states (engine_instance_id) ON DELETE RESTRICT,
    entitlement_id     uuid   NOT NULL REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    entry              text,
    changed_seq        bigint NOT NULL,
    PRIMARY KEY (engine_instance_id, entitlement_id),
    CONSTRAINT access_entries_seq CHECK (changed_seq >= 1),
    CONSTRAINT access_entries_size CHECK (entry IS NULL OR octet_length(entry) BETWEEN 2 AND 1024)
);

CREATE TABLE mimas.access_deltas (
    engine_instance_id uuid        NOT NULL REFERENCES mimas.access_states (engine_instance_id) ON DELETE RESTRICT,
    seq                bigint      NOT NULL,
    ops                text        NOT NULL,
    hash               text        NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (engine_instance_id, seq),
    CONSTRAINT access_deltas_seq CHECK (seq >= 2),
    CONSTRAINT access_deltas_hash CHECK (hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT access_deltas_ops CHECK (octet_length(ops) BETWEEN 2 AND 16384)
);

-- +goose Down
DROP TABLE mimas.access_deltas;
DROP TABLE mimas.access_entries;
DROP TABLE mimas.access_states;
DROP TABLE mimas.engine_instances;
