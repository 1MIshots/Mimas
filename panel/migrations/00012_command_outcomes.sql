-- Command outcomes (ADR-0021 Н1, Н2, accepted by the owner 2026-12-01):
-- a command never delivered before its deadline is expired; one delivered
-- but not acknowledged by then needs a check. A needs_check command is
-- reconciled by the node from a state it can verify, or closed by an
-- administrator with a reason and a basis; who closed it is kept.

-- +goose Up
ALTER TABLE mimas.commands DROP CONSTRAINT commands_state;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_state
    CHECK (state IN ('queued', 'delivered', 'applied', 'failed', 'needs_check', 'expired'));
ALTER TABLE mimas.commands DROP CONSTRAINT commands_finished;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_finished
    CHECK ((state IN ('applied', 'failed', 'needs_check', 'expired')) = (finished_at IS NOT NULL));
ALTER TABLE mimas.commands DROP CONSTRAINT commands_delivered;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_delivered
    CHECK (state IN ('queued', 'expired') OR delivered_at IS NOT NULL);
-- An expired command never reached the node.
ALTER TABLE mimas.commands ADD CONSTRAINT commands_expired_undelivered
    CHECK (state <> 'expired' OR delivered_at IS NULL);

ALTER TABLE mimas.commands ADD COLUMN resolved_at timestamptz;
ALTER TABLE mimas.commands ADD COLUMN resolved_by_kind text;
ALTER TABLE mimas.commands ADD COLUMN resolved_by text;
ALTER TABLE mimas.commands ADD COLUMN resolution_basis text;
ALTER TABLE mimas.commands ADD COLUMN resolution_reason text;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_resolution CHECK (
    (resolved_at IS NULL AND resolved_by_kind IS NULL AND resolved_by IS NULL AND resolution_basis IS NULL AND resolution_reason IS NULL)
    OR (resolved_at IS NOT NULL AND state IN ('applied', 'failed') AND resolved_by_kind IN ('node', 'admin')
        AND char_length(coalesce(resolved_by, '')) BETWEEN 1 AND 128
        AND char_length(coalesce(resolution_basis, '')) BETWEEN 1 AND 200
        AND char_length(coalesce(resolution_reason, '')) <= 500
        AND (resolved_by_kind = 'node' OR char_length(coalesce(resolution_reason, '')) >= 1)));

-- +goose Down
ALTER TABLE mimas.commands DROP CONSTRAINT commands_resolution;
ALTER TABLE mimas.commands DROP COLUMN resolution_reason;
ALTER TABLE mimas.commands DROP COLUMN resolution_basis;
ALTER TABLE mimas.commands DROP COLUMN resolved_by;
ALTER TABLE mimas.commands DROP COLUMN resolved_by_kind;
ALTER TABLE mimas.commands DROP COLUMN resolved_at;
ALTER TABLE mimas.commands DROP CONSTRAINT commands_expired_undelivered;
ALTER TABLE mimas.commands DROP CONSTRAINT commands_delivered;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_delivered CHECK (state = 'queued' OR delivered_at IS NOT NULL);
ALTER TABLE mimas.commands DROP CONSTRAINT commands_finished;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_finished
    CHECK ((state IN ('applied', 'failed', 'needs_check')) = (finished_at IS NOT NULL));
ALTER TABLE mimas.commands DROP CONSTRAINT commands_state;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_state
    CHECK (state IN ('queued', 'delivered', 'applied', 'failed', 'needs_check'));
