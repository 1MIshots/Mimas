-- ADR-0003/0027: DEKs wrapped with the file KEK; no plaintext keys in SQL.
-- +goose Up
CREATE TABLE mimas.encryption_keys (
 key_id uuid PRIMARY KEY,
 purpose text NOT NULL CHECK (purpose IN ('node-credential','subscription-token','integration-secret','engine-private','totp-seed')),
 version bigint NOT NULL CHECK (version>0),
 wrapped bytea NOT NULL CHECK (octet_length(wrapped)=60),
 write_active boolean NOT NULL,
 uses bigint NOT NULL DEFAULT 0 CHECK (uses BETWEEN 0 AND 4294967296),
 created_at timestamptz NOT NULL DEFAULT now(),
 retired_at timestamptz,
 UNIQUE (purpose,version),
 CHECK (NOT write_active OR retired_at IS NULL)
);
CREATE UNIQUE INDEX encryption_keys_writer ON mimas.encryption_keys(purpose) WHERE write_active;
CREATE TABLE mimas.keyring_control (
 singleton boolean PRIMARY KEY CHECK (singleton),
 -- An encrypted PUBLIC constant detects a foreign KEK even without data.
 wrapped_check bytea NOT NULL CHECK (octet_length(wrapped_check)>=28)
);

COMMENT ON COLUMN mimas.encryption_keys.key_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.purpose IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.version IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.wrapped IS 'mimas:class=key-wrapped';
COMMENT ON COLUMN mimas.encryption_keys.write_active IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.uses IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.created_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.encryption_keys.retired_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.keyring_control.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.keyring_control.wrapped_check IS 'mimas:class=public';

-- Each future encrypted column attaches this trigger with (column,purpose).
-- It validates only the envelope and registry. It CANNOT authenticate GCM.
-- +goose StatementBegin
CREATE FUNCTION mimas.check_encrypted_envelope() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v bytea;
BEGIN
 IF TG_NARGS<>2 THEN RAISE EXCEPTION 'encrypted column trigger needs column and purpose'; END IF;
 EXECUTE format('SELECT ($1).%I',TG_ARGV[0]) INTO v USING NEW;
 IF v IS NULL THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('mimas.crypto_keys',0));
 IF octet_length(v)<44 THEN
  RAISE EXCEPTION 'invalid encrypted envelope' USING ERRCODE='check_violation';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM mimas.encryption_keys
   WHERE key_id=encode(substring(v from 1 for 16),'hex')::uuid
   AND purpose=TG_ARGV[1] AND retired_at IS NULL) THEN
  RAISE EXCEPTION 'encrypted envelope has unavailable data key' USING ERRCODE='check_violation';
 END IF;
 RETURN NEW;
END
$$;
-- +goose StatementEnd

-- +goose Down
DROP FUNCTION mimas.check_encrypted_envelope();
DROP TABLE mimas.keyring_control;
DROP TABLE mimas.encryption_keys;
