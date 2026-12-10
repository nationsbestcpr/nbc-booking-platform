-- 0016: vendor application statuses (a fixed list plus custom ones), their history and staff notes, Claude's
-- document checks, and the applicant's own account.
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- Statuses ---------------------------------------------------------------------------------------------------------
-- The built-in statuses are the build spec's; they can't be renamed, moved to another stage, switched off or
-- deleted (only their wording for the applicant and the staff note can change). Admins add custom statuses, each in
-- one of the fixed stages, which decides what the applicant can do and whether the automatic checks may move it.
CREATE TABLE vendor_application_statuses (
  code                    text PRIMARY KEY CHECK (code ~ '^[a-z][a-z0-9_]{1,39}$'),
  label                   text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 60),
  stage                   text NOT NULL CHECK (stage IN (
                            'checking',               -- the automatic checks are working on it
                            'waiting_on_applicant',   -- the applicant has something to do (upload a new document)
                            'with_staff',             -- Vendor Relations has something to decide
                            'approved',               -- verified; onboarding call and signing
                            'active',                 -- an active vendor instructor
                            'closed')),               -- ended: not eligible, declined, withdrawn
  applicant_message       text NOT NULL CHECK (length(btrim(applicant_message)) > 0),   -- what the applicant reads
  staff_note              text,                                 -- what it means and when to use it (staff only)
  built_in                boolean NOT NULL DEFAULT false,
  active                  boolean NOT NULL DEFAULT true,         -- a switched-off custom status can't be chosen
  sort_order              integer NOT NULL DEFAULT 500,
  created_by_user_id      bigint REFERENCES user_accounts (id),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_application_statuses_custom_by CHECK (built_in OR created_by_user_id IS NOT NULL)
);
CREATE UNIQUE INDEX vendor_application_statuses_label_key ON vendor_application_statuses (lower(btrim(label)));
CREATE TRIGGER vendor_application_statuses_set_updated_at BEFORE UPDATE ON vendor_application_statuses
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE vendor_application_statuses IS '[OWNED] The vendor application statuses: the build spec''s built-in list, plus custom ones admins add in a fixed stage.';

CREATE FUNCTION trg_vendor_status_built_in_fixed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.built_in THEN
      RAISE EXCEPTION 'Built-in vendor application statuses can''t be deleted' USING ERRCODE = 'check_violation';
    END IF;
    RETURN OLD;
  END IF;
  IF NEW.code <> OLD.code THEN
    RAISE EXCEPTION 'A vendor application status keeps its code' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.built_in <> OLD.built_in THEN
    RAISE EXCEPTION 'A status can''t become built-in or stop being built-in' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.built_in AND (NEW.label <> OLD.label OR NEW.stage <> OLD.stage OR NOT NEW.active
                       OR NEW.sort_order <> OLD.sort_order) THEN
    RAISE EXCEPTION 'Built-in statuses keep their name, stage and place; only their messages can change'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER vendor_application_statuses_built_in_fixed BEFORE UPDATE OR DELETE ON vendor_application_statuses
  FOR EACH ROW EXECUTE FUNCTION trg_vendor_status_built_in_fixed();

