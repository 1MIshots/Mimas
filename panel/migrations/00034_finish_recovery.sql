-- ADR-0024 §§6-7. The mark is owner-only. Keep isolation across restarts
-- for a node that could not reconcile before the panel resumed.
-- +goose Up
ALTER TABLE mimas.nodes ADD COLUMN pending_restore uuid;
COMMENT ON COLUMN mimas.nodes.pending_restore IS 'mimas:class=public';
-- NULL during normal operation, zero until pulled, then the snapshot
-- version the node must acknowledge with its hash.
ALTER TABLE mimas.access_states ADD COLUMN recovery_snapshot bigint
    CHECK (recovery_snapshot BETWEEN 0 AND seq);
COMMENT ON COLUMN mimas.access_states.recovery_snapshot IS 'mimas:class=public';

-- command_seq is the last allocated number. Enqueue increments it first.
-- acked_seq includes holes explicitly marked uncertain by skipDroppedUsage.
-- +goose StatementBegin
CREATE FUNCTION mimas.recovery_node_ready(r uuid, node uuid) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM mimas.nodes n
        JOIN mimas.node_evidence v ON v.node_id = n.id AND v.restore_id = r
        JOIN mimas.control_epoch c ON c.epoch = n.control_epoch AND c.epoch = v.control_epoch
        LEFT JOIN mimas.usage_progress p ON p.node_id = n.id
        WHERE n.id = node AND n.command_seq >= v.command_seq
          AND coalesce(p.acked_seq, 0) >= v.usage_seq
          AND EXISTS (SELECT 1 FROM mimas.engine_instances WHERE node_id = node)
          AND NOT EXISTS (
              SELECT 1 FROM mimas.engine_instances i
              LEFT JOIN mimas.access_states s ON s.engine_instance_id = i.id
              LEFT JOIN mimas.node_evidence_access a ON a.node_id = i.node_id AND a.restore_id = r AND a.instance = i.name
              WHERE i.node_id = node AND (a.version IS NULL OR s.seq IS NULL OR s.seq < a.version
                  OR (s.seq = a.version AND s.hash <> a.hash)))
          AND NOT EXISTS (
              SELECT 1 FROM mimas.node_evidence_access a
              WHERE a.node_id = node AND a.restore_id = r AND a.version > 0
                AND NOT EXISTS (SELECT 1 FROM mimas.engine_instances i WHERE i.node_id = node AND i.name = a.instance))
    )
$$;
-- +goose StatementEnd

-- This is also the read-only progress report. Count the whole database,
-- never just the first page of the evidence or rights lists.
-- +goose StatementBegin
CREATE FUNCTION mimas.recovery_checks(r uuid)
RETURNS TABLE (epoch_ready boolean, pending_nodes bigint, pending_rights bigint, pending_integrations bigint)
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    WITH rights AS (
        SELECT e.integration, x.how FROM mimas.entitlements e
        LEFT JOIN mimas.reconciled_rights x ON x.entitlement_id = e.id AND x.restore_id = r
        WHERE e.source = 'external' AND e.state IN ('active', 'suspended')
    )
    SELECT EXISTS (SELECT 1 FROM mimas.recovery_mode m
                    JOIN mimas.epoch_advances a ON a.restore_id = m.restore_id
                    JOIN mimas.control_epoch c ON a.to_epoch = c.epoch
                    WHERE m.restore_id = r AND m.phase = 2 AND a.signed IS NOT NULL),
           (SELECT count(*) FROM mimas.nodes n WHERE NOT mimas.recovery_node_ready(r, n.id)
              AND NOT EXISTS (SELECT 1 FROM mimas.unreachable_nodes u WHERE u.restore_id = r AND u.node_id = n.id)),
           (SELECT count(*) FROM rights WHERE how IS NULL),
           -- An integration reconciled entirely by hand needs no bot.
           -- Bot events count as evidence but do not replace complete.
           (SELECT count(DISTINCT b.integration) FROM rights b
              WHERE b.how IN ('confirmed', 'event') AND NOT EXISTS (
                 SELECT 1 FROM mimas.reconciliation_completions c WHERE c.restore_id = r AND c.integration = b.integration))
$$;
-- +goose StatementEnd

-- +goose StatementBegin
CREATE FUNCTION mimas.recovery_finish(r uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    current_id uuid;
    checks record;
BEGIN
    SELECT restore_id INTO current_id FROM mimas.recovery_mode FOR UPDATE;
    IF NOT FOUND THEN RETURN 'not_in_recovery'; END IF;
    IF r IS DISTINCT FROM current_id THEN RETURN 'restore_mismatch'; END IF;

    -- Same lock order as epoch advance. Wait for in-flight hello messages
    -- and rights changes. A table lock also covers new nodes and rights.
    PERFORM epoch FROM mimas.control_epoch FOR UPDATE;
    LOCK TABLE mimas.entitlements, mimas.nodes, mimas.engine_instances,
        mimas.access_states, mimas.node_evidence, mimas.node_evidence_access,
        mimas.usage_progress, mimas.unreachable_nodes IN SHARE ROW EXCLUSIVE MODE;
    SELECT * INTO checks FROM mimas.recovery_checks(r);
    IF NOT checks.epoch_ready THEN RETURN 'epoch_not_advanced'; END IF;
    IF checks.pending_nodes > 0 OR checks.pending_rights > 0 OR checks.pending_integrations > 0 THEN
        RETURN 'recovery_incomplete';
    END IF;

    UPDATE mimas.nodes n SET pending_restore =
        CASE WHEN mimas.recovery_node_ready(r, n.id) THEN NULL ELSE r END;
    -- Even an identical version/hash from the copy must not count as a
    -- confirmation in the new epoch. Invalidate all old delta chains.
    UPDATE mimas.access_states SET seq = seq + 1, base_seq = seq + 1, base_hash = hash,
        applied_seq = 0, applied_hash = NULL, applied_at = NULL, recovery_snapshot = 0;
    DELETE FROM mimas.access_deltas;
    UPDATE mimas.alerts SET state = 'resolved'
        WHERE code = 'panel.restored' AND resource_kind = 'panel' AND resource_id = r::text;
    DELETE FROM mimas.recovery_mode WHERE restore_id = r;
    RETURN 'finished';
END
$$;
-- +goose StatementEnd
REVOKE ALL ON FUNCTION mimas.recovery_finish(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION mimas.recovery_checks(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION mimas.recovery_node_ready(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mimas.recovery_finish(uuid), mimas.recovery_checks(uuid),
    mimas.recovery_node_ready(uuid,uuid) TO mimas_app;

-- +goose Down
DROP FUNCTION mimas.recovery_finish(uuid);
DROP FUNCTION mimas.recovery_checks(uuid);
DROP FUNCTION mimas.recovery_node_ready(uuid,uuid);
ALTER TABLE mimas.access_states DROP COLUMN recovery_snapshot;
ALTER TABLE mimas.nodes DROP COLUMN pending_restore;
