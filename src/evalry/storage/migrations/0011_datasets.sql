-- Dataset registry (plan §5 A). A version is one immutable row; its lifecycle is append-only events, so "the approved version"
-- cannot change underneath a gate. Held-out items (plan §5: hidden from prompt authors, never sent to generators) live in their
-- own table that the API role can INSERT into but never SELECT from: only the worker roles (the runner side) can read them, so a
-- bug or a stolen API credential cannot leak them. content_hash covers ALL items, held-out included.

CREATE TABLE dataset_versions (
    tenant_id      text        NOT NULL,
    project_id     text        NOT NULL,
    dataset_id     text        NOT NULL CHECK (dataset_id <> ''),
    version        text        NOT NULL CHECK (version <> ''),
    content_hash   text        NOT NULL CHECK (length(content_hash) = 64),
    sensitivity    text        NOT NULL CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted')),
    items          jsonb       NOT NULL,   -- every item except held-out ones
    held_out_count integer     NOT NULL CHECK (held_out_count >= 0),
    created_by     text        NOT NULL,
    created_at     timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, project_id, dataset_id, version),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects (tenant_id, project_id)
);

CREATE TABLE dataset_held_out (
    tenant_id  text  NOT NULL,
    project_id text  NOT NULL,
    dataset_id text  NOT NULL,
    version    text  NOT NULL,
    items      jsonb NOT NULL,
    PRIMARY KEY (tenant_id, project_id, dataset_id, version),
    FOREIGN KEY (tenant_id, project_id, dataset_id, version)
        REFERENCES dataset_versions (tenant_id, project_id, dataset_id, version)
);

CREATE TABLE dataset_events (
    tenant_id  text   NOT NULL,
    project_id text   NOT NULL,
    dataset_id text   NOT NULL,
    version    text   NOT NULL,
    seq        bigint GENERATED ALWAYS AS IDENTITY,
    event      jsonb  NOT NULL,
    PRIMARY KEY (tenant_id, project_id, dataset_id, version, seq),
    FOREIGN KEY (tenant_id, project_id, dataset_id, version)
        REFERENCES dataset_versions (tenant_id, project_id, dataset_id, version)
);

CREATE TRIGGER dataset_versions_immutable BEFORE UPDATE OR DELETE ON dataset_versions
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();
CREATE TRIGGER dataset_held_out_immutable BEFORE UPDATE OR DELETE ON dataset_held_out
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();
CREATE TRIGGER dataset_events_immutable BEFORE UPDATE OR DELETE ON dataset_events
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();

ALTER TABLE dataset_versions ENABLE ROW LEVEL SECURITY; ALTER TABLE dataset_versions FORCE ROW LEVEL SECURITY;
ALTER TABLE dataset_held_out ENABLE ROW LEVEL SECURITY; ALTER TABLE dataset_held_out FORCE ROW LEVEL SECURITY;
ALTER TABLE dataset_events   ENABLE ROW LEVEL SECURITY; ALTER TABLE dataset_events   FORCE ROW LEVEL SECURITY;

-- tenant_isolation trusts a session setting the connecting client chooses (the API picks the tenant from a verified token). A
-- scoped worker must not be able to pick: it is bound only by its worker_tenants mapping, so it is excluded from this policy.
-- CASE (not AND) because SQL does not guarantee evaluation order and pg_has_role errors on a role that does not exist.
CREATE FUNCTION evalry_is_scoped_worker() RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN to_regrole('evalry_worker_scoped') IS NULL THEN false
                ELSE pg_has_role(current_user, 'evalry_worker_scoped', 'member') END
$$;

CREATE POLICY tenant_isolation ON dataset_versions
    USING (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker())
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker());
CREATE POLICY tenant_isolation ON dataset_held_out
    USING (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker())
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true) AND NOT evalry_is_scoped_worker());
CREATE POLICY tenant_isolation ON dataset_events USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

-- The unscoped worker reads across tenants, as it does for suites; scoped workers only their mapped tenants (migration 0010).
CREATE POLICY worker_read ON dataset_held_out FOR SELECT USING (current_user = 'evalry_worker');
CREATE POLICY worker_scoped_read ON dataset_held_out FOR SELECT
    USING (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = dataset_held_out.tenant_id));
CREATE POLICY worker_read ON dataset_versions FOR SELECT USING (current_user = 'evalry_worker');
CREATE POLICY worker_scoped_read ON dataset_versions FOR SELECT
    USING (EXISTS (SELECT 1 FROM worker_tenants w WHERE w.role_name = current_user AND w.tenant_id = dataset_versions.tenant_id));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT, INSERT ON dataset_versions, dataset_events TO evalry_app;
        GRANT INSERT ON dataset_held_out TO evalry_app;   -- write-only: the API can never read a held-out item
        GRANT USAGE ON SEQUENCE dataset_events_seq_seq TO evalry_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_worker') THEN
        GRANT SELECT ON dataset_versions, dataset_held_out TO evalry_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_worker_scoped') THEN
        GRANT SELECT ON dataset_versions, dataset_held_out TO evalry_worker_scoped;
    END IF;
END $$;
