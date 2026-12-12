-- Per-tenant worker roles. evalry_worker claims across every tenant, so a compromised worker reads every tenant's hidden tests.
-- A role that is a member of evalry_worker_scoped sees jobs and suites only for the tenants the operator maps to it here, so
-- a worker pool can be run per tenant with its own credentials. evalry_worker stays for single-tenant and development use.
CREATE TABLE worker_tenants (
    role_name text NOT NULL CHECK (role_name <> ''),
    tenant_id text NOT NULL REFERENCES tenants (tenant_id),
    PRIMARY KEY (role_name, tenant_id)
);
-- A scoped role can read only its own rows, so it cannot learn which other tenants exist or are served.
ALTER TABLE worker_tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE worker_tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON worker_tenants FOR SELECT USING (role_name = current_user);

CREATE POLICY worker_scoped ON jobs
    USING (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = jobs.tenant_id))
    WITH CHECK (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = jobs.tenant_id));
CREATE POLICY worker_scoped_read ON suites FOR SELECT
    USING (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = suites.tenant_id));

-- Postgres evaluates every permissive policy, so each role that touches jobs or suites needs SELECT here; own_rows shows it nothing.
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['evalry_app', 'evalry_worker'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('GRANT SELECT ON worker_tenants TO %I', r);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_worker_scoped') THEN
        GRANT SELECT, UPDATE ON jobs TO evalry_worker_scoped;
        GRANT SELECT ON suites, worker_tenants TO evalry_worker_scoped;
    END IF;
END $$;
