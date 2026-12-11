-- 0018: three ways to apply (vendor, vendor + Associate Partner, Associate Partner only), the Associate Partner
-- application as its own track, and the documents applicants download before their onboarding call.
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- Associate Partner applications ------------------------------------------------------------------------------------
-- Its own track, run by the Associate Partner program (not Vendor Relations): application -> call with Gaven ->
-- requirements -> forwarded to the American Red Cross -> Red Cross agreement -> finalized. Sent from the same form as
-- the vendor application (vendor_application_id: the one sent with it), or alone, or later from the account page.
CREATE TABLE associate_applications (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  reference               text NOT NULL UNIQUE CHECK (reference ~ '^AP-[A-Z0-9]{6}$'),   -- shown to the applicant
  status                  text NOT NULL DEFAULT 'applied' CHECK (status IN (
                            'applied',              -- sent; Gaven calls next
                            'call_booked',          -- the call with Gaven is booked
                            'requirements',         -- after the call: the applicant completes the requirements
                            'forwarded',            -- sent to the American Red Cross, who contact the applicant
                            'red_cross_signed',     -- the Red Cross Associate agreement is signed; we finalize
                            'active',               -- an Associate Partner
                            'not_approved',         -- closed: not moving forward
                            'withdrawn')),          -- closed: the applicant withdrew
  vendor_application_id   bigint REFERENCES vendor_applications (id) ON DELETE SET NULL,
  user_account_id         bigint REFERENCES user_accounts (id),
  -- About them (a copy of what they typed: an Associate-only applicant has no vendor application)
  first_name              text NOT NULL CHECK (length(trim(first_name)) > 0),
  last_name               text NOT NULL CHECK (length(trim(last_name)) > 0),
  email                   text NOT NULL CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  phone                   text NOT NULL CHECK (length(regexp_replace(phone, '\D', '', 'g')) >= 10),
  heard_from              text,
  referred_by             text,
  city                    text NOT NULL,
  state_code              text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code             text NOT NULL,
  -- Their instructor certifications (Red Cross: pathway 1; AHA or HSI: the Bridge course first)
  instructor_stage        text NOT NULL CHECK (instructor_stage IN (
                            'not_certified', 'part_time_years', 'newer_part_time', 'full_time')),
  certifying_orgs         text[] NOT NULL DEFAULT '{}' CHECK (certifying_orgs <@ ARRAY['ARC', 'AHA', 'HSI']),
  courses                 text[] NOT NULL DEFAULT '{}',
  red_cross_login_email   text,
  -- Their business
  business_name           text NOT NULL CHECK (length(trim(business_name)) > 0),
  business_website        text,
  business_status         text NOT NULL CHECK (business_status IN ('running', 'starting')),
  yearly_students         text NOT NULL CHECK (yearly_students IN ('under_100', '100_499', '500_1999', '2000_plus')),
  call_times              text[] NOT NULL DEFAULT '{}' CHECK (call_times <@ ARRAY['mornings', 'afternoons', 'evenings']),
  questions               text,                                -- anything they want Gaven to know
  -- How they got here
  video_watched_at        timestamptz,
  attested_at             timestamptz NOT NULL,
  source_page             text,
  client_ip               inet,
  follow_token_hash       bytea,                               -- the one-time sign-in link after sending from a frame
  follow_token_expires_at timestamptz,
  submitted_at            timestamptz NOT NULL DEFAULT now(),
  status_changed_at       timestamptz NOT NULL DEFAULT now(),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT associate_applications_red_cross_login CHECK (
    NOT ('ARC' = ANY (certifying_orgs)) OR red_cross_login_email IS NOT NULL),
  CONSTRAINT associate_applications_follow_token CHECK ((follow_token_hash IS NULL) = (follow_token_expires_at IS NULL))
);
-- One open Associate Partner application per email.
CREATE UNIQUE INDEX associate_applications_one_open ON associate_applications (lower(email))
  WHERE status NOT IN ('not_approved', 'withdrawn');
CREATE UNIQUE INDEX associate_applications_follow_token_key ON associate_applications (follow_token_hash)
  WHERE follow_token_hash IS NOT NULL;
CREATE INDEX associate_applications_account_idx ON associate_applications (user_account_id)
  WHERE user_account_id IS NOT NULL;
CREATE INDEX associate_applications_vendor_idx ON associate_applications (vendor_application_id)
  WHERE vendor_application_id IS NOT NULL;
CREATE TRIGGER associate_applications_set_updated_at BEFORE UPDATE ON associate_applications
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE FUNCTION trg_associate_application_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    NEW.status_changed_at := now();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER associate_applications_status BEFORE UPDATE OF status ON associate_applications
  FOR EACH ROW EXECUTE FUNCTION trg_associate_application_status();

-- Every status change (staff ones with a note) and note.
CREATE TABLE associate_application_events (
  id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  associate_application_id  bigint NOT NULL REFERENCES associate_applications (id) ON DELETE CASCADE,
  kind                      text NOT NULL CHECK (kind IN ('submitted', 'status', 'note', 'account')),
  from_status               text,
  to_status                 text,
  note                      text,
  for_applicant             boolean NOT NULL DEFAULT false,      -- shown on the applicant's page
  actor_user_id             bigint REFERENCES user_accounts (id), -- NULL: the applicant, or the system
  created_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT associate_application_events_status CHECK (kind <> 'status' OR to_status IS NOT NULL),
  CONSTRAINT associate_application_events_staff_note CHECK (
    kind NOT IN ('status', 'note') OR actor_user_id IS NULL OR length(btrim(coalesce(note, ''))) > 0)
);
CREATE INDEX associate_application_events_app_idx ON associate_application_events (associate_application_id, created_at);
COMMENT ON TABLE associate_application_events IS '[LEDGER] What happened to each Associate Partner application: status changes (with the staff note) and notes.';

