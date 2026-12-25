-- Jobs: a run being worked on, one container's work on one of its phases, which
-- job is working on which site, and the two places everyone shares. web/jobs.py
-- holds the rules; every transaction of its takes advisory lock 781203 first, so
-- they happen one at a time however many web instances there are.

CREATE TABLE app.jobs (
    owner_id        uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id              uuid NOT NULL DEFAULT gen_random_uuid(),
    run_id          uuid NOT NULL,
    kind            text NOT NULL DEFAULT 'search' CHECK (kind IN ('search')),
    state           text NOT NULL DEFAULT 'queued'
                    CHECK (state IN ('queued', 'running', 'waiting', 'stopping', 'done', 'stopped', 'failed')),
    phase           text CHECK (phase IN ('crawl', 'analyze', 'rescan')),
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at      timestamptz,
    ended_at        timestamptz,
    stop_requested  boolean NOT NULL DEFAULT false,
    error           text,
    idempotency_key text NOT NULL CHECK (idempotency_key <> ''),
    seconds_worked  integer NOT NULL DEFAULT 0 CHECK (seconds_worked >= 0),
    failures        integer NOT NULL DEFAULT 0,  -- attempts of `phase` in a row that finished no site
    generation      integer NOT NULL DEFAULT 0,  -- goes up with every attempt and every claim
    PRIMARY KEY (owner_id, id),
    UNIQUE (owner_id, idempotency_key),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE
);
CREATE UNIQUE INDEX jobs_one_unfinished_per_run ON app.jobs (owner_id, run_id)
    WHERE state NOT IN ('done', 'stopped', 'failed');

-- One container's work on one phase. Only the hash of its token is stored.
CREATE TABLE app.attempts (
    owner_id       uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id             uuid NOT NULL DEFAULT gen_random_uuid(),
    job_id         uuid NOT NULL,
    phase          text NOT NULL CHECK (phase IN ('crawl', 'analyze', 'rescan')),
    generation     integer NOT NULL,
    token_hash     text NOT NULL CHECK (token_hash <> ''),
    state          text NOT NULL DEFAULT 'new' CHECK (state IN ('new', 'claimed', 'done', 'dead')),
    lease_until    timestamptz NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    launched_at    timestamptz,
    claimed_at     timestamptz,
    finished_at    timestamptz,
    launch_ref     text,
    todo           bigint[] NOT NULL,           -- the sites it was given
    done           integer NOT NULL DEFAULT 0,  -- progress, as the worker reports it
    total          integer NOT NULL DEFAULT 0,
    finished_sites integer NOT NULL DEFAULT 0,  -- of todo, saved as through this phase
    error          text,
    PRIMARY KEY (owner_id, id),
    FOREIGN KEY (owner_id, job_id) REFERENCES app.jobs ON DELETE CASCADE
);
CREATE UNIQUE INDEX attempts_one_live_per_job ON app.attempts (owner_id, job_id) WHERE state IN ('new', 'claimed');

-- A site being worked on. One person's two jobs can't both hold it.
CREATE TABLE app.site_claims (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    site_id    bigint NOT NULL,
    job_id     uuid NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, site_id),
    FOREIGN KEY (owner_id, site_id) REFERENCES app.sites ON DELETE CASCADE,
    FOREIGN KEY (owner_id, job_id) REFERENCES app.jobs ON DELETE CASCADE
);
CREATE INDEX site_claims_by_job ON app.site_claims (owner_id, job_id);

-- When a crawl of the site began, so a refresh can tell an older crawl from its own.
ALTER TABLE app.sites ADD COLUMN crawl_started_at timestamptz;
ALTER TABLE app.site_results ADD COLUMN crawl_started_at timestamptz;

-- Set while a crawl attempt saves (web/jobs.py sets app.crawl_started).
CREATE FUNCTION app.note_crawl_start() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
DECLARE
    began timestamptz := nullif(current_setting('app.crawl_started', true), '')::timestamptz;
BEGIN
    IF began IS NOT NULL AND (NEW.crawl_status IS DISTINCT FROM OLD.crawl_status
                              OR NEW.crawled_at IS DISTINCT FROM OLD.crawled_at) THEN
        NEW.crawl_started_at := began;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER note_crawl_start BEFORE UPDATE ON app.sites
    FOR EACH ROW EXECUTE FUNCTION app.note_crawl_start();

-- A result keeps the start of the crawl whose text it was read from.
CREATE FUNCTION app.keep_crawl_start() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
BEGIN
    NEW.crawl_started_at := (SELECT crawl_started_at FROM app.sites
                             WHERE owner_id = NEW.owner_id AND id = NEW.site_id);
    RETURN NEW;
