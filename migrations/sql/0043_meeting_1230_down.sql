DELETE FROM team_alerts WHERE kind = 'class_change_low_moves';
DELETE FROM alert_routes WHERE kind = 'class_change_low_moves';
DELETE FROM app_settings WHERE key = 'class_change_min_students';
ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released'));
UPDATE booking_questions SET label = 'Text me about my class: updates, reminders, cancellations and renewal notices'
 WHERE label = 'I agree to receive texts about my class.';
DELETE FROM app_settings WHERE key IN ('business_booking_max_seats_bls', 'instructor_renewal_promo_code');
UPDATE app_settings SET value = '24',
       description = 'A business can book up to this many seats online. Bigger groups are priced by the team (the page says to contact us).'
 WHERE key = 'business_booking_max_seats';
ALTER TABLE user_accounts DROP CONSTRAINT IF EXISTS user_accounts_birth_both,
  DROP COLUMN IF EXISTS birth_month, DROP COLUMN IF EXISTS birth_year;
