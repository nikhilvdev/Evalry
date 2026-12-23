-- One-time SAML ids (plan §2): each sign-in request and each assertion id may be used once, across every API instance.
-- Not tenant-scoped on purpose: the ids are checked before the tenant of the assertion is trusted, and they carry no content.
-- Rows are only useful until they expire; the API deletes expired ones as it goes.

CREATE TABLE saml_seen (
    id         text        PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 600),
    expires_at timestamptz NOT NULL
);

CREATE INDEX saml_seen_expiry ON saml_seen (expires_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT, DELETE ON saml_seen TO evalry_app;
    END IF;
END $$;
