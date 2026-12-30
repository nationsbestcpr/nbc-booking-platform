-- 0043: the 12/30 2:30 PM meeting (Bre, Jennifer, Celine, Christopher).
-- 1. Birth month and year, once, on the account (mt1230-03): asked when the account is set up (sign-up, choosing the
--    password for an account made at booking, a friend's or an employee's first sign-in), never on a registration
--    form. The roster's Under 18 flag reads it (mt1230-04).
-- 2. Business bookings are capped at 9 seats for BLS and 12 for every other course (mt1230-05).
-- 3. The text consent reads "I agree to receive texts about my class." (mt1230-02).
-- 4. The instructor renewal code shown on the instructor dashboard (mt1230-24): Enrollware's NBCVNDR, 40% off for
--    active NBC vendors / 1099 instructors.
-- 5. The ARC First Aid add-ons are offered on BLS only (mt1230-09; Jennifer's add-on chart).
ALTER TABLE user_accounts
  ADD COLUMN birth_year  smallint CONSTRAINT user_accounts_birth_year CHECK (birth_year BETWEEN 1900 AND 2100),
  ADD COLUMN birth_month smallint CONSTRAINT user_accounts_birth_month CHECK (birth_month BETWEEN 1 AND 12),
  ADD CONSTRAINT user_accounts_birth_both CHECK ((birth_year IS NULL) = (birth_month IS NULL));
COMMENT ON COLUMN user_accounts.birth_year IS 'Birth month and year (0043), asked once when the account is set up; drives the roster''s Under 18 flag.';

UPDATE app_settings SET value = '12',
       description = 'A business can book up to this many seats online (9 for BLS: business_booking_max_seats_bls). Bigger groups are priced by the team (the page says to contact us).'
 WHERE key = 'business_booking_max_seats';
INSERT INTO app_settings (key, value, description) VALUES
  ('business_booking_max_seats_bls', '9', 'A business can book up to this many BLS seats online.'),
  ('instructor_renewal_promo_code', '"DC-NBCVNDR"',
   'The promo code shown on the instructor dashboard for renewing their base certification (Enrollware''s NBCVNDR: 40% off for active NBC vendors and 1099 instructors). Empty: not shown.')
ON CONFLICT (key) DO NOTHING;

UPDATE booking_questions SET label = 'I agree to receive texts about my class.', help_text = NULL, updated_at = now()
 WHERE label = 'Text me about my class: updates, reminders, cancellations and renewal notices';

INSERT INTO addon_courses (addon_id, course_family_id)
SELECT a.id, cf.id FROM addons a CROSS JOIN course_families cf
 WHERE a.code IN ('vfa', 'arc-first-aid-blended-add-on') AND cf.code = 'BLS'
ON CONFLICT (addon_id, course_family_id) DO NOTHING;
DELETE FROM addon_courses c USING addons a, course_families cf
 WHERE a.id = c.addon_id AND cf.id = c.course_family_id
   AND a.code IN ('vfa', 'arc-first-aid-blended-add-on') AND cf.code <> 'BLS';

-- 6. A time/date change whose new class gets too few of the old class's students (12/30 meeting, mt1230-29): the
--    team is told to cancel the new class (Airtable owns the schedule, so the engine doesn't cancel it itself).
ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released',
  'class_change_low_moves'));
INSERT INTO alert_routes (kind, group_code, urgent, email) VALUES ('class_change_low_moves', 'customer_service', false, true)
ON CONFLICT (kind) DO NOTHING;
INSERT INTO app_settings (key, value, description) VALUES
  ('class_change_min_students', '3',
   'A class changed to a new date or time: when fewer than this many of its students move to the new class (or the course''s own minimum, if higher), the team is told to cancel the new class.')
ON CONFLICT (key) DO NOTHING;
