-- Per-tenant quotas (plan §9, §15): the limits an operator sets so one tenant cannot starve the others. Each change is one
-- immutable row; the highest version is in force. Workers read the quota when they claim a job (evalry_worker across tenants,
-- a tenant-scoped worker login only its own). There is no HTTP route that writes it: only the operator command does.

CREATE TABLE tenant_quotas (
    tenant_id text    NOT NULL REFERENCES tenants (tenant_id),
    version   integer NOT NULL CHECK (version >= 1),
    quota     jsonb   NOT NULL,
    PRIMARY KEY (tenant_id, version)
);

CREATE TRIGGER tenant_quotas_immutable BEFORE UPDATE OR DELETE ON tenant_quotas
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE tenant_quotas ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_quotas FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON tenant_quotas
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));
CREATE POLICY worker_read ON tenant_quotas FOR SELECT USING (current_user = 'evalry_worker');

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON tenant_quotas TO evalry_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_worker') THEN
        GRANT SELECT ON tenant_quotas TO evalry_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_worker_scoped') THEN
        GRANT SELECT ON tenant_quotas TO evalry_worker_scoped;
    END IF;
END $$;
