-- Every paid Claude request, recorded before it is sent, so that one whose
-- answer was lost is known about and never sent again by itself. web/work.py
-- writes it; a run's tokens and cost are the sum of its rows.

-- One per site and attempt (site_id NULL: the test request analyze() sends to
-- tell a bad page from a refused account). sending: left, or about to; done: a
-- reply came, billed as it says; unbilled: Anthropic refused every try;
-- unknown: it may have been billed and there is no answer.
CREATE TABLE app.paid_calls (
    owner_id      uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id            bigint GENERATED ALWAYS AS IDENTITY,
    run_id        uuid NOT NULL,
    job_id        uuid NOT NULL,
    attempt_id    uuid NOT NULL,
    site_id       bigint,
    state         text NOT NULL DEFAULT 'sending' CHECK (state IN ('sending', 'done', 'unbilled', 'unknown')),
    tries         integer NOT NULL DEFAULT 1 CHECK (tries >= 1),  -- HTTP requests, each may be billed
    input_tokens  bigint NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens bigint NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at   timestamptz,
    PRIMARY KEY (owner_id, id),
    UNIQUE (owner_id, attempt_id, site_id),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE,
    FOREIGN KEY (owner_id, job_id) REFERENCES app.jobs ON DELETE CASCADE,
    FOREIGN KEY (owner_id, attempt_id) REFERENCES app.attempts ON DELETE CASCADE,
    FOREIGN KEY (owner_id, site_id) REFERENCES app.sites ON DELETE CASCADE
);
CREATE INDEX paid_calls_by_run ON app.paid_calls (owner_id, run_id);
CREATE INDEX paid_calls_by_site ON app.paid_calls (owner_id, site_id, id);

ALTER TABLE app.paid_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.paid_calls FORCE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON app.paid_calls FOR ALL TO crawler_app
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
-- The owner too, one person at a time: deactivating closes their calls.
CREATE POLICY owner_ends ON app.paid_calls FOR ALL TO CURRENT_USER
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
CREATE POLICY owner_ends ON app.sites FOR ALL TO CURRENT_USER
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
GRANT SELECT, INSERT, UPDATE ON app.paid_calls TO crawler_app;

CREATE FUNCTION app.unknown_reason() RETURNS text
    LANGUAGE sql IMMUTABLE
    AS $$ SELECT 'Claude may have been charged for this website, but its answer was lost. It is not asked again unless you say so.'::text $$;

-- The attempt is over, or another worker has it: what it was still sending has
-- an unknown outcome, and those sites stop waiting to be analysed. Runs as its
-- caller, so row security keeps it to that person's rows.
CREATE FUNCTION app.lose_calls(p_attempt uuid) RETURNS void
    LANGUAGE sql SET search_path = pg_catalog, app
    AS $$
    WITH lost AS (UPDATE app.paid_calls SET state = 'unknown', finished_at = clock_timestamp()
                  WHERE attempt_id = p_attempt AND state = 'sending' RETURNING site_id)
    UPDATE app.sites SET analyze_status = 'failed', analyze_error = app.unknown_reason(),
                         updated_at = date_trunc('second', now())
    WHERE id IN (SELECT site_id FROM lost) AND analyze_status = 'pending'
    $$;

REVOKE ALL ON FUNCTION app.unknown_reason(), app.lose_calls(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.unknown_reason(), app.lose_calls(uuid) TO crawler_app;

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
    UPDATE app.jobs SET state = 'stopped', phase = NULL, ended_at = now(), error = 'the account was deactivated'
        WHERE owner_id = NEW.id AND state NOT IN ('done', 'stopped', 'failed');
    DELETE FROM app.job_queue WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', coalesce(before, ''), true);
    RETURN NULL;
END $$;
