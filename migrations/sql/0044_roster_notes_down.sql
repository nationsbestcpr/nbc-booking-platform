DELETE FROM team_alerts WHERE kind = 'roster_note';
DELETE FROM alert_routes WHERE kind = 'roster_note';
ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released',
  'class_change_low_moves'));
DELETE FROM app_settings WHERE key = 'roster_note_options';
DROP INDEX IF EXISTS registrations_roster_note_held_idx;
ALTER TABLE registrations DROP CONSTRAINT IF EXISTS registrations_roster_note_shape;
ALTER TABLE registrations
  DROP COLUMN IF EXISTS roster_note_resolved_by_user_id,
  DROP COLUMN IF EXISTS roster_note_resolved_at,
  DROP COLUMN IF EXISTS roster_note_by_user_id,
  DROP COLUMN IF EXISTS roster_note_at,
  DROP COLUMN IF EXISTS roster_note_detail,
  DROP COLUMN IF EXISTS roster_note;