-- A vendor application sent as "Vendor + Associate Partner" before this release: its Associate application.
INSERT INTO associate_applications (reference, vendor_application_id, user_account_id, first_name, last_name, email,
    phone, heard_from, referred_by, city, state_code, postal_code, instructor_stage, certifying_orgs, courses,
    red_cross_login_email, business_name, business_status, yearly_students, video_watched_at, attested_at,
    source_page, submitted_at, questions)
SELECT 'AP-' || upper(substr(md5(v.public_id::text), 1, 6)), v.id, v.user_account_id, v.first_name, v.last_name,
       v.email, v.phone, v.heard_from, v.referred_by, v.city, v.state_code, v.postal_code, v.instructor_stage,
       v.certifying_orgs, v.courses, v.red_cross_login_email, v.first_name || ' ' || v.last_name, 'starting',
       'under_100', v.video_watched_at, v.attested_at, v.source_page, v.submitted_at,
       'Sent with the vendor application before the Associate Partner questions were on the form: ask on the call.'
  FROM vendor_applications v
 WHERE v.path = 'vendor_associate'
   AND NOT EXISTS (SELECT 1 FROM associate_applications x
                    WHERE lower(x.email) = lower(v.email) AND x.status NOT IN ('not_approved', 'withdrawn'))
ON CONFLICT DO NOTHING;
INSERT INTO associate_application_events (associate_application_id, kind, to_status, created_at)
SELECT id, 'submitted', status, submitted_at FROM associate_applications;

-- The Associate status now lives on the Associate application.
ALTER TABLE vendor_applications DROP CONSTRAINT vendor_applications_associate_path;
ALTER TABLE vendor_applications DROP COLUMN associate_status;

-- Before the onboarding call: the Handbook read, the Professional Responsibilities Agreement signed ------------------
ALTER TABLE vendor_applications ADD COLUMN handbook_read_at timestamptz;   -- "I've read the Instructor Handbook"
ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_doc_type_check;
ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_doc_type_check CHECK (doc_type IN (
  'resume', 'drivers_license', 'instructor_cert', 'cert_update', 'equipment_photo',
  'background_check', 'w9', 'liability_insurance', 'responsibilities_agreement'));

-- The documents applicants download: a link or a PDF uploaded on Recruiting settings.
CREATE TABLE vendor_form_downloads (
  code                    text PRIMARY KEY CHECK (code IN ('w9', 'instructor_handbook', 'responsibilities_agreement')),
  label                   text NOT NULL CHECK (length(btrim(label)) > 0),
  sort_order              integer NOT NULL DEFAULT 100,
  link_url                text CHECK (link_url ~ '^https://'),
  file_name               text,
  content_type            text CHECK (content_type = 'application/pdf'),
  size_bytes              integer CHECK (size_bytes > 0 AND size_bytes <= 20971520),
  sha256                  text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  data                    bytea,
  updated_by_user_id      bigint REFERENCES user_accounts (id),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_form_downloads_file CHECK (
    (data IS NULL) = (file_name IS NULL) AND (data IS NULL) = (content_type IS NULL)
    AND (data IS NULL) = (size_bytes IS NULL) AND (data IS NULL) = (sha256 IS NULL)),
  CONSTRAINT vendor_form_downloads_one_source CHECK (data IS NULL OR link_url IS NULL)
);
CREATE TRIGGER vendor_form_downloads_set_updated_at BEFORE UPDATE ON vendor_form_downloads
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
INSERT INTO vendor_form_downloads (code, label, sort_order, link_url) VALUES
  ('w9', 'W-9 form', 10, 'https://www.irs.gov/pub/irs-pdf/fw9.pdf'),
  ('instructor_handbook', 'Instructor Handbook', 20, NULL),
  ('responsibilities_agreement', 'Professional Responsibilities Agreement', 30, NULL)
ON CONFLICT (code) DO NOTHING;

-- The agreement is signed before the call now, not on it.
UPDATE vendor_application_statuses
   SET applicant_message = 'Your onboarding call is done. Next: the Enrollware tutorial.',
       staff_note = 'Onboarding call done; the Professional Responsibilities Agreement and Handbook are in. Next: the Enrollware tutorial.'
 WHERE code = 'signed'
   AND applicant_message = 'Thank you for signing the Vendor Agreement and Handbook acknowledgment. Next: the Enrollware tutorial.';

-- Who may do what ------------------------------------------------------------------------------------------------
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('associate_application.view', 'Recruiting', 'See Associate Partner applications', false),
  ('associate_application.manage', 'Recruiting',
   'Change an Associate Partner application''s status (with a note) and write notes', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, p FROM (VALUES ('operations'), ('manager')) AS v (r),
                 (VALUES ('associate_application.view'), ('associate_application.manage')) AS q (p);
