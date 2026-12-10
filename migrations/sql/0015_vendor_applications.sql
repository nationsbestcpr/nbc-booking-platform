-- 0015: vendor applications (the 1099 vendor instructor application on /become-a-vendor).
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- Applications -------------------------------------------------------------------------------------------------
-- One row per submitted application. The status follows the build spec's vendor statuses; the application
-- itself only ever sets 'applied' (the document checks and Vendor Relations move it on).
CREATE TABLE vendor_applications (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  reference               text NOT NULL UNIQUE,                 -- shown to the applicant, e.g. VA-7K3M9Q
  status                  text NOT NULL DEFAULT 'applied' CHECK (status IN (
                            'applied', 'needs_fix', 'manual_review', 'bridge_course', 'not_vendor_eligible',
                            'declined', 'verified', 'call_booked', 'signed', 'active', 'withdrawn')),
  path                    text NOT NULL CHECK (path IN ('vendor', 'vendor_associate')),
  associate_status        text NOT NULL DEFAULT 'not_selected' CHECK (associate_status IN (
                            'not_selected', 'application_sent', 'application_submitted', 'active')),
  -- About you
  first_name              text NOT NULL CHECK (length(trim(first_name)) > 0),
  last_name               text NOT NULL CHECK (length(trim(last_name)) > 0),
  email                   text NOT NULL CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  phone                   text NOT NULL CHECK (length(regexp_replace(phone, '\D', '', 'g')) >= 10),
  heard_from              text NOT NULL,
  referred_by             text,
  -- Where they'll teach from (the 2-hour drive check)
  address_line1           text NOT NULL,
  address_line2           text,
  city                    text NOT NULL,
  state_code              text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code             text NOT NULL,
  country_code            text NOT NULL DEFAULT 'US',
  will_drive_two_hours    boolean NOT NULL,                     -- up to 2 hours, no mileage, tolls or parking
  nearest_site_id         bigint REFERENCES sites (id),          -- set by the drive check
  drive_minutes           integer CHECK (drive_minutes >= 0),
  -- Certifications
  instructor_stage        text NOT NULL CHECK (instructor_stage IN (
                            'not_certified', 'part_time_years', 'newer_part_time', 'full_time')),
  certifying_orgs         text[] NOT NULL DEFAULT '{}' CHECK (certifying_orgs <@ ARRAY['ARC', 'AHA', 'HSI']),
  courses                 text[] NOT NULL DEFAULT '{}',
  red_cross_login_email   text,
  arc_2025_update         boolean,
  aha_2025_update         boolean,
  -- Equipment (the counts the applicant gives; the photo check compares them with what it sees)
  adult_manikins          integer NOT NULL CHECK (adult_manikins >= 0),
  infant_manikins         integer NOT NULL CHECK (infant_manikins >= 0),
  aed_trainers            integer NOT NULL CHECK (aed_trainers >= 0),
  limb_trainers           integer NOT NULL CHECK (limb_trainers >= 0),   -- or pool noodles
  adult_bvms              integer CHECK (adult_bvms >= 0),
  infant_bvms             integer CHECK (infant_bvms >= 0),
  has_laptop_hdmi         boolean NOT NULL,
  has_printer             boolean NOT NULL,
  -- Goals
  long_term_goal          text NOT NULL,
  support_wanted          text[] NOT NULL DEFAULT '{}',
  background              text NOT NULL CHECK (length(trim(background)) > 0),
  -- How they got here
  video_watched_at        timestamptz,
  attested_at             timestamptz NOT NULL,                  -- "everything here is true; you may verify it"
  source_page             text,                                  -- the page the form was embedded on
  client_ip               inet,
  submitted_at            timestamptz NOT NULL DEFAULT now(),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_applications_red_cross_login CHECK (
    NOT ('ARC' = ANY (certifying_orgs)) OR red_cross_login_email IS NOT NULL),
  CONSTRAINT vendor_applications_associate_path CHECK (
    path = 'vendor_associate' OR associate_status = 'not_selected')
);
CREATE INDEX vendor_applications_status_idx ON vendor_applications (status, submitted_at DESC);
CREATE INDEX vendor_applications_email_idx ON vendor_applications (lower(email));
DROP TRIGGER IF EXISTS vendor_applications_set_updated_at ON vendor_applications;
CREATE TRIGGER vendor_applications_set_updated_at BEFORE UPDATE ON vendor_applications
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE vendor_applications IS '[OWNED until the recruiting base takes it] 1099 vendor instructor applications from /become-a-vendor (replaces the old vendor form); the Vendor + Associate choice, the 2-hour drive commitment, certifications, equipment and goals.';

-- Their uploads ------------------------------------------------------------------------------------------------
-- Each upload goes in its own typed slot, so a W-9 can't land in the resume field. The file itself is kept here
-- (bytea) until file storage is chosen; the check fields are filled by the automatic checks.
CREATE TABLE vendor_application_documents (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  vendor_application_id   bigint NOT NULL REFERENCES vendor_applications (id) ON DELETE CASCADE,
  doc_type                text NOT NULL CHECK (doc_type IN (
                            'resume', 'drivers_license', 'instructor_cert', 'cert_update', 'equipment_photo',
                            'background_check', 'w9', 'liability_insurance')),
  cert_key                text CHECK (cert_key ~ '^(arc|aha|hsi)_[a-z0-9_]+$'),   -- which certificate, e.g. arc_fa_cpr_aed
  stated_expires_on       date,                                  -- the expiry date the applicant typed
  file_name               text NOT NULL,
  content_type            text NOT NULL CHECK (content_type IN (
                            'application/pdf', 'image/jpeg', 'image/png', 'image/heic', 'image/heif', 'image/webp')),
  size_bytes              integer NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 15728640),
  sha256                  text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  data                    bytea NOT NULL,
  check_status            text NOT NULL DEFAULT 'received' CHECK (check_status IN (
                            'received', 'passed', 'failed', 'in_review')),
  check_reason            text,
  checked_at              timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_application_documents_cert_typed CHECK (
    (doc_type IN ('instructor_cert', 'cert_update')) = (cert_key IS NOT NULL)),
  CONSTRAINT vendor_application_documents_checked CHECK (
    check_status = 'received' OR checked_at IS NOT NULL)
);
CREATE INDEX vendor_application_documents_app_idx ON vendor_application_documents (vendor_application_id);
CREATE INDEX vendor_application_documents_check_idx ON vendor_application_documents (check_status, created_at);
DROP TRIGGER IF EXISTS vendor_application_documents_set_updated_at ON vendor_application_documents;
CREATE TRIGGER vendor_application_documents_set_updated_at BEFORE UPDATE ON vendor_application_documents
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE vendor_application_documents IS '[OWNED until the recruiting base takes it] The files a vendor applicant uploads, one typed slot each, with the automatic check''s result.';

-- Who may see them -----------------------------------------------------------------------------------------------
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('vendor_application.view', 'Recruiting', 'See vendor instructor applications and open their uploaded documents', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, 'vendor_application.view' FROM (VALUES ('operations'), ('manager')) AS v (r);

-- The intro video ------------------------------------------------------------------------------------------------
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_intro_video_url', 'null',
   'The "Becoming an NBC Vendor" video on /become-a-vendor: a YouTube or Vimeo link, or a direct .mp4 file. Empty: applicants read a short overview instead.')
ON CONFLICT (key) DO NOTHING;
