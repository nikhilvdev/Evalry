-- Bind a worker id to the database login that may complete jobs under it (plan §5, §9).
-- A held-out result is trusted when a registered worker key signed it. This adds a second factor: once a tenant has any binding,
-- a job carrying an attestation by worker W can only be completed by a session logged in as a role bound to W, so a stolen
-- signing key alone cannot produce results from another machine. Tenants with no binding behave as before.
-- The operator manages this table over the admin connection (evalry worker-bind); no application or worker role can read or
-- write it. The trigger below is SECURITY DEFINER for that reason and checks session_user, the role that actually logged in.

CREATE TABLE worker_logins (
    tenant_id text NOT NULL REFERENCES tenants (tenant_id),
    worker_id text NOT NULL CHECK (worker_id ~ '^[A-Za-z0-9._-]{1,64}$'),
    role_name text NOT NULL CHECK (role_name <> ''),
    PRIMARY KEY (tenant_id, worker_id)
);

CREATE FUNCTION evalry_job_worker_login() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp AS $$
DECLARE signer text;
BEGIN
    IF NEW.state = 'done' AND OLD.state <> 'done'
       AND EXISTS (SELECT 1 FROM worker_logins WHERE tenant_id = NEW.tenant_id) THEN
        signer := NEW.result #>> '{attestation,worker_id}';
        IF signer IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM worker_logins
            WHERE tenant_id = NEW.tenant_id AND worker_id = signer AND role_name = session_user
        ) THEN
            RAISE EXCEPTION 'worker % is not bound to database login %; ask the operator to run evalry worker-bind', signer, session_user
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER jobs_worker_login BEFORE UPDATE ON jobs
    FOR EACH ROW EXECUTE FUNCTION evalry_job_worker_login();
