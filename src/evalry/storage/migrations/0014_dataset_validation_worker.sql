-- Reference validation runs in the sandbox, which only a worker has, so a worker has to file its result (plan §5 B). The API creates
-- a version with the pure checks and leaves reference validation as `not_run`; a worker finds such versions, reads the full version
-- (held-out items included: only worker roles can), runs the reference and the stub in the sandbox and appends a new report. The
-- latest report governs approval, so the new one carries the other checks' results over unchanged. A worker may only read and append
-- reports, never edit or delete one (the immutability trigger from 0013 stays), and a scoped worker only for the tenants mapped to
-- it in worker_tenants (0010).
--
-- tenant_isolation trusts a session setting the client chooses (see 0012), so a scoped worker, which is about to receive grants
-- here, is excluded from it and bound by its mapping only. evalry_is_scoped_worker() comes from 0011.

DROP POLICY tenant_isolation ON dataset_check_reports;
CREATE POLICY tenant_isolation ON dataset_check_reports
    USING (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker())
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker());

CREATE POLICY worker_read ON dataset_check_reports FOR SELECT USING (current_user = 'evalry_worker');
CREATE POLICY worker_insert ON dataset_check_reports FOR INSERT WITH CHECK (current_user = 'evalry_worker');
CREATE POLICY worker_scoped_read ON dataset_check_reports FOR SELECT
    USING (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = dataset_check_reports.tenant_id));
CREATE POLICY worker_scoped_insert ON dataset_check_reports FOR INSERT
    WITH CHECK (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = dataset_check_reports.tenant_id));

DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['evalry_worker', 'evalry_worker_scoped'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('GRANT SELECT, INSERT ON dataset_check_reports TO %I', r);
            EXECUTE format('GRANT USAGE ON SEQUENCE dataset_check_reports_seq_seq TO %I', r);
        END IF;
    END LOOP;
END $$;
