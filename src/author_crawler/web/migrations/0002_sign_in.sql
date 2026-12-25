-- Signing in: at most three people, their sessions, and where each one's Claude
-- key is kept (never the key itself). See docs/WEB.md.

-- Which of the three secrets, claude-key-1..3, is this person's. NULL: none.
ALTER TABLE app.users ADD COLUMN key_slot smallint UNIQUE CHECK (key_slot BETWEEN 1 AND 3);


-- ── Sessions ──────────────────────────────────────────────────────────────────

-- Only the hash of the cookie's token. Not forced, and nothing granted: the web
-- side reaches it only through the functions below, which run as the owner.
CREATE TABLE app.sessions (
    token_hash   text PRIMARY KEY CHECK (token_hash <> ''),
    owner_id     uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL
);
CREATE INDEX sessions_by_owner ON app.sessions (owner_id);
ALTER TABLE app.sessions ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON app.sessions FOR ALL TO crawler_app
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());


-- ── Keys ──────────────────────────────────────────────────────────────────────

-- version is a Secret Manager version number; the check keeps a key out of it.
CREATE TABLE app.key_refs (
    owner_id uuid PRIMARY KEY REFERENCES app.users ON DELETE CASCADE,
    version  text NOT NULL CHECK (version ~ '^[0-9]{1,18}$'),
    state    text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'rejected')),
    set_at   timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE app.key_refs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.key_refs FORCE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON app.key_refs FOR ALL TO crawler_app
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
-- The owner too is held to one person at a time; the trigger below needs this.
CREATE POLICY owner_clears ON app.key_refs FOR ALL TO CURRENT_USER
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
GRANT SELECT, INSERT, UPDATE, DELETE ON app.key_refs TO crawler_app;


-- ── Three people ──────────────────────────────────────────────────────────────

-- The lock makes two adds take turns, so both can't see room for one.
CREATE FUNCTION app.limit_active_users() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
BEGIN
    IF NOT NEW.active THEN
        NEW.key_slot := NULL;  -- free for the next person
        RETURN NEW;
    END IF;
    -- Only someone becoming active is counted: a sign-in's update takes no lock.
    IF TG_OP = 'UPDATE' THEN
        IF OLD.active THEN
            RETURN NEW;
        END IF;
    END IF;
    PERFORM pg_advisory_xact_lock(781202);
    IF (SELECT count(*) FROM app.users WHERE active AND id <> NEW.id) >= 3 THEN
        RAISE EXCEPTION 'at most three people can be active' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER limit_active_users BEFORE INSERT OR UPDATE ON app.users
    FOR EACH ROW EXECUTE FUNCTION app.limit_active_users();

-- Deactivated: signed out, and the reference to their key forgotten, since the
-- slot may go to someone else.
CREATE FUNCTION app.end_access() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, app AS $$
DECLARE
    before text := current_setting('app.user_id', true);
BEGIN
    DELETE FROM app.sessions WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', NEW.id::text, true);
    DELETE FROM app.key_refs WHERE owner_id = NEW.id;
    PERFORM set_config('app.user_id', coalesce(before, ''), true);
    RETURN NULL;
END $$;
CREATE TRIGGER end_access AFTER UPDATE OF active ON app.users
    FOR EACH ROW WHEN (NOT NEW.active) EXECUTE FUNCTION app.end_access();


-- ── What the web side may do without knowing who is asking ────────────────────

-- The person's id and a new session, or NULL. An address binds to the first
-- Google account that signs in with it; after that only that account will do.
CREATE FUNCTION app.sign_in(p_sub text, p_email text, p_name text, p_token_hash text,
                            p_lifetime interval) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
DECLARE
    person uuid;
BEGIN
    IF coalesce(p_sub, '') = '' THEN
        RETURN NULL;
    END IF;
    DELETE FROM app.sessions
        WHERE expires_at <= now() OR last_seen_at <= now() - interval '7 days';
    SELECT id INTO person FROM app.users WHERE google_sub = p_sub AND active FOR UPDATE;
    IF person IS NULL AND NOT EXISTS (SELECT 1 FROM app.users WHERE google_sub = p_sub) THEN
        UPDATE app.users SET google_sub = p_sub
            WHERE email = lower(p_email) AND active AND google_sub IS NULL
            RETURNING id INTO person;
    END IF;
    IF person IS NULL THEN
        RETURN NULL;
    END IF;
    UPDATE app.users SET last_login_at = now(), name = coalesce(name, nullif(p_name, ''))
        WHERE id = person;
    INSERT INTO app.sessions (token_hash, owner_id, expires_at)
        VALUES (p_token_hash, person, now() + p_lifetime);
    RETURN person;
END $$;

-- Who a session belongs to. Unused for 7 days counts as expired; last_seen_at is
-- written at most every 5 minutes.
CREATE FUNCTION app.session_user(p_token_hash text)
    RETURNS TABLE (id uuid, email text, name text, key_slot smallint)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
BEGIN
    UPDATE app.sessions s SET last_seen_at = now()
        WHERE s.token_hash = p_token_hash AND s.expires_at > now()
          AND s.last_seen_at > now() - interval '7 days'
          AND s.last_seen_at <= now() - interval '5 minutes';
    RETURN QUERY
        SELECT u.id, u.email, u.name, u.key_slot
        FROM app.sessions s JOIN app.users u ON u.id = s.owner_id
        WHERE s.token_hash = p_token_hash AND s.expires_at > now()
          AND s.last_seen_at > now() - interval '7 days' AND u.active;
END $$;

CREATE FUNCTION app.end_session(p_token_hash text) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ DELETE FROM app.sessions WHERE token_hash = p_token_hash $$;

CREATE FUNCTION app.end_my_sessions() RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ DELETE FROM app.sessions WHERE owner_id = app.current_user_id() $$;

REVOKE ALL ON FUNCTION app.limit_active_users(), app.end_access(),
    app.sign_in(text, text, text, text, interval), app.session_user(text),
    app.end_session(text), app.end_my_sessions() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.sign_in(text, text, text, text, interval), app.session_user(text),
    app.end_session(text), app.end_my_sessions() TO crawler_app;
