-- The evidence of the nodes in recovery mode (ADR-0024 п. 3, п. 5; A2
-- step 9в). After a restore every node reports in hello what it knows: its
-- control epoch, the last command number, the last usage batch and the
-- confirmed Access State version and hash of each engine instance. The
-- panel keeps the highest value each node reported for the current restore:
-- the epoch to sign must be above every known one, and the counters are
-- raised above the node's numbers before the mode ends (step 9д).
--
-- Every row names the restore it belongs to. A row of another restore_id
-- (a copy restored again, or a copy of a panel that was itself in recovery
-- mode) is no evidence for this restore and is replaced when the node
-- reports again.

-- +goose Up
CREATE TABLE mimas.node_evidence (
    node_id             uuid        PRIMARY KEY REFERENCES mimas.nodes (id) ON DELETE CASCADE,
    restore_id          uuid        NOT NULL,
    control_epoch       bigint      NOT NULL,
    command_seq         bigint      NOT NULL,
    usage_counter_epoch bigint      NOT NULL,
    usage_seq           bigint      NOT NULL,
    reported_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT node_evidence_counters CHECK (control_epoch >= 1 AND command_seq >= 0
        AND usage_counter_epoch >= 0 AND usage_seq >= 0)
);

CREATE TABLE mimas.node_evidence_access (
    node_id    uuid   NOT NULL REFERENCES mimas.node_evidence (node_id) ON DELETE CASCADE,
    restore_id uuid   NOT NULL,
    instance   text   NOT NULL,
    version    bigint NOT NULL,
    hash       text,
    PRIMARY KEY (node_id, instance),
    CONSTRAINT node_evidence_access_instance CHECK (instance ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
    -- Version 0: nothing confirmed yet, and so no hash.
    CONSTRAINT node_evidence_access_version CHECK (
        (version = 0 AND hash IS NULL) OR (version >= 1 AND hash IS NOT NULL AND hash ~ '^[0-9a-f]{64}$'))
);

COMMENT ON COLUMN mimas.node_evidence.node_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.control_epoch IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.command_seq IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.usage_counter_epoch IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.usage_seq IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence.reported_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence_access.node_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence_access.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence_access.instance IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence_access.version IS 'mimas:class=public';
COMMENT ON COLUMN mimas.node_evidence_access.hash IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.node_evidence_access;
DROP TABLE mimas.node_evidence;
