-- Audit retention and failed logins under unknown names (ADR-0025, A2
-- step 2; owner 2026-12-02: a year by default, never under 90 days).
--
-- Records older than the retention are removed only by
-- mimas.audit_purge(before, batch): a SECURITY DEFINER function of the
-- schema owner. The application role may only call it. The append-only
-- trigger lets a DELETE through in one case alone: the current role owns the
-- table (only inside that function for the application), the function has
-- switched mimas.audit_purge on, and the record is older than 90 days.
-- UPDATE and TRUNCATE are refused always. Each batch appends its own
-- "removed N records before T" record.
--
-- Failed logins under unknown names are counted per window in
-- mimas.login_failure_windows, apart from the log; a closed window is
-- turned into one appended record and its counter row removed. No record
-- of the log is ever updated.

-- +goose Up
-- +goose StatementBegin
CREATE OR REPLACE FUNCTION mimas.audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE'
        AND current_setting('mimas.audit_purge', true) = 'on'
        AND (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = TG_RELID)
            = (SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = current_user)
        AND OLD.occurred_at < now() - interval '90 days' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'mimas.audit_events is append-only' USING ERRCODE = 'insufficient_privilege';
END
$$;
-- +goose StatementEnd

-- +goose StatementBegin
CREATE FUNCTION mimas.audit_purge(p_before timestamptz, p_batch integer) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_cutoff timestamptz;
    v_removed bigint;
BEGIN
    IF p_before IS NULL OR p_batch IS NULL OR p_batch < 1 OR p_batch > 10000 THEN
        RAISE EXCEPTION 'audit_purge: before must be set and batch between 1 and 10000' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- Never younger than the minimum, whatever the caller asks.
    v_cutoff := least(p_before, now() - interval '90 days');
    PERFORM set_config('mimas.audit_purge', 'on', true);
    DELETE FROM mimas.audit_events
        WHERE id IN (SELECT id FROM mimas.audit_events WHERE occurred_at < v_cutoff ORDER BY id LIMIT p_batch);
    GET DIAGNOSTICS v_removed = ROW_COUNT;
    PERFORM set_config('mimas.audit_purge', 'off', true);
    IF v_removed > 0 THEN
        -- The same order lock as every record (panel/internal/audit).
        PERFORM pg_advisory_xact_lock(hashtextextended('mimas.audit_order', 0));
        INSERT INTO mimas.audit_events (actor_kind, action, outcome, details)
            VALUES ('system', 'audit.purge', 'removed', jsonb_build_object('removed', v_removed, 'before', v_cutoff));
    END IF;
    RETURN v_removed;
END
$$;
-- +goose StatementEnd
REVOKE ALL ON FUNCTION mimas.audit_purge(timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mimas.audit_purge(timestamptz, integer) TO mimas_app;

CREATE TABLE mimas.login_failure_windows (
    window_start        timestamptz PRIMARY KEY,
    invalid_credentials integer     NOT NULL,
    locked              integer     NOT NULL,
    first_at            timestamptz NOT NULL,
    last_at             timestamptz NOT NULL,
    CONSTRAINT login_failure_windows_counts CHECK (invalid_credentials >= 0 AND locked >= 0)
);

-- +goose Down
DROP TABLE mimas.login_failure_windows;
DROP FUNCTION mimas.audit_purge(timestamptz, integer);
-- +goose StatementBegin
CREATE OR REPLACE FUNCTION mimas.audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'mimas.audit_events is append-only' USING ERRCODE = 'insufficient_privilege';
END
$$;
-- +goose StatementEnd
