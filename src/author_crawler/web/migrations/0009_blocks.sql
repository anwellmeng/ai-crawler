-- The do-not-email list all the people share (web/blocks.py).
-- Never edit an applied file: add the next number.

-- An entry is an address, or "@domain" (which covers its subdomains), lower case.
CREATE TABLE app.blocks (
    entry    text PRIMARY KEY CHECK (char_length(entry) BETWEEN 3 AND 320 AND entry = lower(entry)
                                     AND entry ~ '^[^@]*@[^@]*$' AND entry !~ '[[:space:][:cntrl:]]'),
    added_by uuid REFERENCES app.users ON DELETE SET NULL,
    added_at timestamptz NOT NULL DEFAULT now()
);

-- One row for each press that changed something; none is changed or deleted.
CREATE TABLE app.block_changes (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    change     text NOT NULL CHECK (change IN ('added', 'removed')),
    entries    text[] NOT NULL CHECK (cardinality(entries) > 0),
    changed_by uuid REFERENCES app.users ON DELETE SET NULL,
    changed_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE app.blocks ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.blocks FORCE ROW LEVEL SECURITY;
ALTER TABLE app.block_changes ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.block_changes FORCE ROW LEVEL SECURITY;
CREATE POLICY signed_in ON app.blocks FOR SELECT TO crawler_app
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY signed_in ON app.block_changes FOR SELECT TO crawler_app
    USING (app.current_user_id() IS NOT NULL);
-- For change_blocks and block_names, which run as the owner.
CREATE POLICY owner_reads ON app.blocks FOR SELECT TO CURRENT_USER
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY owner_adds ON app.blocks FOR INSERT TO CURRENT_USER
    WITH CHECK (added_by = app.current_user_id());
CREATE POLICY owner_removes ON app.blocks FOR DELETE TO CURRENT_USER
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY owner_reads ON app.block_changes FOR SELECT TO CURRENT_USER
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY owner_adds ON app.block_changes FOR INSERT TO CURRENT_USER
    WITH CHECK (changed_by = app.current_user_id());
GRANT SELECT ON app.blocks, app.block_changes TO crawler_app;

-- The only way to write. Adds what is new and removes what is there, records
-- exactly those, and returns them.
CREATE FUNCTION app.change_blocks(p_add text[], p_remove text[]) RETURNS TABLE (added text[], removed text[])
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
BEGIN
    IF app.current_user_id() IS NULL THEN
        RAISE EXCEPTION 'nobody is signed in' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF p_add && p_remove THEN
        RAISE EXCEPTION 'an entry is both added and removed' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- One change at a time. Exports take this lock too, so that none is written
    -- while the list is changing.
    PERFORM pg_advisory_xact_lock(781204);

    WITH gone AS (DELETE FROM app.blocks WHERE entry = ANY(p_remove) RETURNING entry)
    SELECT coalesce(array_agg(entry ORDER BY entry COLLATE "C"), '{}') INTO removed FROM gone;

    WITH new AS (INSERT INTO app.blocks (entry, added_by)
                 SELECT DISTINCT e, app.current_user_id() FROM unnest(p_add) AS e
                 ON CONFLICT DO NOTHING RETURNING entry)
    SELECT coalesce(array_agg(entry ORDER BY entry COLLATE "C"), '{}') INTO added FROM new;

    IF cardinality(added) > 0 AND (SELECT count(*) FROM app.blocks) > 50000 THEN
        RAISE EXCEPTION 'the do-not-email list is full' USING ERRCODE = 'AC001';
    END IF;

    INSERT INTO app.block_changes (change, entries, changed_by)
        SELECT c.change, c.entries, app.current_user_id()
        FROM (VALUES ('added', added), ('removed', removed)) AS c (change, entries)
        WHERE cardinality(c.entries) > 0;
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION app.change_blocks(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.change_blocks(text[], text[]) TO crawler_app;

-- The names of the people who appear in either table, and nothing else of
-- theirs. Nobody with nobody signed in.
CREATE FUNCTION app.block_names() RETURNS TABLE (id uuid, name text)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, app AS $$
    SELECT u.id, u.name FROM app.users u
    WHERE app.current_user_id() IS NOT NULL
      AND (u.id IN (SELECT b.added_by FROM app.blocks b)
           OR u.id IN (SELECT c.changed_by FROM app.block_changes c))
$$;
REVOKE ALL ON FUNCTION app.block_names() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.block_names() TO crawler_app;
