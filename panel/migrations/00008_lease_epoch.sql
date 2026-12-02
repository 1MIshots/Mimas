-- AuthorizationLease and the control epoch (ADR-0013, ADR-0014,
-- MIM-NODE-006/007, A1 step 8). The panel issues time-bounded leases for
-- the rights of a node's Access State; a node is served only at the panel's
-- control epoch. Raising the epoch needs the offline recovery key (R15) and
-- is not part of A1.

-- +goose Up
CREATE TABLE mimas.control_epoch (
    singleton  boolean     PRIMARY KEY DEFAULT true,
    epoch      bigint      NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT control_epoch_singleton CHECK (singleton),
    CONSTRAINT control_epoch_positive CHECK (epoch >= 1)
);
INSERT INTO mimas.control_epoch (epoch) VALUES (1);

-- The epoch a node was enrolled with or last reported in its hello; 0 for a
-- node never enrolled.
ALTER TABLE mimas.nodes ADD COLUMN control_epoch bigint NOT NULL DEFAULT 0;
ALTER TABLE mimas.nodes ADD CONSTRAINT nodes_control_epoch CHECK (control_epoch >= 0);

-- The last lease issued to a node for a right.
CREATE TABLE mimas.authorization_leases (
    node_id             uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    entitlement_id      uuid        NOT NULL REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    entitlement_version bigint      NOT NULL,
    control_epoch       bigint      NOT NULL,
    issued_at           timestamptz NOT NULL,
    expires_at          timestamptz NOT NULL,
    PRIMARY KEY (node_id, entitlement_id),
    CONSTRAINT authorization_leases_version CHECK (entitlement_version >= 1 AND control_epoch >= 1),
    CONSTRAINT authorization_leases_lifetime CHECK (expires_at > issued_at)
);

-- +goose Down
DROP TABLE mimas.authorization_leases;
ALTER TABLE mimas.nodes DROP COLUMN control_epoch;
DROP TABLE mimas.control_epoch;
