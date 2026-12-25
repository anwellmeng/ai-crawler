-- A list that was read and not yet started. The file itself is never kept: only
-- what ingest.read_list made of it, until the search is started. The row then
-- stays, without the list, so that starting it again gives the same search.
-- Never edit an applied file: add the next number.

CREATE TABLE app.reviews (
    owner_id   uuid NOT NULL REFERENCES app.users ON DELETE CASCADE,
    id         uuid NOT NULL DEFAULT gen_random_uuid(),
    file_name  text NOT NULL,
    plan       jsonb,
    total      integer NOT NULL CHECK (total > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at timestamptz,
    run_id     uuid,
    PRIMARY KEY (owner_id, id),
    CHECK ((run_id IS NULL) = (plan IS NOT NULL)),
    CHECK ((run_id IS NULL) = (started_at IS NULL)),
    FOREIGN KEY (owner_id, run_id) REFERENCES app.runs ON DELETE CASCADE
);

ALTER TABLE app.reviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.reviews FORCE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON app.reviews FOR ALL TO crawler_app
    USING (owner_id = app.current_user_id()) WITH CHECK (owner_id = app.current_user_id());
GRANT SELECT, INSERT, UPDATE, DELETE ON app.reviews TO crawler_app;
