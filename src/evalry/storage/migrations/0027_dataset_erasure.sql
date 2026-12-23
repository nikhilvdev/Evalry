-- Erasing a dataset version's content on request (plan §8). A version is normally immutable, so erasure is one narrow, audited
-- exception: evalry_erase_dataset() records why, empties the version's items and held-out items, and empties the task content of
-- every suite built from it. Ids and content hashes stay, so past runs, baselines and gate decisions still say what they measured.
--
-- The application role has no UPDATE or DELETE on these tables, and the triggers still refuse every change unless the transaction
-- is inside this function (it sets evalry.erasing for its own transaction only). The function takes the tenant from the session
-- the API bound from the verified token, never from an argument, so it cannot be pointed at another tenant.

CREATE TABLE dataset_erasures (
    tenant_id  text  NOT NULL,
    project_id text  NOT NULL,
    dataset_id text  NOT NULL,
    version    text  NOT NULL,
    erasure    jsonb NOT NULL,
    PRIMARY KEY (tenant_id, project_id, dataset_id, version),
    FOREIGN KEY (tenant_id, project_id, dataset_id, version)
        REFERENCES dataset_versions (tenant_id, project_id, dataset_id, version)
);

CREATE TRIGGER dataset_erasures_immutable BEFORE UPDATE OR DELETE ON dataset_erasures
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change();
ALTER TABLE dataset_erasures ENABLE ROW LEVEL SECURITY;
ALTER TABLE dataset_erasures FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON dataset_erasures
    USING (tenant_id = current_setting('evalry.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('evalry.tenant_id', true));

CREATE FUNCTION evalry_forbid_change_unless_erasing() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('evalry.erasing', true) = 'on' THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    RAISE EXCEPTION '% rows are immutable (attempted %)', TG_TABLE_NAME, TG_OP USING ERRCODE = 'integrity_constraint_violation';
END $$;

DROP TRIGGER dataset_versions_immutable ON dataset_versions;
DROP TRIGGER dataset_held_out_immutable ON dataset_held_out;
DROP TRIGGER suites_immutable ON suites;
CREATE TRIGGER dataset_versions_immutable BEFORE UPDATE OR DELETE ON dataset_versions
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change_unless_erasing();
CREATE TRIGGER dataset_held_out_immutable BEFORE UPDATE OR DELETE ON dataset_held_out
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change_unless_erasing();
CREATE TRIGGER suites_immutable BEFORE UPDATE OR DELETE ON suites
    FOR EACH ROW EXECUTE FUNCTION evalry_forbid_change_unless_erasing();

-- Returns {"erasure": {...}, "new": bool}, or NULL if the version does not exist. Every statement names the tenant itself, so it
-- is correct whether the function owner is subject to row-level security or not.
CREATE FUNCTION evalry_erase_dataset(
    p_project text, p_dataset text, p_version text, p_by text, p_at timestamptz, p_reason text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    t text := current_setting('evalry.tenant_id', true);
    done jsonb;
    ver record;
    suite_list jsonb;
    erasure jsonb;
BEGIN
    IF t IS NULL OR t = '' THEN
        RAISE EXCEPTION 'no tenant is bound to this session' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT e.erasure INTO done FROM dataset_erasures e
        WHERE e.tenant_id = t AND e.project_id = p_project AND e.dataset_id = p_dataset AND e.version = p_version;
    IF done IS NOT NULL THEN
        RETURN jsonb_build_object('erasure', done, 'new', false);
    END IF;
    SELECT v.content_hash, jsonb_array_length(v.items) AS n, coalesce(
        (SELECT jsonb_array_length(h.items) FROM dataset_held_out h WHERE h.tenant_id = t AND h.project_id = p_project
            AND h.dataset_id = p_dataset AND h.version = p_version), 0) AS held
        INTO ver FROM dataset_versions v
        WHERE v.tenant_id = t AND v.project_id = p_project AND v.dataset_id = p_dataset AND v.version = p_version;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    SELECT coalesce(jsonb_agg(s.suite_version ORDER BY s.suite_version), '[]'::jsonb) INTO suite_list FROM suites s
        WHERE s.tenant_id = t AND s.project_id = p_project
          AND s.source->>'dataset_id' = p_dataset AND s.source->>'version' = p_version;
    erasure := jsonb_build_object(
        'dataset_id', p_dataset, 'version', p_version, 'content_hash', ver.content_hash, 'requested_by', p_by,
        'requested_at', p_at, 'reason', p_reason, 'items', ver.n + ver.held, 'suites', suite_list);
    INSERT INTO dataset_erasures VALUES (t, p_project, p_dataset, p_version, erasure);
    PERFORM set_config('evalry.erasing', 'on', true);
    UPDATE dataset_versions SET items = '[]', held_out_gradable = '[]', held_out_tags = '{}'
        WHERE tenant_id = t AND project_id = p_project AND dataset_id = p_dataset AND version = p_version;
    DELETE FROM dataset_held_out
        WHERE tenant_id = t AND project_id = p_project AND dataset_id = p_dataset AND version = p_version;
    UPDATE suites SET tasks = '[]'
        WHERE tenant_id = t AND project_id = p_project
          AND source->>'dataset_id' = p_dataset AND source->>'version' = p_version;
    PERFORM set_config('evalry.erasing', 'off', true);
    RETURN jsonb_build_object('erasure', erasure, 'new', true);
END $$;

REVOKE ALL ON FUNCTION evalry_erase_dataset(text, text, text, text, timestamptz, text) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'evalry_app') THEN
        GRANT SELECT ON dataset_erasures TO evalry_app;
        GRANT EXECUTE ON FUNCTION evalry_erase_dataset(text, text, text, text, timestamptz, text) TO evalry_app;
    END IF;
END $$;
