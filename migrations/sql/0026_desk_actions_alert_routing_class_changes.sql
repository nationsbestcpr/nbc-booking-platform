-- 0026: what the Ops Hub's desks call next (Build checklist, booking engine section, 12/28).
-- Frozen: later edits to db/schema.sql never change what this does.
--
--   * Staff groups (e30, e31, e15): Vendor relations, Customer service, VA manager, Class processing (Ella's alert
--     group inside Customer service, not a fifth role) and Refund approvers. Members are staff accounts, set from the
--     Ops Hub's settings page. While Refund approvers has members, only they approve refunds (Celine).
--   * Alert routing (e30): which group gets each kind of team alert, which are urgent (Microsoft Teams) and which
--     are emailed (through GHL). New alert kinds: a roster still open a day after class, an instructor dropping a
--     class after hours, a cancelled class whose location must be told, a helper instructor released at the cutoff.
--   * The time the Ops Hub unassigned an instructor (e10), for the 24-hour pay rule.
--   * Cancelled classes (e5, e6): students and instructors are told once (cancel_notified_at).
--   * Class changes (e7): a class replaced by another; each student accepts (moved) or stays put.
--   * Helper instructors (e9): released at the cutoff when enrollment is too low (co_cancelled_at); a new helper
--     can't be added inside 24 hours of class, and one secured raises the class to the room's maximum.
--   * Settings for the Google review link, the class survey link, Red Cross support's contact, the daily
--     not-confirmed list, the Bring a Friend price, and birth dates at registration (e19).

INSERT INTO app_settings (key, value, description) VALUES
  ('google_review_url', '""',
   'Desk: the Google review link customer service sends a student (blank: the action is off).'),
  ('class_survey_url', '""',
   'Desk: the class survey link, with {booking}, {class}, {first_name}, {last_name}, {email}, {course}, {date} filled in (blank: off).'),
  ('red_cross_support', '{"email": "support@redcrosstraining.org", "phone": "1-800-733-2767"}',
   'Student portal: Red Cross Training Support, for certificate name corrections.'),
  ('unconfirmed_list_days', '3',
   'Instructors: the daily not-confirmed list (DialMyCalls) covers classes this many days out.'),
  ('roster_missing_hours', '24',
   'Alerts: a class still not finished (roster open) this many hours after it ends goes to Class processing.'),
  ('business_hours', '{"start": "08:00", "end": "17:00", "days": [1, 2, 3, 4, 5]}',
   'Alerts: an instructor dropping a class outside these hours (class''s time zone; 1 = Monday) goes to Class processing.'),
  ('co_instructor_cutoff_hours', '36',
   'Helper instructors: hours before class when a helper slot is released if enrollment is below the course''s minimum.'),
  ('co_instructor_min_enrollment', '{"BLS": 9, "FA_CPR_AED": 12}',
   'Helper instructors: students needed (by course code) to keep a helper instructor at the cutoff.'),
  ('co_instructor_no_add_hours', '24',
   'Helper instructors: no helper instructor is added inside this many hours of class.'),
  ('bring_a_friend_price_cents', 'null',
   'Bring a Friend: the friend''s seat price in cents (blank: the discount below is used instead).'),
  ('require_birth_date', 'false',
   'Booking: ask each student''s birth date at registration (under-18 shows on the roster).')
ON CONFLICT (key) DO NOTHING;

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('alerts.settings', 'Oversight', 'Choose who gets each team alert, and who is in each staff group', false),
  ('class.change',    'Classes',   'Replace a class with another (students accept the new one)', false);
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'class.change');

