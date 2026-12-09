-- The accepted EpochAdvance moves recovery mode to phase 2 (ADR-0024 п. 3,
-- п. 4; A2 step 9г). The application role may still not change the mark: it
-- may only call mimas.recovery_advance_epoch, a SECURITY DEFINER function
-- of the schema owner (plan decision Т4). The panel checks the signature,
-- the format and panel_id before the call; the function checks, in one
-- transaction with the change, everything the database knows:
--
--   - the panel is in recovery mode, phase 1;
--   - the advance names the current restore_id and backup_sha256;
--   - from_epoch is the panel's epoch;
--   - to_epoch is above the panel's epoch and every epoch a node reported
--     for this restore;
--   - not_after has not passed;
--   - the nonce was never accepted before (Т6): the primary key of
--     mimas.epoch_advances.
--
-- The panel's epoch becomes to_epoch and the mark moves to phase 2. Hello
-- reads the epoch FOR SHARE, so a hello in flight finishes before the
-- function reads the evidence, and a later one sees the new epoch.

-- +goose Up
CREATE TABLE mimas.epoch_advances (
    nonce       text        PRIMARY KEY,
    restore_id  uuid        NOT NULL,
    from_epoch  bigint      NOT NULL,
    to_epoch    bigint      NOT NULL,
    issued_at   timestamptz NOT NULL,
    not_after   timestamptz NOT NULL,
    reason      text        NOT NULL,
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT epoch_advances_nonce CHECK (nonce ~ '^[0-9a-f]{32}$'),
    CONSTRAINT epoch_advances_up CHECK (from_epoch >= 1 AND to_epoch > from_epoch),
    CONSTRAINT epoch_advances_reason CHECK (char_length(reason) BETWEEN 1 AND 500)
);
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON mimas.epoch_advances FROM mimas_app;
COMMENT ON COLUMN mimas.epoch_advances.nonce IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.from_epoch IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.to_epoch IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.issued_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.not_after IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.reason IS 'mimas:class=public';
COMMENT ON COLUMN mimas.epoch_advances.accepted_at IS 'mimas:class=public';

-- +goose StatementBegin
CREATE FUNCTION mimas.recovery_advance_epoch(p_restore_id uuid, p_backup_sha256 text, p_from bigint, p_to bigint,
    p_nonce text, p_issued_at timestamptz, p_not_after timestamptz, p_reason text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_restore uuid;
    v_sha256  text;
    v_phase   smallint;
    v_epoch   bigint;
    v_max     bigint;
BEGIN
    SELECT restore_id, backup_sha256, phase INTO v_restore, v_sha256, v_phase FROM mimas.recovery_mode FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'epoch advance: the panel is not in recovery mode';
    END IF;
    IF v_phase <> 1 THEN
        RAISE EXCEPTION 'epoch advance: an epoch advance was already accepted for this restore';
    END IF;
    IF p_restore_id IS DISTINCT FROM v_restore OR p_backup_sha256 IS DISTINCT FROM v_sha256 THEN
        RAISE EXCEPTION 'epoch advance: signed for another restore (restore_id or backup_sha256 differ)';
    END IF;
    SELECT epoch INTO v_epoch FROM mimas.control_epoch FOR UPDATE;
    IF p_from IS DISTINCT FROM v_epoch THEN
        RAISE EXCEPTION 'epoch advance: from_epoch % is not the panel''s epoch %', p_from, v_epoch;
    END IF;
    SELECT greatest(v_epoch, coalesce(max(control_epoch), 0)) INTO v_max
        FROM mimas.node_evidence WHERE restore_id = v_restore;
    IF p_to IS NULL OR p_to <= v_max THEN
        RAISE EXCEPTION 'epoch advance: to_epoch % must be above every known epoch (%)', p_to, v_max;
    END IF;
    IF p_not_after IS NULL OR p_not_after < clock_timestamp() THEN
        RAISE EXCEPTION 'epoch advance: expired';
    END IF;
    INSERT INTO mimas.epoch_advances (nonce, restore_id, from_epoch, to_epoch, issued_at, not_after, reason)
        VALUES (p_nonce, p_restore_id, p_from, p_to, p_issued_at, p_not_after, p_reason);
    UPDATE mimas.control_epoch SET epoch = p_to, changed_at = clock_timestamp();
    UPDATE mimas.recovery_mode SET phase = 2;
END
$$;
-- +goose StatementEnd
REVOKE ALL ON FUNCTION mimas.recovery_advance_epoch(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mimas.recovery_advance_epoch(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text) TO mimas_app;

-- +goose Down
DROP FUNCTION mimas.recovery_advance_epoch(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text);
DROP TABLE mimas.epoch_advances;
