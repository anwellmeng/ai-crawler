-- The history of a shared award (web/shelf.py): who made a version.
-- Never edit an applied file: add the next number.

-- The name of who made one version, and nothing else of theirs. NULL with nobody
-- signed in, or when that person is gone or has no name.
CREATE FUNCTION app.award_changer(p_award text, p_version integer) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app AS $$
    SELECT u.name FROM app.award_versions v JOIN app.users u ON u.id = v.changed_by
    WHERE v.award_id = p_award AND v.version = p_version AND app.current_user_id() IS NOT NULL
$$;
REVOKE ALL ON FUNCTION app.award_changer(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.award_changer(text, integer) TO crawler_app;