END $$;
CREATE TRIGGER keep_crawl_start BEFORE INSERT ON app.site_results
    FOR EACH ROW EXECUTE FUNCTION app.keep_crawl_start();

-- A refresh is asked for at the database's time, the clock crawl starts are on.
CREATE FUNCTION app.date_refresh_request() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
BEGIN
    IF NEW.refresh_requested_at IS NOT NULL THEN
        IF TG_OP = 'INSERT' THEN
            NEW.refresh_requested_at := clock_timestamp();
        ELSIF NEW.refresh_requested_at IS DISTINCT FROM OLD.refresh_requested_at THEN
            NEW.refresh_requested_at := clock_timestamp();
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER date_refresh_request BEFORE INSERT OR UPDATE ON app.run_sites
    FOR EACH ROW EXECUTE FUNCTION app.date_refresh_request();


-- ── The queue and the two places ──────────────────────────────────────────────

-- One row per unfinished job, holding only what has to be compared between
-- people: age, whether it wants a place, which of the two it has, when the
-- watchdog should look, and how preparing it has gone. Not forced and nothing granted, like sessions: the web
-- side reaches it only through the functions below, which run as the owner.
CREATE TABLE app.job_queue (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    job_id     uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ready      boolean NOT NULL DEFAULT true,        -- wants a place
    slot       smallint UNIQUE CHECK (slot IN (1, 2)),  -- at most two, over everyone
    attempt_id uuid,
    due_at     timestamptz,                          -- the live attempt's lease; after an error, when to try again
    errors     integer NOT NULL DEFAULT 0,           -- tries in a row that couldn't prepare it
    PRIMARY KEY (job_id),
    CHECK (NOT (ready AND slot IS NOT NULL)),
    FOREIGN KEY (owner_id, job_id) REFERENCES app.jobs ON DELETE CASCADE
);
CREATE INDEX job_queue_by_attempt ON app.job_queue (attempt_id);
ALTER TABLE app.job_queue ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON app.job_queue FOR ALL TO crawler_app
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());

-- For the person set in the transaction, and only their own jobs.
CREATE FUNCTION app.queue_add(p_job uuid) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ INSERT INTO app.job_queue (owner_id, job_id) VALUES (app.current_user_id(), p_job) $$;

-- A place for this job, if one is free and no older job (but those skipped) wants it.
CREATE FUNCTION app.queue_take(p_job uuid, p_skip uuid[]) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
    place smallint;
    first uuid;
BEGIN
    SELECT n INTO place FROM generate_series(1, 2) AS n
        WHERE NOT EXISTS (SELECT 1 FROM app.job_queue WHERE slot = n) ORDER BY n LIMIT 1;
    SELECT job_id INTO first FROM app.job_queue WHERE ready AND job_id <> ALL (p_skip)
            AND (due_at IS NULL OR due_at <= clock_timestamp())
        ORDER BY created_at, job_id LIMIT 1;
    IF place IS NULL OR first IS DISTINCT FROM p_job THEN
        RETURN false;
    END IF;
    UPDATE app.job_queue SET slot = place, ready = false
        WHERE job_id = p_job AND owner_id = app.current_user_id();
    RETURN FOUND;
END $$;

CREATE FUNCTION app.queue_working(p_job uuid, p_attempt uuid, p_due timestamptz) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ UPDATE app.job_queue SET attempt_id = p_attempt, due_at = p_due, errors = 0
          WHERE job_id = p_job AND owner_id = app.current_user_id() $$;

-- Gives the place back until something of this person's changes.
CREATE FUNCTION app.queue_wait(p_job uuid) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ UPDATE app.job_queue SET slot = NULL, ready = false, attempt_id = NULL, due_at = NULL, errors = 0
          WHERE job_id = p_job AND owner_id = app.current_user_id() $$;

CREATE FUNCTION app.queue_wake() RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ UPDATE app.job_queue SET ready = true
          WHERE owner_id = app.current_user_id() AND slot IS NULL $$;

CREATE FUNCTION app.queue_remove(p_job uuid) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ DELETE FROM app.job_queue WHERE job_id = p_job AND owner_id = app.current_user_id() $$;

-- One more try that couldn't prepare the job: it waits p_base seconds, doubled
-- each time, before the next. Returns how many in a row.
CREATE FUNCTION app.queue_error(p_job uuid, p_base double precision) RETURNS integer
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ UPDATE app.job_queue
          SET errors = errors + 1,
              due_at = clock_timestamp() + make_interval(secs => p_base * power(2, least(errors, 6)))
          WHERE job_id = p_job AND owner_id = app.current_user_id()
          RETURNING errors $$;

