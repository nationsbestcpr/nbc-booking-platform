-- 0025: team alerts, instructor confirm reminders, Airtable write-back of approved changes, manager reports,
-- the student community link, and Enrollware's history (12/7, 12/16 decisions).
-- Frozen: later edits to db/schema.sql never change what this does.
--
--   * Team alerts (b-chris-alerts): what a desk must act on (an instructor still unconfirmed 36 hours out, a
--     "can't teach" notice, a payment with no seat left, a late certificate, a waiting-list place skipped). The
--     engine raises each once (dedupe_key); the Ops Hub shows them on each desk and marks them handled.
--   * Confirm reminders (p-confirm-cadence): an assigned instructor who hasn't confirmed gets a reminder each day
--     from confirm_days_before out; still unconfirmed unconfirmed_alert_hours before class, vendor relations
--     gets a team alert.
--   * Approved availability changes are written to Airtable's Instructors table when the switch is on
--     (airtable_instructor_writeback, off by default: the test and live sites read the same base).
--   * Enrollware's history (b-history-import): every class and registration from Enrollware's exports, past
--     years included, kept as Enrollware had it, for the Ops Hub's customer history and the cross-check of
--     class dates and instructors. Optional name maps (Bre's course and location mapping files) match
--     Enrollware's names to the booking engine's.

INSERT INTO app_settings (key, value, description) VALUES
  ('community_url', '""',
   'Student portal: the address of the NBC community in GHL (blank hides the link).'),
  ('unconfirmed_alert_hours', '36',
   'Instructors: alert vendor relations when an assigned instructor hasn''t confirmed this many hours before class.'),
  ('confirm_reminder_hours', '20',
   'Instructors: hours between confirm reminders to an instructor who hasn''t confirmed a class.'),
  ('airtable_instructor_writeback', 'false',
   'Instructors: write availability changes to Airtable''s Instructors table when the team approves them.')
ON CONFLICT (key) DO NOTHING;

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('alerts.view',    'Oversight', 'See team alerts and mark them handled', false),
  ('reports.view',   'Oversight', 'See manager reports (bookings, money, classes)', false),
  ('history.view',   'Bookings',  'See a student''s Enrollware history', false);
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'alerts.view'), ('customer_service', 'history.view');

-- Confirm reminders on each assignment.
ALTER TABLE assignments
  ADD COLUMN confirm_reminders_sent   integer NOT NULL DEFAULT 0 CHECK (confirm_reminders_sent >= 0),
  ADD COLUMN last_confirm_reminder_at timestamptz;

-- What happened to an approved availability change in Airtable.
ALTER TABLE instructor_requests
  ADD COLUMN airtable_written_at timestamptz,
  ADD COLUMN airtable_problem    text;

-- Team alerts.
CREATE TABLE team_alerts (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  kind                text NOT NULL CHECK (kind IN ('instructor_unconfirmed', 'instructor_cant_teach',
                                                    'paid_without_seat', 'certificate_late', 'waitlist_skipped')),
  desk                text NOT NULL CHECK (desk IN ('vendor_relations', 'customer_service', 'va_manager')),
  title               text NOT NULL CHECK (length(trim(title)) > 0),
  detail              text,
  metro_id            bigint REFERENCES metros (id),
  session_id          bigint REFERENCES sessions (id),
  registration_id     bigint REFERENCES registrations (id),
  link_path           text,
  dedupe_key          text NOT NULL UNIQUE,
  created_at          timestamptz NOT NULL DEFAULT now(),
  handled_at          timestamptz,
  handled_by_user_id  bigint REFERENCES user_accounts (id),
  handled_note        text,
  CHECK ((handled_at IS NULL) = (handled_by_user_id IS NULL))
);
CREATE INDEX team_alerts_open_idx ON team_alerts (desk, created_at) WHERE handled_at IS NULL;
COMMENT ON TABLE team_alerts IS '[OWNED] Something a desk must act on, raised once by the engine (dedupe_key); the Ops Hub shows it on the desk and marks it handled (0025).';

-- Enrollware's history.
CREATE TABLE enrollware_name_maps (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind           text NOT NULL CHECK (kind IN ('course', 'location')),
  enrollware_name text NOT NULL CHECK (length(trim(enrollware_name)) > 0),
  maps_to        text NOT NULL CHECK (length(trim(maps_to)) > 0),
  loaded_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  loaded_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, enrollware_name)
);
COMMENT ON TABLE enrollware_name_maps IS 'Enrollware course and location names and what they are called here (Bre''s mapping files), used by the Enrollware imports (0025).';

CREATE TABLE enrollware_history_imports (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  file_name           text NOT NULL,
  rows_total          integer NOT NULL CHECK (rows_total >= 0),
  summary             jsonb NOT NULL DEFAULT '{}',
  imported_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE enrollware_history_imports IS 'Each Enrollware export loaded as history, and what came of it (0025).';

CREATE TABLE enrollware_history_classes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  enrollware_class_ref text NOT NULL UNIQUE,
  course_name         text NOT NULL,
  course_family_code  text,
  location_name       text NOT NULL,
  site_id             bigint REFERENCES sites (id),
  starts_local        timestamp NOT NULL,
  instructor_names    text,
  session_id          bigint REFERENCES sessions (id),
  first_import_id     bigint NOT NULL REFERENCES enrollware_history_imports (id),
  updated_import_id   bigint NOT NULL REFERENCES enrollware_history_imports (id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX enrollware_history_classes_when_idx ON enrollware_history_classes (starts_local);
COMMENT ON TABLE enrollware_history_classes IS '[COPY] A class as Enrollware had it (0025): kept for history and the cross-check; session_id is the matching class here when there is one. Enrollware is retired, so nothing changes it but a newer export.';

CREATE TABLE enrollware_history_seats (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  class_id            bigint NOT NULL REFERENCES enrollware_history_classes (id) ON DELETE CASCADE,
  row_key             text NOT NULL UNIQUE,
  first_name          text NOT NULL,
  last_name           text NOT NULL,
  email               citext,
  phone_e164          text,
  enrollware_status   text NOT NULL,
  status_group        text NOT NULL CHECK (status_group IN ('completed', 'no_show', 'cancelled', 'booked',
                                                            'waitlisted', 'other')),
  price_cents         integer NOT NULL DEFAULT 0,
  total_cents         integer NOT NULL DEFAULT 0,
  balance_due_cents   integer NOT NULL DEFAULT 0,
  registered_at       timestamp,
  promo_code          text,
  options             text,
  comments            text,
  person_id           bigint REFERENCES people (id),
  first_import_id     bigint NOT NULL REFERENCES enrollware_history_imports (id),
  updated_import_id   bigint NOT NULL REFERENCES enrollware_history_imports (id)
);
CREATE INDEX enrollware_history_seats_email_idx ON enrollware_history_seats (email);
CREATE INDEX enrollware_history_seats_class_idx ON enrollware_history_seats (class_id);
COMMENT ON TABLE enrollware_history_seats IS '[COPY] A student''s registration as Enrollware had it (0025), with its Enrollware status. The customer history the Ops Hub shows; never a seat here.';
