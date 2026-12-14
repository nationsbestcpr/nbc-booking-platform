-- 0019: certificates read as they're uploaded (any organization, several per file), the applicant's own
-- corrections, the document consent, terms and an electronic signature on the application, and the Associate
-- Partner form's fields from the ARC Associate Agreement form (Recruiting meeting, 12/11).
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- What Claude read from a certificate file the moment it was uploaded, before the application is sent. Keyed by the
-- file's hash: when the application arrives, its check uses this reading instead of reading the file again.
CREATE TABLE certificate_readings (
  sha256                  text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  details                 jsonb NOT NULL,          -- every certificate in the file (never ID or certificate numbers)
  usage                   jsonb,                   -- model, tokens, cost, time
  client_ip               inet,                    -- for the hourly limit on readings from one address
  email                   text,                    -- the applicant's email, when step 3 had it
  bridge_needed           boolean NOT NULL DEFAULT false,   -- no Red Cross instructor certificate in it
  created_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX certificate_readings_ip_idx ON certificate_readings (client_ip, created_at);
CREATE INDEX certificate_readings_created_idx ON certificate_readings (created_at);
COMMENT ON TABLE certificate_readings IS '[OWNED] What the document reader found in an instructor certificate file at upload time, by file hash; reused by the check after the application is sent.';

-- A certificate is no longer uploaded into a labeled slot: cert_key is optional, and stated_details keeps the
-- certificates as the applicant confirmed or corrected them on the form.
ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_cert_typed;
ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_cert_typed CHECK (
  cert_key IS NULL OR doc_type IN ('instructor_cert', 'cert_update'));
ALTER TABLE vendor_application_documents ADD COLUMN stated_details jsonb;

-- The vendor application: consent before uploading, the electronic signature, terms and message consents.
ALTER TABLE vendor_applications
  ADD COLUMN documents_consent_at timestamptz,             -- ticked "how my documents are stored and read"
  ADD COLUMN signature_name text,                          -- the full name typed as the signature
  ADD COLUMN signed_at timestamptz,
  ADD COLUMN responsibilities_signed_at timestamptz,       -- the Professional Responsibilities Agreement, e-signed
  ADD COLUMN terms_version text,                           -- which agreement text they signed (a short hash)
  ADD COLUMN sms_transactional boolean NOT NULL DEFAULT false,
  ADD COLUMN sms_marketing boolean NOT NULL DEFAULT false,
  ADD CONSTRAINT vendor_applications_signed CHECK ((signature_name IS NULL) = (signed_at IS NULL));

-- The Associate Partner application: the fields of the ARC Associate Agreement form, its terms and signature.
ALTER TABLE associate_applications
  ADD COLUMN certs_last_year integer CHECK (certs_last_year IS NULL OR certs_last_year BETWEEN 0 AND 1000000),
  ADD COLUMN liability_insurance text CHECK (liability_insurance IN ('yes', 'by_agreement')),
  ADD COLUMN red_cross_instructor text CHECK (red_cross_instructor IN ('yes', 'will_bridge')),
  ADD COLUMN growth_support text CHECK (growth_support IN (
    'certifications_only', 'group_calls', 'marketing', 'operations', 'other')),
  ADD COLUMN growth_support_other text,
  ADD COLUMN signature_name text,
  ADD COLUMN signed_at timestamptz,
  ADD COLUMN terms_version text,
  ADD COLUMN sms_transactional boolean NOT NULL DEFAULT false,
  ADD COLUMN sms_marketing boolean NOT NULL DEFAULT false,
  ADD CONSTRAINT associate_applications_signed CHECK ((signature_name IS NULL) = (signed_at IS NULL));

-- Settings: the Red Cross bridge link, which Red Cross certificate is needed, and the terms applicants agree to.
INSERT INTO app_settings (key, value, description) VALUES
  ('recruiting_bridge_url', '"https://www.redcross.org/take-a-class/instructor-training/bridge-courses"',
   'Instructor application: the Red Cross Instructor Bridge page shown to applicants whose certificates are not Red Cross.'),
  ('recruiting_red_cross_rule', '"any_instructor"',
   'Instructor application: the Red Cross certificate a vendor applicant needs. any_instructor: any current Red Cross instructor or instructor trainer certificate; fa_cpr_aed: a Red Cross First Aid/CPR/AED instructor (or instructor trainer) certificate.'),
  ('associate_terms', to_jsonb($t$This form serves as an agreement between Nation's Best CPR and the respondent. This agreement is not the final step in the process and respondent will be contacted by an American Red Cross representative to finalize the transition to Associate.

I acknowledge the desire to establish, or change my instructor status to, an Associate Partner through American Red Cross. Associate status with American Red Cross will be under Nation's Best CPR, LLC as the Primary Training Partner. All certification processing will be my responsibility as will upholding ARC training standards for certificate issuance. Payment for certifications will be made at the time of processing via Red Cross Learning Center.

Additionally, I/Company will be invoiced $10 per certification by Nation's Best CPR and will pay upon receipt, or no more than 5 days from receipt, to avoid termination of this agreement. Nation's Best CPR will invoice once per month for the certifications processed the month prior.

RCLC privileges remain under the control of the company as does all student data. I/Company will be responsible for providing blended learning links to relative students and, if applicable, posting classes on the Class Listing Service.

Associates must have a business name and carry general liability insurance.

At any time either party may submit a 30 day notice to the other party to terminate this agreement. Any outstanding fees will be owed under the current terms. Nation's Best CPR reserves the right to terminate the agreement in the case of non-payment of fees and/or behavior that violates ARC policy.

Current certification rate is $9.50. This rate may decrease but will not increase prior to January 2027.$t$::text),
   'Associate Partner terms the applicant reads and signs on the application (the ARC Associate Agreement form''s terms, word for word, without staff names). Changing the text changes the version recorded with new signatures.');
