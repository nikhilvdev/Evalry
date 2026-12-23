-- Content deletion requests (plan §8): a tenant admin or the operator can delete a run's stored code on request. The run record,
-- its scores and the audit log stay (aggregates survive deletion of raw content); this immutable row is the proof the code went
-- on purpose, so a read or a restore check does not mistake it for lost data. One row per run: the first deletion stands.

CREATE TABLE content_deletions (
    tenant_id  text  NOT NULL,
    project_id text  NOT NULL,
    run_id     text  NOT NULL,
    deletion   jsonb NOT NULL,
    PRIMARY KEY (tenant_id, project_id, run_id),
    FOREIGN KEY (tenant_id, project_id, run_id) REFERENCES runs (tenant_id, project_id, run_id)
);

CREATE TRIGGER content_deletions_immutable BEFORE UPDATE OR DELETE ON content_deletions
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE content_deletions ENABLE ROW LEVEL SECURITY;
ALTER TABLE content_deletions FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON content_deletions
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON content_deletions TO evalry_app;
    END IF;
END $$;