-- Staff groups.
CREATE TABLE staff_groups (
  code         text PRIMARY KEY CHECK (code ~ '^[a-z_]+$'),
  name         text NOT NULL CHECK (length(trim(name)) > 0),
  description  text,
  sort_order   integer NOT NULL DEFAULT 0
);
COMMENT ON TABLE staff_groups IS '[REF] Groups of staff that alerts go to and refund approvers (0026). Not roles: a member keeps their one role.';
INSERT INTO staff_groups (code, name, description, sort_order) VALUES
  ('vendor_relations', 'Vendor relations', 'Instructor confirmations, drops and coverage (Kim).', 1),
  ('customer_service', 'Customer service', 'Payments, waiting lists and student questions.', 2),
  ('va_manager', 'VA manager', 'Oversight of the virtual assistants (Celine).', 3),
  ('class_processing', 'Class processing', 'Rosters, certificates, IT prerequisites, after-hours drops (Ella).', 4),
  ('refund_approvers', 'Refund approvers', 'While anyone is listed, only they approve refunds (Celine).', 5);

CREATE TABLE staff_group_members (
  group_code        text NOT NULL REFERENCES staff_groups (code),
  user_account_id   bigint NOT NULL REFERENCES user_accounts (id),
  added_by_user_id  bigint REFERENCES user_accounts (id),
  added_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (group_code, user_account_id)
);
COMMENT ON TABLE staff_group_members IS '[OWNED] Who is in each staff group (0026), set from the Ops Hub''s settings page.';

