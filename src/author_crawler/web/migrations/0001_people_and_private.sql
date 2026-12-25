-- People, and what is private to each of them (docs/WEB.md, stage 1).
--
-- Every private table has an owner_id, row security that shows a person only
-- their own rows, and foreign keys that carry the owner, so that a row can't
-- point at someone else's even if a policy were wrong. Never edit an applied
-- file: add the next number (web/migrate.py refuses a changed one).

CREATE SCHEMA app;  -- only protected tables live here

-- What the web side runs as. No login and no password: whoever deploys makes a
-- login role that is a member. Roles belong to the whole server, so another
-- database may have made it already, or be making it now.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crawler_app') THEN
        BEGIN
            CREATE ROLE crawler_app NOLOGIN NOBYPASSRLS;
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
            NULL;
        END;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crawler_app' AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the role crawler_app can bypass row security';
    END IF;
END $$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA app TO crawler_app;

-- NULL when no one is set, which no row's owner equals.
-- A new function is executable by PUBLIC until revoked: do so in later files too.
CREATE FUNCTION app.current_user_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(current_setting('app.user_id', true), '')::uuid $$;
REVOKE ALL ON FUNCTION app.current_user_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.current_user_id() TO crawler_app;


CREATE TABLE app.users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL UNIQUE CHECK (email = lower(email) AND email LIKE '_%@_%'),
    google_sub    text UNIQUE CHECK (google_sub <> ''),
    name          text,
    active        boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_login_at timestamptz
);

CREATE TABLE app.user_settings (
    owner_id   uuid PRIMARY KEY REFERENCES app.users ON DELETE CASCADE,
    reuse_days integer NOT NULL DEFAULT 180 CHECK (reuse_days BETWEEN 1 AND 3650),
    time_zone  text NOT NULL DEFAULT 'UTC' CHECK (time_zone <> '')
);

-- One person's rows of the SQLite `authors` table.
CREATE TABLE app.sites (
    owner_id         uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id               bigint GENERATED ALWAYS AS IDENTITY,
    page_key         text NOT NULL CHECK (page_key <> ''),
    url              text NOT NULL CHECK (url <> ''),
    crawl_status     text NOT NULL DEFAULT 'pending'
                     CHECK (crawl_status IN ('pending', 'crawled', 'failed')),
    markdown         text,
    crawl_error      text,
    crawled_at       timestamptz,
    analyze_status   text NOT NULL DEFAULT 'pending'
                     CHECK (analyze_status IN ('pending', 'done', 'failed', 'skipped')),
    analyze_error    text,
    author_emails    text,  -- NULL: never analysed. '': nothing found. Export relies on it.
    rep_emails       text,
    check_emails     text,
    contact_links    text,
    page_status      text CHECK (page_status IN
                     ('ok', 'blocked', 'error_page', 'parked', 'contact_page_missing')),
    contact_page_url text,
    email_pages      text,
    rescanned        boolean NOT NULL DEFAULT false,
    source_award     text,
    source_url       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, id),
    UNIQUE (owner_id, page_key)
);

-- One per successful analysis, never changed (no UPDATE is granted).
CREATE TABLE app.site_results (
    owner_id         uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id               bigint GENERATED ALWAYS AS IDENTITY,
    site_id          bigint NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    crawled_at       timestamptz NOT NULL,
    analyzed_at      timestamptz NOT NULL,
    author_emails    text,
    rep_emails       text,
    check_emails     text,
    contact_links    text,
    page_status      text CHECK (page_status IN
                     ('ok', 'blocked', 'error_page', 'parked', 'contact_page_missing')),
    contact_page_url text,
    email_pages      text,
    email_sources    jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(email_sources) = 'object'),
    crawl_note       text,
    input_tokens     integer CHECK (input_tokens >= 0),
    output_tokens    integer CHECK (output_tokens >= 0),
    PRIMARY KEY (owner_id, id),
    -- For run_sites, so a pin can only be a result of its own site. Also the
    -- index for "a site's latest result".
    UNIQUE (owner_id, site_id, id),
    FOREIGN KEY (owner_id, site_id) REFERENCES app.sites ON DELETE CASCADE
);

CREATE TABLE app.runs (
    owner_id      uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id            uuid NOT NULL DEFAULT gen_random_uuid(),
    file_name     text,
    name          text,
    state         text NOT NULL DEFAULT 'new'
                  CHECK (state IN ('new', 'running', 'stopped', 'finished', 'failed')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    started_at    timestamptz,
    ended_at      timestamptz,
    input_tokens  bigint NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost          numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost >= 0),
    error         text,
    PRIMARY KEY (owner_id, id)
);

