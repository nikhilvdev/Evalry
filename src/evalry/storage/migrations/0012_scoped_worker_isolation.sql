-- Closes a hole in 0010. tenant_isolation trusts the session setting evalry.tenant_id, which the connecting client chooses (the API
-- takes it from a verified token). A scoped worker role (member of evalry_worker_scoped) has SELECT on suites and SELECT/UPDATE on
-- jobs, so a compromised scoped worker could set that setting to another tenant and read its hidden tests or touch its jobs. Scoped
-- workers are now excluded from tenant_isolation and bound only by their worker_tenants mapping (worker_scoped policies, 0010).
-- evalry_is_scoped_worker() comes from 0011.

DROP POLICY tenant_isolation ON suites;
CREATE POLICY tenant_isolation ON suites
    USING (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker())
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker());

DROP POLICY tenant_isolation ON jobs;
CREATE POLICY tenant_isolation ON jobs
    USING (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker())
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker());
