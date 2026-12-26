-- The shared award library, and collecting (web/library.py, web/collecting.py).
-- Never edit an applied file: add the next number.


-- ── Awards: the one table everyone shares ─────────────────────────────────────

-- Every version of every award that differs from, or isn't among, the built-in
-- ones. The highest version is how the award is now; none is changed or deleted.
CREATE TABLE app.award_versions (
    award_id   text NOT NULL CHECK (award_id ~ '^[a-z0-9_]{1,80}$'),
    version    integer NOT NULL CHECK (version >= 1),
    definition jsonb CHECK (definition IS NULL OR (definition ->> 'id' = award_id
                                                   AND octet_length(definition::text) <= 2000000)),
    removed    boolean NOT NULL DEFAULT false,
    change     text NOT NULL CHECK (change IN ('start pages', 'added', 'imported', 'edited', 'restored', 'removed')),
    changed_by uuid REFERENCES app.users ON DELETE SET NULL,
    changed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (award_id, version),
    CHECK (removed = (definition IS NULL))
);

ALTER TABLE app.award_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.award_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY signed_in ON app.award_versions FOR SELECT TO crawler_app
    USING (app.current_user_id() IS NOT NULL);
-- For save_award, which runs as the owner. Reading and adding only.
CREATE POLICY owner_reads ON app.award_versions FOR SELECT TO CURRENT_USER
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY owner_adds ON app.award_versions FOR INSERT TO CURRENT_USER
    WITH CHECK (changed_by = app.current_user_id());
GRANT SELECT ON app.award_versions TO crawler_app;

-- The only way to write: a new version, if the newest is still the one the
-- caller saw (0: there is none). NULL if somebody was faster.
CREATE FUNCTION app.save_award(p_id text, p_expected integer, p_definition jsonb, p_change text) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
    newest integer;
BEGIN
    IF app.current_user_id() IS NULL THEN
        RAISE EXCEPTION 'nobody is signed in' USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('award:' || p_id, 0));
    SELECT coalesce(max(version), 0) INTO newest FROM app.award_versions WHERE award_id = p_id;
    IF newest IS DISTINCT FROM p_expected THEN
        RETURN NULL;
    END IF;
    INSERT INTO app.award_versions (award_id, version, definition, removed, change, changed_by)
        VALUES (p_id, newest + 1, p_definition, p_definition IS NULL, p_change, app.current_user_id());
    RETURN newest + 1;
END $$;
REVOKE ALL ON FUNCTION app.save_award(text, integer, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.save_award(text, integer, jsonb, text) TO crawler_app;


-- ── Collect jobs ──────────────────────────────────────────────────────────────

ALTER TABLE app.jobs ALTER COLUMN run_id DROP NOT NULL;
ALTER TABLE app.jobs ADD COLUMN request jsonb;
ALTER TABLE app.jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE app.jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('search', 'collect'));
ALTER TABLE app.jobs ADD CONSTRAINT jobs_search_has_run CHECK ((kind = 'search') = (run_id IS NOT NULL));
ALTER TABLE app.jobs ADD CONSTRAINT jobs_collect_has_request CHECK ((kind = 'collect') = (request IS NOT NULL));
ALTER TABLE app.jobs DROP CONSTRAINT jobs_phase_check;
ALTER TABLE app.jobs ADD CONSTRAINT jobs_phase_check CHECK (phase IN ('crawl', 'analyze', 'rescan', 'collect'));
ALTER TABLE app.attempts DROP CONSTRAINT attempts_phase_check;
ALTER TABLE app.attempts ADD CONSTRAINT attempts_phase_check
    CHECK (phase IN ('crawl', 'analyze', 'rescan', 'collect'));


-- ── Collections ───────────────────────────────────────────────────────────────

ALTER TABLE app.collections DROP CONSTRAINT collections_state_check;
ALTER TABLE app.collections ADD CONSTRAINT collections_state_check
    CHECK (state IN ('waiting', 'running', 'complete', 'partial', 'failed', 'stopped'));
ALTER TABLE app.collections ADD FOREIGN KEY (owner_id, job) REFERENCES app.jobs ON DELETE CASCADE;
ALTER TABLE app.collections
    ADD COLUMN award_name    text,     -- as they were when collected
    ADD COLUMN label         text,
    ADD COLUMN position      integer,
    ADD COLUMN tries         integer NOT NULL DEFAULT 0,
    ADD COLUMN limited       boolean NOT NULL DEFAULT false,
    ADD COLUMN refused_pages integer NOT NULL DEFAULT 0 CHECK (refused_pages >= 0),
    ADD COLUMN pages_read    integer NOT NULL DEFAULT 0 CHECK (pages_read >= 0);
CREATE UNIQUE INDEX collections_one_unfinished ON app.collections (owner_id, award_id, edition_key)
    WHERE state IN ('waiting', 'running') AND NOT sample;
CREATE INDEX collections_by_job ON app.collections (owner_id, job, position);

ALTER TABLE app.collection_sites ADD COLUMN page_key text NOT NULL;
-- Two long addresses don't fit one index entry.
ALTER TABLE app.collection_sites DROP CONSTRAINT collection_sites_pkey;
ALTER TABLE app.collection_sites ADD PRIMARY KEY (owner_id, collection_id, position);

-- What a review made from collections was made of; NULL for an uploaded file.
ALTER TABLE app.reviews ADD COLUMN source jsonb;


-- ── Deactivating ends their collections too ───────────────────────────────────

CREATE POLICY owner_ends ON app.collections FOR ALL TO CURRENT_USER
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());

CREATE OR REPLACE FUNCTION app.end_access() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
DECLARE
    before text := current_setting('app.user_id', true);
BEGIN
    PERFORM pg_advisory_xact_lock(781203);
    DELETE FROM app.sessions WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', NEW.id::text, true);
    DELETE FROM app.key_refs WHERE owner_id = NEW.id;
    DELETE FROM app.site_claims WHERE owner_id = NEW.id;
    PERFORM app.lose_calls(id) FROM app.attempts WHERE owner_id = NEW.id AND state IN ('new', 'claimed');
    UPDATE app.attempts SET state = 'dead', finished_at = now()
        WHERE owner_id = NEW.id AND state IN ('new', 'claimed');
    UPDATE app.runs SET state = 'stopped', ended_at = now()
        WHERE owner_id = NEW.id AND id IN (SELECT run_id FROM app.jobs
            WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed'));
    UPDATE app.collections SET state = 'stopped', finished_at = now()
        WHERE owner_id = NEW.id AND state IN ('waiting', 'running');
    UPDATE app.jobs SET state = 'stopped', phase = NULL, ended_at = now(), error = 'the account was deactivated'
        WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed');
    DELETE FROM app.job_queue WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', coalesce(before, ''), true);
    RETURN NULL;
END $$;