-- A site in a run's list can't be deleted on its own, nor can a pinned result.
CREATE TABLE app.run_sites (
    owner_id             uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id               uuid NOT NULL,
    site_id              bigint NOT NULL,
    position             integer NOT NULL CHECK (position >= 0),
    result_id            bigint,  -- the pinned snapshot; NULL: none yet
    refresh_requested_at timestamptz,
    refresh_error        text,
    PRIMARY KEY (owner_id, run_id, site_id),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE,
    FOREIGN KEY (owner_id, site_id) REFERENCES app.sites,
    FOREIGN KEY (owner_id, site_id, result_id) REFERENCES app.site_results (owner_id, site_id, id)
);
CREATE INDEX run_sites_in_order ON app.run_sites (owner_id, run_id, position);
CREATE INDEX run_sites_by_site ON app.run_sites (owner_id, site_id, result_id);

CREATE TABLE app.run_sources (
    owner_id     uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id       uuid NOT NULL,
    site_id      bigint NOT NULL,
    source_url   text NOT NULL DEFAULT '',  -- '' rather than NULL, so the key works
    source_award text NOT NULL DEFAULT '',
    award_id     text NOT NULL DEFAULT '',
    edition      text NOT NULL DEFAULT '',
    position     integer NOT NULL CHECK (position >= 0),  -- order within the site
    PRIMARY KEY (owner_id, run_id, site_id, source_url, source_award, award_id, edition),
    FOREIGN KEY (owner_id, run_id, site_id) REFERENCES app.run_sites ON DELETE CASCADE
);

CREATE TABLE app.run_exclusions (
    owner_id    uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    run_id      uuid NOT NULL,
    address     text NOT NULL CHECK (address <> '' AND address = lower(address)),
    excluded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, run_id, address),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE
);

-- Per person on purpose: a shared cache would reveal other people's sites.
CREATE TABLE app.domain_checks (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    domain     text NOT NULL CHECK (domain <> '' AND domain = lower(domain)),
    problem    text NOT NULL,  -- '': takes mail
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, domain)
);

CREATE TABLE app.collections (
    owner_id     uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id           bigint GENERATED ALWAYS AS IDENTITY,
    award_id     text NOT NULL CHECK (award_id <> ''),
    edition_key  text NOT NULL CHECK (edition_key <> ''),
    job          uuid,  -- the editions of one Collect share it
    started_at   timestamptz,
    finished_at  timestamptz,
    state        text NOT NULL
                 CHECK (state IN ('running', 'complete', 'partial', 'failed', 'stopped')),
    sample       boolean NOT NULL DEFAULT false,
    sites        integer CHECK (sites >= 0),
    failed_pages integer NOT NULL DEFAULT 0 CHECK (failed_pages >= 0),
    error        text,
    PRIMARY KEY (owner_id, id)
);
CREATE INDEX collections_by_award ON app.collections (owner_id, award_id, edition_key);

CREATE TABLE app.collection_sites (
    owner_id      uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    collection_id bigint NOT NULL,
    url           text NOT NULL CHECK (url <> ''),
    source_url    text NOT NULL DEFAULT '',
    position      integer NOT NULL CHECK (position >= 0),
    PRIMARY KEY (owner_id, collection_id, url, source_url),
    FOREIGN KEY (owner_id, collection_id) REFERENCES app.collections ON DELETE CASCADE
);


-- ── Who may do what ───────────────────────────────────────────────────────────

-- A person reads their own row and writes none. Not forced: the sign-in
-- functions of 1.2 run as the owner and have to find anyone.
ALTER TABLE app.users ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_row ON app.users FOR SELECT TO crawler_app USING (id = app.current_user_id());
GRANT SELECT ON app.users TO crawler_app;

DO $$
DECLARE
    private_table text;
BEGIN
    FOREACH private_table IN ARRAY ARRAY['user_settings', 'sites', 'site_results', 'runs',
        'run_sites', 'run_sources', 'run_exclusions', 'domain_checks', 'collections',
        'collection_sites']
    LOOP
        EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', private_table);
        EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', private_table);
        EXECUTE format('CREATE POLICY own_rows ON app.%I FOR ALL TO crawler_app '
                       'USING (owner_id = app.current_user_id()) '
                       'WITH CHECK (owner_id = app.current_user_id())', private_table);
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON
    app.user_settings, app.sites, app.runs, app.run_sites, app.run_sources, app.run_exclusions,
    app.domain_checks, app.collections, app.collection_sites
    TO crawler_app;
GRANT SELECT, INSERT, DELETE ON app.site_results TO crawler_app;
