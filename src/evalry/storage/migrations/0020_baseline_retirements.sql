-- Baseline retirement (plan §6): a baseline can stop being the comparison point of regression gates. The baseline row itself stays
-- immutable; a retirement is a separate immutable row that points at it, with who retired it, when and why. A baseline is retired
-- at most once (the primary key), there is no undo, and a retirement must point at a real baseline of the same project.

CREATE TABLE baseline_retirements (
    tenant_id   text        NOT NULL,
    project_id  text        NOT NULL,
    baseline_id text        NOT NULL,
    retired_at  timestamptz NOT NULL,
    retirement  jsonb       NOT NULL,
    PRIMARY KEY (tenant_id, project_id, baseline_id),
    FOREIGN KEY (tenant_id, project_id, baseline_id) REFERENCES baselines (tenant_id, project_id, baseline_id)
);

CREATE TRIGGER baseline_retirements_immutable BEFORE UPDATE OR DELETE ON baseline_retirements
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE baseline_retirements ENABLE ROW LEVEL SECURITY;
ALTER TABLE baseline_retirements FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON baseline_retirements
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON baseline_retirements TO evalry_app;
    END IF;
END $$;
