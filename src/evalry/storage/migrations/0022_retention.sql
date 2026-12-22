-- Retention and legal hold (plan §8): each change to a project's retention window or hold is one immutable row; the highest
-- version is the policy in force and the rows are their own history. Only raw run code is ever purged (from object storage);
-- run rows, scores, decisions and audit events are untouched. The access layer checks the tenant-admin role and audits every
-- change; the database guarantees tenant isolation and immutability.

CREATE TABLE retention_settings (
    tenant_id  text    NOT NULL,
    project_id text    NOT NULL,
    version    integer NOT NULL CHECK (version >= 1),
    setting    jsonb   NOT NULL,
    PRIMARY KEY (tenant_id, project_id, version),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, project_id)
);

CREATE TRIGGER retention_settings_immutable BEFORE UPDATE OR DELETE ON retention_settings
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE retention_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE retention_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON retention_settings
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON retention_settings TO evalry_app;
    END IF;
END $$;
