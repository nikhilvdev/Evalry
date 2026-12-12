-- Dataset quality-check reports (plan §5 B). One row per run of the checks on a version, append-only: the first is written in the same
-- transaction as the version itself (the API cannot read held-out items back, so the checks must run while the version is created);
-- a later run, for example reference validation in the sandbox, adds another row and the latest one governs approval. A report names
-- item ids and kinds of problem only, never content or a matched value (see evalry.dataset_checks).

CREATE TABLE dataset_check_reports (
    tenant_id  text   NOT NULL,
    project_id text   NOT NULL,
    dataset_id text   NOT NULL,
    version    text   NOT NULL,
    seq        bigint GENERATED ALWAYS AS IDENTITY,
    report     jsonb  NOT NULL,
    PRIMARY KEY (tenant_id, project_id, dataset_id, version, seq),
    FOREIGN KEY (tenant_id, project_id, dataset_id, version)
        REFERENCES dataset_versions (tenant_id, project_id, dataset_id, version)
);

CREATE TRIGGER dataset_check_reports_immutable BEFORE UPDATE OR DELETE ON dataset_check_reports
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE dataset_check_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE dataset_check_reports FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON dataset_check_reports USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON dataset_check_reports TO evalry_app;
        GRANT USAGE ON SEQUENCE dataset_check_reports_seq_seq TO evalry_app;
    END IF;
END $$;
