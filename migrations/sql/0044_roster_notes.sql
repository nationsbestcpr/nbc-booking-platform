-- 0044 (12/30 meeting, tasks mt1230-37/38): a per-student note on the roster, picked from a list. A student with a
-- note the office hasn't resolved is held from certificate processing (left out of the Red Cross list, no
-- late-certificate alert); the rest of the roster still processes. The list is a business setting until Bre's
-- final options arrive.
ALTER TABLE registrations
  ADD COLUMN IF NOT EXISTS roster_note                     text,
  ADD COLUMN IF NOT EXISTS roster_note_detail              text,
  ADD COLUMN IF NOT EXISTS roster_note_at                  timestamptz,
  ADD COLUMN IF NOT EXISTS roster_note_by_user_id          bigint REFERENCES user_accounts (id),
  ADD COLUMN IF NOT EXISTS roster_note_resolved_at         timestamptz,
  ADD COLUMN IF NOT EXISTS roster_note_resolved_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE registrations DROP CONSTRAINT IF EXISTS registrations_roster_note_shape;
ALTER TABLE registrations ADD CONSTRAINT registrations_roster_note_shape CHECK (
  (roster_note IS NULL OR length(trim(roster_note)) BETWEEN 1 AND 200)
  AND (roster_note_detail IS NULL OR (roster_note IS NOT NULL AND length(roster_note_detail) <= 1000))
  AND ((roster_note IS NULL) = (roster_note_at IS NULL))
  AND ((roster_note_resolved_at IS NULL) = (roster_note_resolved_by_user_id IS NULL))
  AND (roster_note_resolved_at IS NULL OR roster_note IS NOT NULL));
CREATE INDEX IF NOT EXISTS registrations_roster_note_held_idx ON registrations (session_id)
  WHERE roster_note IS NOT NULL AND roster_note_resolved_at IS NULL;
COMMENT ON COLUMN registrations.roster_note IS 'The note an instructor picked on the roster (from app_settings roster_note_options); held from certificate processing until roster_note_resolved_at (0044).';

INSERT INTO app_settings (key, value, description) VALUES
  ('roster_note_options',
   '["Left early: count as a no show", "Stayed and wants Pediatric added", "Left early: wants Adult only", "Other (explain in the details)"]',
   'Roster: the notes an instructor can pick for a student, one per line. A student with a note is held from certificate processing until the office resolves it. Starter list from the 12/30 meeting examples; Bre''s final list replaces it.')
ON CONFLICT (key) DO NOTHING;

ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released',
  'class_change_low_moves', 'roster_note'));
INSERT INTO alert_routes (kind, group_code, urgent, email) VALUES ('roster_note', 'class_processing', false, true)
ON CONFLICT (kind) DO NOTHING;
