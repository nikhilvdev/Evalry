-- Worker keys (plan §5, §9): the public keys a tenant trusts to vouch for held-out results. A worker signs each held-out result with
-- its own private key, which never leaves the worker; the gate checks the signature against the tenant's registry when it decides.
-- A key row is immutable. Revoking is a separate immutable row that points at it, with who revoked it, when and why: it happens
-- once and has no undo (register a new key under a new worker id). The registry is per tenant, so one tenant's admin can never
-- change which workers another tenant trusts. The access layer checks the tenant-admin role and audits every change; the database
-- guarantees tenant isolation, immutability and that a revocation names a key that exists.

CREATE TABLE worker_keys (
    tenant_id     text        NOT NULL REFERENCES tenants (tenant_id),
    worker_id     text        NOT NULL CHECK (worker_id ~ '^[A-Za-z0-9._-]{1,64}$'),
    registered_at timestamptz NOT NULL,
    worker_key    jsonb       NOT NULL,
    PRIMARY KEY (tenant_id, worker_id)
);

CREATE TRIGGER worker_keys_immutable BEFORE UPDATE OR DELETE ON worker_keys
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE worker_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE worker_keys FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON worker_keys
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

CREATE TABLE worker_key_revocations (
    tenant_id  text        NOT NULL,
    worker_id  text        NOT NULL,
    revoked_at timestamptz NOT NULL,
    revocation jsonb       NOT NULL,
    PRIMARY KEY (tenant_id, worker_id),
    FOREIGN KEY (tenant_id, worker_id) REFERENCES worker_keys (tenant_id, worker_id)
);

CREATE TRIGGER worker_key_revocations_immutable BEFORE UPDATE OR DELETE ON worker_key_revocations
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE worker_key_revocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE worker_key_revocations FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON worker_key_revocations
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON worker_keys, worker_key_revocations TO evalry_app;
    END IF;
END $$;
