-- The daily clean-up (web/cleanup.py): the two things it needs with nobody set.
-- Never edit an applied file: add the next number.

-- Every person's id, deactivated ones too: their rows age like anyone's. Ids only.
CREATE FUNCTION app.people_ids() RETURNS SETOF uuid
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app
    AS $$ SELECT id FROM app.users $$;

-- The sessions that app.session_user no longer accepts (the same two limits as
-- there and in app.sign_in), and how many they were.
CREATE FUNCTION app.drop_old_sessions() RETURNS bigint
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
    WITH gone AS (DELETE FROM app.sessions
                  WHERE expires_at <= now() OR last_seen_at <= now() - interval '7 days'
                  RETURNING 1)
    SELECT count(*) FROM gone
$$;

REVOKE ALL ON FUNCTION app.people_ids(), app.drop_old_sessions() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.people_ids(), app.drop_old_sessions() TO crawler_app;