INSERT INTO vendor_application_statuses (code, label, stage, applicant_message, staff_note, built_in, sort_order) VALUES
  ('applied', 'Applied', 'checking',
   'We have your application and are checking your documents. This usually takes a few minutes.',
   'Set when the application is sent. The automatic checks move it on when every document has been read.', true, 10),
  ('needs_fix', 'Needs fix', 'waiting_on_applicant',
   'One or more of your documents needs to be uploaded again. Each one below says why.',
   'A document failed a check the applicant can fix. The applicant uploads a new one from their account; it is checked again.', true, 20),
  ('bridge_course', 'Bridge course', 'waiting_on_applicant',
   'Your instructor certificate is from AHA or HSI. Take the free virtual Red Cross Bridge Course, then upload your new Red Cross instructor certificate below.',
   'Instructor certificate from AHA or HSI only. The applicant uploads the new Red Cross certificate; it is checked again.', true, 30),
  ('manual_review', 'Manual review', 'with_staff',
   'Vendor Relations is reviewing your application. We''ll be in touch.',
   'A check wasn''t sure, or the background check needs a decision. Decide each flagged document, then set the next status.', true, 40),
  ('verified', 'Verified', 'approved',
   'All your documents passed. Vendor Relations will contact you to book your onboarding call.',
   'Every required document passed. Next: the onboarding call.', true, 50),
  ('call_booked', 'Call booked', 'approved',
   'Your onboarding call with Vendor Relations is booked.',
   'Onboarding call scheduled.', true, 60),
  ('signed', 'Signed', 'approved',
   'Thank you for signing the Vendor Agreement and Handbook acknowledgment. Next: the Enrollware tutorial.',
   'Vendor Agreement and Handbook acknowledgment signed.', true, 70),
  ('active', 'Active', 'active',
   'You''re an active NBC vendor instructor and can request classes.',
   'Enrollware tutorial done; class bidding on.', true, 80),
  ('not_vendor_eligible', 'Not vendor-eligible', 'closed',
   'Thank you for applying. We''re not able to move forward with your vendor application at this time.',
   'Over 2 hours from every location, not willing to drive, or short on equipment.', true, 90),
  ('declined', 'Declined', 'closed',
   'Thank you for applying. We''re not able to move forward with your application.',
   'Disqualifying background check. The applicant is never told the reason.', true, 100),
  ('withdrawn', 'Withdrawn', 'closed',
   'Your application was withdrawn. To apply again, contact Vendor Relations.',
   'The applicant withdrew, or asked us to close it.', true, 110);

-- Applications: status from the list, the applicant's account, what the checks found -------------------------
ALTER TABLE vendor_applications DROP CONSTRAINT vendor_applications_status_check;
ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_status_fkey
  FOREIGN KEY (status) REFERENCES vendor_application_statuses (code);
ALTER TABLE vendor_applications
  ADD COLUMN status_changed_at       timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN user_account_id         bigint REFERENCES user_accounts (id),       -- the applicant's own account
  ADD COLUMN follow_token_hash       bytea,                       -- sha256 of the one-time "follow your application" link
  ADD COLUMN follow_token_expires_at timestamptz,
  ADD COLUMN date_of_birth           date,                        -- read from the driver's license (build spec)
  ADD COLUMN checks_done_at          timestamptz;                 -- when every current document had been checked
ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_follow_token
  CHECK ((follow_token_hash IS NULL) = (follow_token_expires_at IS NULL));
CREATE UNIQUE INDEX vendor_applications_follow_token_key ON vendor_applications (follow_token_hash)
  WHERE follow_token_hash IS NOT NULL;
CREATE INDEX vendor_applications_account_idx ON vendor_applications (user_account_id)
  WHERE user_account_id IS NOT NULL;

-- A status that's switched off can't be newly set; the time of each change is kept.
CREATE FUNCTION trg_vendor_application_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status THEN
    IF NOT EXISTS (SELECT 1 FROM vendor_application_statuses WHERE code = NEW.status AND active) THEN
      RAISE EXCEPTION 'The status % is switched off', NEW.status USING ERRCODE = 'check_violation';
    END IF;
    NEW.status_changed_at := now();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER vendor_applications_status BEFORE INSERT OR UPDATE OF status ON vendor_applications
  FOR EACH ROW EXECUTE FUNCTION trg_vendor_application_status();

