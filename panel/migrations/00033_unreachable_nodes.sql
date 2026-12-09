-- A node declared unreachable after a restore (ADR-0024 п. 7, A2 step 9ж).
-- In phase 2 an Administrator declares a node that stays silent, with a
-- reason. The declaration belongs to one restore_id: another restore starts
-- again. It records what was shown: the strict term of the node's leases
-- (NULL when it had none) and how many rights it served, whose usage became
-- uncertain. Rows are only added.

-- +goose Up
CREATE TABLE mimas.unreachable_nodes (
    restore_id       uuid        NOT NULL,
    node_id          uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    reason           text        NOT NULL,
    declared_by      uuid        NOT NULL,
    declared_at      timestamptz NOT NULL DEFAULT now(),
    leases_until     timestamptz,
    uncertain_rights integer     NOT NULL,
    PRIMARY KEY (restore_id, node_id),
    CONSTRAINT unreachable_nodes_reason CHECK (char_length(reason) BETWEEN 1 AND 500 AND reason !~ '^\s*$'),
    CONSTRAINT unreachable_nodes_rights CHECK (uncertain_rights >= 0)
);
REVOKE UPDATE, DELETE, TRUNCATE ON mimas.unreachable_nodes FROM mimas_app;
COMMENT ON COLUMN mimas.unreachable_nodes.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.node_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.reason IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.declared_by IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.declared_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.leases_until IS 'mimas:class=public';
COMMENT ON COLUMN mimas.unreachable_nodes.uncertain_rights IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.unreachable_nodes;
