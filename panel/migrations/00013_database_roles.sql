-- Database roles (ADR-0025, A2 step 2): the role that runs the migrations
-- owns the schema; the panel serves as the application role mimas_app,
-- which gets data rights only. The role itself is created once by a
-- superuser (docs/runbooks/database-roles.md), never by a migration: a
-- migration has no right to create roles, and role passwords must not live
-- in the repository. On the audit log the application role may only read and
-- append; it owns nothing, so it cannot disable the log's triggers either.

-- +goose Up
-- +goose StatementBegin
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mimas_app') THEN
        RAISE EXCEPTION 'role mimas_app does not exist: create it first (docs/runbooks/database-roles.md)';
    END IF;
END
$$;
-- +goose StatementEnd

REVOKE ALL ON SCHEMA mimas FROM PUBLIC;
GRANT USAGE ON SCHEMA mimas TO mimas_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA mimas TO mimas_app;
REVOKE UPDATE, DELETE ON mimas.audit_events FROM mimas_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA mimas TO mimas_app;
-- Tables and sequences that later migrations create get the same rights; a
-- later append-only table revokes UPDATE and DELETE itself.
ALTER DEFAULT PRIVILEGES IN SCHEMA mimas GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mimas_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA mimas GRANT USAGE, SELECT ON SEQUENCES TO mimas_app;
-- serve compares the schema version before it starts.
GRANT SELECT ON public.goose_db_version TO mimas_app;

-- +goose Down
REVOKE SELECT ON public.goose_db_version FROM mimas_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA mimas REVOKE USAGE, SELECT ON SEQUENCES FROM mimas_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA mimas REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM mimas_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA mimas FROM mimas_app;
REVOKE ALL ON ALL TABLES IN SCHEMA mimas FROM mimas_app;
REVOKE USAGE ON SCHEMA mimas FROM mimas_app;