-- Documents: what Claude read, the date read from it, replacements -----------------------------------------------
ALTER TABLE vendor_application_documents
  ADD COLUMN check_details         jsonb,          -- the fields the check read (never ID, Social Security or tax numbers)
  ADD COLUMN expires_on            date,           -- the expiry date read from the document
  ADD COLUMN source                text NOT NULL DEFAULT 'application',
  ADD COLUMN replaces_document_id  bigint REFERENCES vendor_application_documents (id),
  ADD COLUMN replaced_at           timestamptz,    -- set when the applicant uploads a new one in its place
  ADD COLUMN decided_by_user_id    bigint REFERENCES user_accounts (id);   -- staff decided it by hand
ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_source_check
  CHECK (source IN ('application', 'resubmission'));
ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_resubmitted
  CHECK (replaces_document_id IS NULL OR source = 'resubmission');
CREATE INDEX vendor_application_documents_current_idx ON vendor_application_documents (vendor_application_id)
  WHERE replaced_at IS NULL;

-- History and notes ------------------------------------------------------------------------------------------------
-- Every status change, check result, staff decision and note. A status change made by staff carries a note.
CREATE TABLE vendor_application_events (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  vendor_application_id   bigint NOT NULL REFERENCES vendor_applications (id) ON DELETE CASCADE,
  kind                    text NOT NULL CHECK (kind IN (
                            'submitted', 'status', 'note', 'check', 'document_decision', 'upload', 'account')),
  from_status             text REFERENCES vendor_application_statuses (code),
  to_status               text REFERENCES vendor_application_statuses (code),
  document_id             bigint REFERENCES vendor_application_documents (id) ON DELETE SET NULL,
  note                    text,
  for_applicant           boolean NOT NULL DEFAULT false,      -- shown on the applicant's page
  actor_user_id           bigint REFERENCES user_accounts (id), -- NULL: the automatic checks, or the applicant
  created_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_application_events_status CHECK (kind <> 'status' OR to_status IS NOT NULL),
  CONSTRAINT vendor_application_events_staff_note CHECK (
    kind NOT IN ('status', 'note', 'document_decision') OR actor_user_id IS NULL
    OR length(btrim(coalesce(note, ''))) > 0)
);
CREATE INDEX vendor_application_events_app_idx ON vendor_application_events (vendor_application_id, created_at);
COMMENT ON TABLE vendor_application_events IS '[LEDGER] What happened to each vendor application: status changes (with the staff note), check results, document decisions, uploads and notes.';

INSERT INTO vendor_application_events (vendor_application_id, kind, to_status, created_at)
SELECT id, 'submitted', status, submitted_at FROM vendor_applications;

-- The checks: queued as background jobs ('internal' / 'vendor_document_check') -------------------------------
INSERT INTO outbox_jobs (target, operation, entity_type, entity_id, idempotency_key)
SELECT 'internal', 'vendor_document_check', 'vendor_application_document', d.id, 'vdoc-check:' || d.id
  FROM vendor_application_documents d WHERE d.check_status = 'received'
ON CONFLICT (idempotency_key) DO NOTHING;

-- Who may do what ------------------------------------------------------------------------------------------------
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('vendor_application.manage', 'Recruiting',
   'Change a vendor application''s status (with a note), decide flagged documents, write notes and check documents again', false),
  ('vendor_application.statuses', 'Recruiting', 'Add and edit the custom vendor application statuses', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, 'vendor_application.manage' FROM (VALUES ('operations'), ('manager')) AS v (r);

-- Settings for the checks ---------------------------------------------------------------------------------------
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_checks_min_confidence', '0.8',
   'Vendor document checks: a reading Claude is less sure of than this (0 to 1) goes to manual review instead of passing or failing.'),
  ('vendor_checks_auto_decline', 'false',
   'Vendor document checks: true declines an application whose background check Claude reads as disqualifying; false (the default) sends it to manual review for a person to decide.'),
  ('vendor_background_check_max_age_days', 'null',
   'Vendor document checks: how recent the background check report must be, in days. Empty: no limit (open decision in the build spec).')
ON CONFLICT (key) DO NOTHING;
