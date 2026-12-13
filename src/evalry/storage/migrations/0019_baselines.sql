-- Baselines (plan §6, §8): a run approved as the comparison point of regression gates, with who approved it and when. Immutable
-- like runs and decisions, so a gate that names a baseline always means the same run. The access layer checks the role and that
-- the run is one the platform graded itself; the database guarantees tenant isolation, immutability and that the run exists.

CREATE TABLE baselines (
    tenant_id   text        NOT NULL,
    project_id  text        NOT NULL,
    baseline_id text        NOT NULL CHECK (baseline_id <> ''),
    run_id      text        NOT NULL,
    environment text        NOT NULL CHECK (environment IN ('dev', 'staging', 'production')),
    baseline    jsonb       NOT NULL,
    approved_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, project_id, baseline_id),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, project_id),
    FOREIGN KEY (tenant_id, project_id, run_id) REFERENCES runs (tenant_id, project_id, run_id)
);

CREATE TRIGGER baselines_immutable BEFORE UPDATE OR DELETE ON baselines
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE baselines ENABLE ROW LEVEL SECURITY;
ALTER TABLE baselines FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON baselines
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON baselines TO evalry_app;
    END IF;
END $$;