-- 1 is next. A number only: nothing about whose jobs are ahead.
CREATE FUNCTION app.queue_position(p_job uuid) RETURNS integer
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT 1 + (SELECT count(*)::integer FROM app.job_queue o
                      WHERE o.ready AND (o.created_at, o.job_id) < (q.created_at, q.job_id))
          FROM app.job_queue q
          WHERE q.job_id = p_job AND q.owner_id = app.current_user_id() AND q.ready $$;

-- For the service itself, with nobody set: which job to act for. Ids only.
CREATE FUNCTION app.queue_next(p_skip uuid[]) RETURNS TABLE (owner_id uuid, job_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT q.owner_id, q.job_id FROM app.job_queue q
          WHERE q.ready AND q.job_id <> ALL (p_skip)
            AND (q.due_at IS NULL OR q.due_at <= clock_timestamp())
            AND (SELECT count(*) FROM app.job_queue WHERE slot IS NOT NULL) < 2
          ORDER BY q.created_at, q.job_id LIMIT 1 $$;

-- What the watchdog should have looked at p_ago seconds ago or longer.
CREATE FUNCTION app.queue_due(p_ago double precision) RETURNS TABLE (owner_id uuid, job_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT owner_id, job_id FROM app.job_queue WHERE due_at <= clock_timestamp() - make_interval(secs => p_ago) ORDER BY due_at $$;

CREATE FUNCTION app.queue_attempt(p_attempt uuid) RETURNS TABLE (owner_id uuid, job_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT owner_id, job_id FROM app.job_queue WHERE attempt_id = p_attempt $$;

-- How many jobs are unfinished, and in how many seconds one next needs looking at.
CREATE FUNCTION app.queue_pending() RETURNS TABLE (jobs bigint, seconds double precision)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT count(*), extract(epoch FROM min(due_at)  -- not a job that only waits for a place
                  FILTER (WHERE NOT ready OR due_at > clock_timestamp()) - clock_timestamp())::double precision
          FROM app.job_queue $$;


-- ── Who may do what ───────────────────────────────────────────────────────────

DO $$
DECLARE
    private_table text;
BEGIN
    FOREACH private_table IN ARRAY ARRAY['jobs', 'attempts', 'site_claims']
    LOOP
        EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', private_table);
        EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', private_table);
        EXECUTE format('CREATE POLICY own_rows ON app.%I FOR ALL TO crawler_app '
                       'USING (owner_id = app.current_user_id()) '
                       'WITH CHECK (owner_id = app.current_user_id())', private_table);
    END LOOP;
    -- The owner too, one person at a time: deactivating ends their jobs.
    FOREACH private_table IN ARRAY ARRAY['jobs', 'attempts', 'site_claims', 'runs']
    LOOP
        EXECUTE format('CREATE POLICY owner_ends ON app.%I FOR ALL TO CURRENT_USER '
                       'USING (owner_id = app.current_user_id()) '
                       'WITH CHECK (owner_id = app.current_user_id())', private_table);
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON app.jobs, app.attempts, app.site_claims TO crawler_app;

REVOKE ALL ON FUNCTION app.note_crawl_start(), app.keep_crawl_start(), app.date_refresh_request(),
    app.queue_add(uuid), app.queue_take(uuid, uuid[]), app.queue_working(uuid, uuid, timestamptz),
    app.queue_wait(uuid), app.queue_wake(), app.queue_remove(uuid), app.queue_position(uuid),
    app.queue_next(uuid[]), app.queue_due(double precision), app.queue_attempt(uuid), app.queue_pending(),
    app.queue_error(uuid, double precision) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.queue_add(uuid), app.queue_take(uuid, uuid[]),
    app.queue_working(uuid, uuid, timestamptz), app.queue_wait(uuid), app.queue_wake(), app.queue_remove(uuid),
    app.queue_position(uuid), app.queue_next(uuid[]), app.queue_due(double precision), app.queue_attempt(uuid),
    app.queue_pending(), app.queue_error(uuid, double precision) TO crawler_app;


-- ── Deactivating ends their work too ──────────────────────────────────────────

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
    UPDATE app.attempts SET state = 'dead', finished_at = now()
        WHERE owner_id = NEW.id AND state IN ('new', 'claimed');
    UPDATE app.runs SET state = 'stopped', ended_at = now()
        WHERE owner_id = NEW.id AND id IN (SELECT run_id FROM app.jobs
            WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed'));
    UPDATE app.jobs SET state = 'stopped', phase = NULL, ended_at = now(), error = 'the account was deactivated'
        WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed');
    DELETE FROM app.job_queue WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', coalesce(before, ''), true);
    RETURN NULL;
END $$;