-- Which group gets each kind of alert, and how.
CREATE TABLE alert_routes (
  kind                text PRIMARY KEY,
  group_code          text NOT NULL REFERENCES staff_groups (code),
  urgent              boolean NOT NULL DEFAULT false,     -- also posted to Microsoft Teams
  email               boolean NOT NULL DEFAULT true,      -- each member emailed (through GHL)
  updated_by_user_id  bigint REFERENCES user_accounts (id),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER alert_routes_set_updated_at BEFORE UPDATE ON alert_routes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE alert_routes IS '[OWNED] Who gets each kind of team alert, and whether it is urgent (Teams) or emailed (0026).';
INSERT INTO alert_routes (kind, group_code, urgent, email) VALUES
  ('instructor_unconfirmed', 'vendor_relations', true, true),
  ('instructor_cant_teach', 'vendor_relations', true, true),
  ('paid_without_seat', 'customer_service', false, true),
  ('certificate_late', 'class_processing', false, true),
  ('waitlist_skipped', 'customer_service', false, true),
  ('roster_missing', 'class_processing', false, true),
  ('instructor_drop_after_hours', 'class_processing', true, true),
  ('class_cancelled_location', 'customer_service', false, true),
  ('co_instructor_released', 'vendor_relations', false, true);

ALTER TABLE team_alerts DROP CONSTRAINT team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released'));
ALTER TABLE team_alerts DROP CONSTRAINT team_alerts_desk_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_desk_check CHECK (desk IN (
  'vendor_relations', 'customer_service', 'va_manager', 'class_processing'));

-- While Refund approvers has members, only they approve a refund that needs approval.
CREATE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER refunds_approver_group BEFORE INSERT OR UPDATE OF approved_by_user_id ON refunds
  FOR EACH ROW WHEN (NEW.requires_manager_approval)
  EXECUTE FUNCTION trg_refund_approver_group();

-- When the Ops Hub unassigned an instructor (its action time), for the 24-hour pay rule.
ALTER TABLE assignments
  ADD COLUMN unassign_reported_at          timestamptz,
  ADD COLUMN unassign_reported_by_user_id  bigint REFERENCES user_accounts (id);

-- Cancelled classes and helper instructors.
ALTER TABLE sessions
  ADD COLUMN cancel_notified_at  timestamptz,
  ADD COLUMN co_cancelled_at     timestamptz;

-- A helper instructor is never added inside co_instructor_no_add_hours of class (an Airtable sync is left alone),
-- and one secured opens the class up to the room's maximum.
CREATE FUNCTION trg_co_instructor_timing() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  v_starts timestamptz;
  v_hours  integer;
BEGIN
  IF NEW.source = 'airtable' THEN
    RETURN NEW;
  END IF;
  SELECT starts_at INTO v_starts FROM sessions WHERE id = NEW.session_id;
  SELECT coalesce((value #>> '{}')::integer, 24) INTO v_hours FROM app_settings WHERE key = 'co_instructor_no_add_hours';
  IF v_starts < now() + make_interval(hours => coalesce(v_hours, 24)) THEN
    RAISE EXCEPTION 'No helper instructor can be added within % hours of class.', coalesce(v_hours, 24)
      USING ERRCODE = 'check_violation', HINT = 'nbc_co_too_late';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_co_timing BEFORE INSERT ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_timing();

CREATE FUNCTION trg_co_instructor_opens_room() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE sessions SET capacity = room_max_student_count, capacity_basis = 'co_instructor', co_cancelled_at = NULL
   WHERE id = NEW.session_id AND location_type = 'co_instructor' AND status = 'scheduled'
     AND (capacity_basis <> 'co_instructor' OR capacity < room_max_student_count);
  RETURN NULL;
END $$;
CREATE TRIGGER assignments_co_opens_room AFTER INSERT OR UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_opens_room();

-- A helper instructor leaving (released, removed) takes the extra seats away again, never below the seats taken.
CREATE FUNCTION trg_co_instructor_leaves() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM assignments WHERE session_id = NEW.session_id AND role = 'co' AND status = 'assigned') THEN
    RETURN NULL;
  END IF;
  UPDATE sessions s
     SET capacity = LEAST(s.room_max_student_count,
                          GREATEST(s.one_instructor_max, a.sold_seats + a.held_seats + a.external_seats)),
         capacity_basis = CASE WHEN GREATEST(s.one_instructor_max, a.sold_seats + a.held_seats + a.external_seats)
                                    <= s.one_instructor_max THEN 'one_instructor' ELSE s.capacity_basis END
    FROM session_availability a
   WHERE s.id = NEW.session_id AND a.session_id = s.id AND s.capacity_basis = 'co_instructor' AND s.status = 'scheduled';
  RETURN NULL;
END $$;
CREATE TRIGGER assignments_co_leaves AFTER UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND OLD.status = 'assigned' AND NEW.status <> 'assigned')
  EXECUTE FUNCTION trg_co_instructor_leaves();

-- Class changes: a class replaced by another (date, time or place), and each student's answer.
ALTER TABLE action_tokens DROP CONSTRAINT action_tokens_purpose_check;
ALTER TABLE action_tokens ADD CONSTRAINT action_tokens_purpose_check CHECK (purpose IN (
  'sign_in_link', 'waitlist_offer', 'rebook_choice', 'phone_checkout', 'account_invite', 'class_change'));

CREATE TABLE class_changes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  from_session_id     bigint NOT NULL REFERENCES sessions (id),
  to_session_id       bigint NOT NULL REFERENCES sessions (id),
  what_changed        text NOT NULL CHECK (what_changed IN ('date', 'time', 'location', 'several')),
  note                text,
  created_by_user_id  bigint REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (from_session_id <> to_session_id),
  UNIQUE (from_session_id, to_session_id)
);
COMMENT ON TABLE class_changes IS '[OWNED] A class replaced by another (new date, time or place), with the Airtable records of both through their sessions (0026).';

CREATE TABLE class_change_seats (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  class_change_id   bigint NOT NULL REFERENCES class_changes (id),
  registration_id   bigint NOT NULL REFERENCES registrations (id),
  status            text NOT NULL DEFAULT 'waiting'
                      CHECK (status IN ('waiting', 'accepted', 'declined', 'moved_by_staff', 'closed')),
  responded_at      timestamptz,
  transfer_id       bigint REFERENCES registration_transfers (id),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (class_change_id, registration_id),
  CHECK (status <> 'accepted' OR transfer_id IS NOT NULL)
);
CREATE INDEX class_change_seats_registration_idx ON class_change_seats (registration_id);
COMMENT ON TABLE class_change_seats IS '[OWNED] Each student''s answer to a class change: waiting, accepted (moved), declined, or moved by staff (0026).';

CREATE TRIGGER class_change_seats_set_updated_at BEFORE UPDATE ON class_change_seats
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Birth dates at registration (e19).
ALTER TABLE registrations ADD COLUMN attendee_birth_date date
  CHECK (attendee_birth_date IS NULL OR attendee_birth_date BETWEEN DATE '1900-01-01' AND DATE '2100-01-01');
