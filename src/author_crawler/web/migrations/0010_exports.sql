-- Saved mailing lists and what they held (web/exports.py).
-- Never edit an applied file: add the next number.

-- A preview that has not been confirmed, or was: used once.
CREATE TABLE app.export_previews (
    owner_id    uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id          uuid NOT NULL DEFAULT gen_random_uuid(),
    run_id      uuid NOT NULL,
    wanted      text[] NOT NULL,   -- the selection as sent
    addresses   text[] NOT NULL,   -- the chosen recipients, lower case, sorted
    summary     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    used_at     timestamptz,
    export_id   uuid,              -- the export it made
    replaced_by uuid,              -- the preview that took its place
    PRIMARY KEY (owner_id, id),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE
);

-- No key to runs: what was exported stays exported.
CREATE TABLE app.exports (
    owner_id     uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id           uuid NOT NULL DEFAULT gen_random_uuid(),
    run_id       uuid NOT NULL,
    preview_id   uuid NOT NULL,
    file_name    text NOT NULL,
    written      integer NOT NULL CHECK (written >= 0),
    text         text,             -- NULL once withdrawn or expired
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL DEFAULT now() + interval '7 days',
    withdrawn_at timestamptz,
    PRIMARY KEY (owner_id, id)
);

CREATE TABLE app.export_recipients (
    owner_id  uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    export_id uuid NOT NULL,
    address   text NOT NULL CHECK (address <> '' AND address = lower(address)),
    type      text NOT NULL,
    site_url  text NOT NULL,
    PRIMARY KEY (owner_id, export_id, address),
    FOREIGN KEY (owner_id, export_id) REFERENCES app.exports ON DELETE CASCADE
);
CREATE INDEX export_recipients_by_address ON app.export_recipients (owner_id, address);

DO $$
DECLARE
    private_table text;
BEGIN
    FOREACH private_table IN ARRAY ARRAY['export_previews', 'exports', 'export_recipients']
    LOOP
        EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', private_table);
        EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', private_table);
        EXECUTE format('CREATE POLICY own_rows ON app.%I FOR ALL TO crawler_app '
                       'USING (owner_id = app.current_user_id()) '
                       'WITH CHECK (owner_id = app.current_user_id())', private_table);
    END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE, DELETE ON app.export_previews TO crawler_app;
GRANT SELECT, INSERT, UPDATE ON app.exports TO crawler_app;
GRANT SELECT, INSERT ON app.export_recipients TO crawler_app;

-- A keyed fingerprint of each address anybody has exported, and nothing else: no
-- person, date or search. The app can't read the table, only ask about
-- fingerprints it can make.
CREATE TABLE app.export_digests (
    digest bytea PRIMARY KEY CHECK (octet_length(digest) = 32)
);
ALTER TABLE app.export_digests ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.export_digests FORCE ROW LEVEL SECURITY;
-- For the two functions, which run as the owner.
CREATE POLICY owner_reads ON app.export_digests FOR SELECT TO CURRENT_USER
    USING (app.current_user_id() IS NOT NULL);
CREATE POLICY owner_adds ON app.export_digests FOR INSERT TO CURRENT_USER
    WITH CHECK (app.current_user_id() IS NOT NULL);

CREATE FUNCTION app.known_digests(p bytea[]) RETURNS SETOF bytea
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, app AS $$
BEGIN
    IF app.current_user_id() IS NULL THEN
        RAISE EXCEPTION 'nobody is signed in' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF cardinality(p) > 50000 THEN
        RAISE EXCEPTION 'too many fingerprints at once' USING ERRCODE = 'program_limit_exceeded';
    END IF;
    RETURN QUERY SELECT d.digest FROM app.export_digests d WHERE d.digest = ANY(p);
END $$;
REVOKE ALL ON FUNCTION app.known_digests(bytea[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.known_digests(bytea[]) TO crawler_app;

CREATE FUNCTION app.add_digests(p bytea[]) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, app AS $$
BEGIN
    IF app.current_user_id() IS NULL THEN
        RAISE EXCEPTION 'nobody is signed in' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF cardinality(p) > 50000 THEN
        RAISE EXCEPTION 'too many fingerprints at once' USING ERRCODE = 'program_limit_exceeded';
    END IF;
    INSERT INTO app.export_digests (digest) SELECT DISTINCT d FROM unnest(p) AS d ON CONFLICT DO NOTHING;
END $$;
REVOKE ALL ON FUNCTION app.add_digests(bytea[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.add_digests(bytea[]) TO crawler_app;
