-- Audit log (MIM-SEC-004, ADR-0011, A1 step 9 part 2): every administrative
-- change and security event, written in the transaction of the change,
-- without secrets. The table only grows: UPDATE, DELETE and TRUNCATE are
-- refused by triggers, not only by the API having no such operation.
-- Retention is a separate decision (R24).

-- +goose Up
CREATE TABLE mimas.audit_events (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor_kind  text        NOT NULL,
    actor_id    text,
    action      text        NOT NULL,
    target_kind text,
    target_id   text,
    outcome     text,
    details     jsonb       NOT NULL DEFAULT '{}',
    CONSTRAINT audit_events_actor CHECK (actor_kind IN ('admin', 'api_token', 'node', 'system', 'anonymous')),
    CONSTRAINT audit_events_action CHECK (action ~ '^[a-z_]+(\.[a-z_]+)+$' AND char_length(action) <= 64),
    CONSTRAINT audit_events_lengths CHECK (char_length(coalesce(actor_id, '')) <= 128 AND char_length(coalesce(target_kind, '')) <= 32
        AND char_length(coalesce(target_id, '')) <= 128 AND char_length(coalesce(outcome, '')) <= 64),
    CONSTRAINT audit_events_details CHECK (jsonb_typeof(details) = 'object' AND octet_length(details::text) <= 8192)
);
CREATE INDEX audit_events_action ON mimas.audit_events (action, id);
CREATE INDEX audit_events_target ON mimas.audit_events (target_kind, target_id, id);

-- +goose StatementBegin
CREATE FUNCTION mimas.audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'mimas.audit_events is append-only' USING ERRCODE = 'insufficient_privilege';
END
$$;
-- +goose StatementEnd

CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON mimas.audit_events
    FOR EACH ROW EXECUTE FUNCTION mimas.audit_events_append_only();
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON mimas.audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION mimas.audit_events_append_only();

-- +goose Down
DROP TABLE mimas.audit_events;
DROP FUNCTION mimas.audit_events_append_only();
