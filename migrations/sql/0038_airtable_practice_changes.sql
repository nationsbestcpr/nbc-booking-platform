-- 0038: pretend Airtable edits for the test site (Christopher, 12/29). A tester cancels a class or moves it to a new
-- date, time or place from Test data; every Airtable sync on the test site reads the real row and then applies this
-- on top, so the engine reacts exactly as to a real Airtable edit while the real base is never touched.

CREATE TABLE airtable_practice_changes (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  airtable_record_id   text NOT NULL UNIQUE,
  session_id           bigint NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
  fields               jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'object'),
  made_by_user_id      bigint REFERENCES user_accounts (id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX airtable_practice_changes_session ON airtable_practice_changes (session_id);
COMMENT ON TABLE airtable_practice_changes IS
  'Test site only: a pretend Airtable edit of a Class Schedule row (fields by the sync''s own names: status, date, start_time, location), applied on top of the real row by every sync. Never used on the live site.';
