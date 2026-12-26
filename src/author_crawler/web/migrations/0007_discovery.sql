-- Adding an award: discovery with saved pages, questions and corrections
-- (web/adding.py). Never edit an applied file: add the next number.


-- ── One person's discoveries ──────────────────────────────────────────────────

CREATE TABLE app.discoveries (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id         uuid NOT NULL DEFAULT gen_random_uuid(),
    url        text NOT NULL CHECK (url <> ''),
    name       text NOT NULL CHECK (name <> ''),
    award_id   text NOT NULL CHECK (award_id ~ '^[a-z0-9_]{1,80}$'),  -- proposed
    state      text NOT NULL DEFAULT 'working'
               CHECK (state IN ('working', 'question', 'result', 'failed', 'stopped')),
    question   jsonb,
    answers    jsonb NOT NULL DEFAULT '[]',
    labels     jsonb NOT NULL DEFAULT '{}',
    checking   jsonb,    -- the labels of a correction check that is going; NULL: discovering
    recipe     jsonb,
    result     jsonb,    -- what the page shows
    kept       jsonb,    -- what the next check needs and the page doesn't get
    checked    jsonb,    -- a check that found no rule
    reported   uuid,     -- the attempt whose question or result is in the row
    revision   integer NOT NULL DEFAULT 0,
    error      text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (owner_id, id)
);

-- Every page a discovery has read, saved before it is used: none is read twice.
CREATE TABLE app.discovery_pages (
    owner_id     uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    discovery_id uuid NOT NULL,
    n            bigint GENERATED ALWAYS AS IDENTITY,
    fetcher      text NOT NULL CHECK (fetcher IN ('requests', 'browser')),
    url          text NOT NULL CHECK (url <> ''),
    final_url    text,
    status       integer,
    html         text,
    error        text,
    error_status integer,
    saved_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, discovery_id, n),
    CHECK ((html IS NULL) = (error IS NOT NULL)),
    FOREIGN KEY (owner_id, discovery_id) REFERENCES app.discoveries ON DELETE CASCADE
);
-- Addresses can be too long for an index entry.
CREATE UNIQUE INDEX discovery_pages_once ON app.discovery_pages (owner_id, discovery_id, fetcher, md5(url));

-- When jobs were started, for the hourly limit: discarding a discovery takes its jobs with it.
CREATE TABLE app.discovery_starts (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX discovery_starts_by_owner ON app.discovery_starts (owner_id, started_at);


-- ── Discover jobs ─────────────────────────────────────────────────────────────

ALTER TABLE app.jobs ADD COLUMN discovery_id uuid;
ALTER TABLE app.jobs ADD FOREIGN KEY (owner_id, discovery_id) REFERENCES app.discoveries ON DELETE CASCADE;
ALTER TABLE app.jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE app.jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('search', 'collect', 'discover'));
ALTER TABLE app.jobs ADD CONSTRAINT jobs_discover_has_discovery
    CHECK ((kind = 'discover') = (discovery_id IS NOT NULL));
ALTER TABLE app.jobs DROP CONSTRAINT jobs_phase_check;
ALTER TABLE app.jobs ADD CONSTRAINT jobs_phase_check
    CHECK (phase IN ('crawl', 'analyze', 'rescan', 'collect', 'discover'));
ALTER TABLE app.attempts DROP CONSTRAINT attempts_phase_check;
ALTER TABLE app.attempts ADD CONSTRAINT attempts_phase_check
    CHECK (phase IN ('crawl', 'analyze', 'rescan', 'collect', 'discover'));
CREATE UNIQUE INDEX jobs_one_unfinished_per_discovery ON app.jobs (owner_id, discovery_id)
    WHERE state NOT IN ('done', 'stopped', 'failed');


-- ── Who may do what ───────────────────────────────────────────────────────────

DO $$
DECLARE
    private_table text;
BEGIN
    FOREACH private_table IN ARRAY ARRAY['discoveries', 'discovery_pages', 'discovery_starts']
    LOOP
        EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', private_table);
        EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', private_table);
        EXECUTE format('CREATE POLICY own_rows ON app.%I FOR ALL TO crawler_app '
                       'USING (owner_id = app.current_user_id()) '
                       'WITH CHECK (owner_id = app.current_user_id())', private_table);
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON app.discoveries, app.discovery_pages, app.discovery_starts TO crawler_app;


-- ── Deactivating ends their discoveries too ───────────────────────────────────

CREATE POLICY owner_ends ON app.discoveries FOR ALL TO CURRENT_USER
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
    UPDATE app.discoveries SET state = CASE WHEN result IS NULL THEN 'stopped' ELSE 'result' END,
                               checking = NULL, updated_at = now()
        WHERE owner_id = NEW.id AND state = 'working';
    UPDATE app.jobs SET state = 'stopped', phase = NULL, ended_at = now(), error = 'the account was deactivated'
        WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed');
    DELETE FROM app.job_queue WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', coalesce(before, ''), true);
    RETURN NULL;
END $$;
