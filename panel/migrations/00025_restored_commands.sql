-- Commands left open by a restore (ADR-0024 п. 3, ADR-0021 Н1). A backup
-- is older than the nodes: a command queued or delivered in the copy may
-- have been delivered and run after the copy was made. `mimas-panel
-- restore` finishes every such command as needs_check and records its own
-- restore_id. The restored panel never delivered a command that was queued
-- in the copy, so that command keeps delivered_at empty; the node still
-- reconciles it from its journal or an administrator closes it by hand.

-- +goose Up
ALTER TABLE mimas.commands ADD COLUMN restore_id uuid;
COMMENT ON COLUMN mimas.commands.restore_id IS 'mimas:class=public';

-- Only a restored command may need a check, or be closed, without delivery.
ALTER TABLE mimas.commands DROP CONSTRAINT commands_delivered;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_delivered
    CHECK (state IN ('queued', 'expired') OR delivered_at IS NOT NULL OR restore_id IS NOT NULL);
-- A restored command is finished for delivery: it waits for a check or has
-- its outcome, and is never queued, delivered or expired again.
ALTER TABLE mimas.commands ADD CONSTRAINT commands_restored
    CHECK (restore_id IS NULL OR state IN ('needs_check', 'applied', 'failed'));

-- +goose Down
ALTER TABLE mimas.commands DROP CONSTRAINT commands_restored;
ALTER TABLE mimas.commands DROP CONSTRAINT commands_delivered;
ALTER TABLE mimas.commands DROP COLUMN restore_id;
ALTER TABLE mimas.commands ADD CONSTRAINT commands_delivered
    CHECK (state IN ('queued', 'expired') OR delivered_at IS NOT NULL);
