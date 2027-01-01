-- Repairs run on every start when `flask db verify` finds parts missing.
-- Unlike migrations, this file is kept up to date: every statement must be
-- idempotent (safe on a complete database), and it covers objects later
-- migrations add that a schema sync could remove.
--
-- On the test site, Replit's "database changes" prompt on publish made the
-- published database match the workspace's, which was still at 0003: it
-- dropped orders.buyer_user_id (and its index), while the migration record
-- stayed at the latest version. Everything here is idempotent: on a database
-- that already has it all, nothing changes.

ALTER TABLE orders ADD COLUMN IF NOT EXISTS buyer_user_id bigint REFERENCES user_accounts (id);
CREATE INDEX IF NOT EXISTS orders_buyer_user_idx ON orders (buyer_user_id);

-- The sign-in method list with 'google' (whatever the old check was called).
DO $$
DECLARE c record;
BEGIN
  FOR c IN SELECT conname FROM pg_constraint
            WHERE conrelid = 'user_identities'::regclass AND contype = 'c'
              AND pg_get_constraintdef(oid) LIKE '%email_link%'
              AND pg_get_constraintdef(oid) NOT LIKE '%google%' LOOP
    EXECUTE format('ALTER TABLE user_identities DROP CONSTRAINT %I', c.conname);
  END LOOP;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'user_identities'::regclass
                    AND conname = 'user_identities_provider_check') THEN
    ALTER TABLE user_identities ADD CONSTRAINT user_identities_provider_check
      CHECK (provider IN ('password', 'microsoft', 'google', 'email_link'));
  END IF;
END $$;

-- The account that bought a seat becomes a student too (as in 0004).
CREATE OR REPLACE FUNCTION trg_registration_grants_student() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO user_roles (user_account_id, role_code)
  SELECT a.id, 'student'
    FROM user_accounts a
   WHERE (a.email IN (NEW.attendee_email, (SELECT buyer_email FROM orders WHERE id = NEW.order_id))
          OR a.id = (SELECT buyer_user_id FROM orders WHERE id = NEW.order_id))
     AND NOT EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id
                        AND ur.role_code = 'student' AND ur.revoked_at IS NULL);
  RETURN NULL;
END $$;

-- 0008: who booked whom, bring a friend, invite links, the same-course rule.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS parent_order_id bigint REFERENCES orders (id);
CREATE INDEX IF NOT EXISTS orders_parent_idx ON orders (parent_order_id) WHERE parent_order_id IS NOT NULL;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'orders'::regclass AND conname = 'orders_parent_not_self') THEN
    ALTER TABLE orders ADD CONSTRAINT orders_parent_not_self CHECK (parent_order_id IS NULL OR parent_order_id <> id);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'action_tokens'::regclass
                    AND conname = 'action_tokens_purpose_check'
                    AND pg_get_constraintdef(oid) LIKE '%account_invite%') THEN
    ALTER TABLE action_tokens DROP CONSTRAINT IF EXISTS action_tokens_purpose_check;
    ALTER TABLE action_tokens ADD CONSTRAINT action_tokens_purpose_check
      CHECK (purpose IN ('sign_in_link', 'waitlist_offer', 'rebook_choice', 'phone_checkout', 'account_invite'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'action_tokens'::regclass
                    AND conname = 'action_tokens_invite_has_registration') THEN
    ALTER TABLE action_tokens ADD CONSTRAINT action_tokens_invite_has_registration
      CHECK (purpose <> 'account_invite' OR registration_id IS NOT NULL);
  END IF;
END $$;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS is_bring_a_friend boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS action_tokens_registration_idx ON action_tokens (registration_id) WHERE registration_id IS NOT NULL;
CREATE OR REPLACE FUNCTION trg_same_course_block() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_months integer; v_family smallint; v_starts timestamptz; v_clash timestamptz; v_course text;
BEGIN
  SELECT (value #>> '{}')::integer INTO v_months FROM app_settings WHERE key = 'same_course_block_months';
  IF COALESCE(v_months, 0) <= 0 THEN
    RETURN NEW;
  END IF;
  SELECT s.course_family_id, s.starts_at, cf.name INTO v_family, v_starts, v_course
    FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id WHERE s.id = NEW.session_id;
  SELECT s.starts_at INTO v_clash
    FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.attendee_email = NEW.attendee_email AND r.id <> NEW.id AND r.order_id <> NEW.order_id
     AND s.course_family_id = v_family
     AND s.starts_at > v_starts - make_interval(months => v_months)
     AND s.starts_at < v_starts + make_interval(months => v_months)
     AND (r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
          OR (r.status = 'pending' AND EXISTS (SELECT 1 FROM seat_holds h WHERE h.id = r.seat_hold_id
                                                 AND h.status = 'active' AND h.expires_at > now())))
   ORDER BY s.starts_at LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'same course within % months: % already has % on %', v_months, NEW.attendee_email, v_course,
      to_char(v_clash, 'YYYY-MM-DD') USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'registrations_same_course'
                    AND tgrelid = 'registrations'::regclass) THEN
    CREATE TRIGGER registrations_same_course BEFORE INSERT OR UPDATE OF status, session_id, attendee_email
      ON registrations FOR EACH ROW WHEN (NEW.status IN ('pending', 'awaiting_payment', 'confirmed'))
      EXECUTE FUNCTION trg_same_course_block();
  END IF;
END $$;

-- 0009: the booking desk's actions, attendance and the waiting list.
ALTER TABLE checkout_sessions ALTER COLUMN seat_hold_id DROP NOT NULL;
CREATE INDEX IF NOT EXISTS waitlist_offers_entry_idx ON waitlist_offers (waitlist_entry_id);
CREATE OR REPLACE FUNCTION trg_session_waitlist_rules() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.room_max_student_count > NEW.one_instructor_max THEN
    NEW.location_type := 'co_instructor';
    NEW.waitlist_limit := LEAST(NEW.room_max_student_count - NEW.one_instructor_max, NEW.one_instructor_max);
  ELSE
    NEW.location_type := 'one_instructor';
    NEW.capacity_basis := 'one_instructor';
    NEW.waitlist_limit := 0;
  END IF;
  RETURN NEW;
END $$;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'sessions_waitlist_rules'
                    AND tgrelid = 'sessions'::regclass) THEN
    CREATE TRIGGER sessions_waitlist_rules BEFORE INSERT OR UPDATE OF one_instructor_max, room_max_student_count
      ON sessions FOR EACH ROW EXECUTE FUNCTION trg_session_waitlist_rules();
    UPDATE sessions SET one_instructor_max = one_instructor_max;
  END IF;
END $$;

-- 0011: Airtable's instructor fields on instructors (the new tables are made by the migration).
ALTER TABLE instructors ALTER COLUMN email DROP NOT NULL;
ALTER TABLE instructors
  ADD COLUMN IF NOT EXISTS full_name                 text,
  ADD COLUMN IF NOT EXISTS hub_key                   text,
  ADD COLUMN IF NOT EXISTS city                      text,
  ADD COLUMN IF NOT EXISTS state                     text,
  ADD COLUMN IF NOT EXISTS postal_code               text,
  ADD COLUMN IF NOT EXISTS active_in_enrollware      boolean,
  ADD COLUMN IF NOT EXISTS is_hub_instructor         boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS interested_in_leading_hub boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS additional_certs          text,
  ADD COLUMN IF NOT EXISTS certs_last_synced_on      date,
  ADD COLUMN IF NOT EXISTS available_days            text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS available_times           text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS classes_per_month         integer CHECK (classes_per_month >= 0),
  ADD COLUMN IF NOT EXISTS locations_to_avoid        text,
  ADD COLUMN IF NOT EXISTS notice_needed             text,
  ADD COLUMN IF NOT EXISTS availability_notes        text,
  ADD COLUMN IF NOT EXISTS availability_updated_on   date,
  ADD COLUMN IF NOT EXISTS availability_updated_by   text,
  ADD COLUMN IF NOT EXISTS outreach_status           text,
  ADD COLUMN IF NOT EXISTS last_contact_on           date,
  ADD COLUMN IF NOT EXISTS next_follow_up_on         date,
  ADD COLUMN IF NOT EXISTS outreach_notes            text,
  ADD COLUMN IF NOT EXISTS removal_recommended_on    date,
  ADD COLUMN IF NOT EXISTS removal_reason            text,
  ADD COLUMN IF NOT EXISTS removal_status            text,
  ADD COLUMN IF NOT EXISTS remove_from               text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS associate                 boolean,
  ADD COLUMN IF NOT EXISTS page_type                 text,
  ADD COLUMN IF NOT EXISTS date_approval_url         text,
  ADD COLUMN IF NOT EXISTS other_enrollware_accounts text,
  ADD COLUMN IF NOT EXISTS source_synced_at          timestamptz,
  ADD COLUMN IF NOT EXISTS source_deleted_at         timestamptz;

-- 0012: instructors confirm their classes.
ALTER TABLE assignments ADD COLUMN IF NOT EXISTS confirmed_at timestamptz;
ALTER TABLE assignments ADD COLUMN IF NOT EXISTS confirmed_by_user_id bigint REFERENCES user_accounts (id);

-- 0013: instructor bids (columns, constraints, index and rules on tables that already existed).
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_request_id bigint;
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_at timestamptz;
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS closed_reason text;
ALTER TABLE class_offer_requests ADD COLUMN IF NOT EXISTS awarded_notice_at timestamptz;
ALTER TABLE class_offer_requests ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'class_offers_status_check'
                    AND pg_get_constraintdef(oid) LIKE '%chosen%') THEN
    ALTER TABLE class_offers DROP CONSTRAINT IF EXISTS class_offers_status_check;
    ALTER TABLE class_offers ADD CONSTRAINT class_offers_status_check
      CHECK (status IN ('open', 'chosen', 'awarded', 'cancelled'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'class_offer_requests_status_check'
                    AND pg_get_constraintdef(oid) LIKE '%closed%') THEN
    ALTER TABLE class_offer_requests DROP CONSTRAINT IF EXISTS class_offer_requests_status_check;
    ALTER TABLE class_offer_requests ADD CONSTRAINT class_offer_requests_status_check
      CHECK (status IN ('pending', 'chosen', 'awarded', 'declined', 'withdrawn', 'closed'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'class_offers_chosen_request_fkey') THEN
    ALTER TABLE class_offers ADD CONSTRAINT class_offers_chosen_request_fkey
      FOREIGN KEY (chosen_request_id) REFERENCES class_offer_requests (id);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'class_offers_chosen_complete') THEN
    ALTER TABLE class_offers ADD CONSTRAINT class_offers_chosen_complete
      CHECK (status <> 'chosen' OR (chosen_request_id IS NOT NULL AND chosen_by_user_id IS NOT NULL AND chosen_at IS NOT NULL));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'class_offers_closed_complete') THEN
    ALTER TABLE class_offers ADD CONSTRAINT class_offers_closed_complete
      CHECK (status IN ('open', 'chosen') OR closed_at IS NOT NULL);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'class_offers_one_open'
                    AND indexdef LIKE '%chosen%') THEN
    DROP INDEX IF EXISTS class_offers_one_open;
    CREATE UNIQUE INDEX class_offers_one_open ON class_offers (session_id, role) WHERE status IN ('open', 'chosen');
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS class_offers_status_idx ON class_offers (status, opened_at);
CREATE INDEX IF NOT EXISTS class_offer_requests_instructor_idx ON class_offer_requests (instructor_id, status);
CREATE OR REPLACE FUNCTION bid_block_reason(p_instructor_id bigint, p_offer_id bigint, p_for_choice boolean DEFAULT false)
RETURNS text LANGUAGE plpgsql STABLE AS $$
DECLARE
  o class_offers%ROWTYPE;
  s sessions%ROWTYPE;
  i instructors%ROWTYPE;
BEGIN
  SELECT * INTO o FROM class_offers WHERE id = p_offer_id;
  IF NOT FOUND OR o.status NOT IN ('open', 'chosen') OR (NOT p_for_choice AND o.status <> 'open') THEN
    RETURN 'This class is no longer open for requests.';
  END IF;
  SELECT * INTO s FROM sessions WHERE id = o.session_id;
  IF s.status <> 'scheduled' OR s.starts_at <= now() THEN
    RETURN 'This class has started or is no longer on.';
  END IF;
  SELECT * INTO i FROM instructors WHERE id = p_instructor_id;
  IF NOT FOUND OR i.status <> 'active' OR i.source_deleted_at IS NOT NULL
     OR coalesce(i.removal_status, '') = 'Removed' THEN
    RETURN 'Your instructor record isn''t active.';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM instructor_certs c
                   JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                  WHERE c.instructor_id = i.id AND ct.course_family_id = s.course_family_id
                    AND c.expires_on >= s.local_date) THEN
    RETURN 'You need an instructor certification for this course that is current on the class date.';
  END IF;
  IF NOT (i.home_metro_id IS NOT DISTINCT FROM s.metro_id OR i.hub_metro_id IS NOT DISTINCT FROM s.metro_id
          OR EXISTS (SELECT 1 FROM instructor_metros m WHERE m.instructor_id = i.id AND m.metro_id = s.metro_id)) THEN
    RETURN 'This class is outside the cities you teach in.';
  END IF;
  IF NOT p_for_choice AND o.priority_until > now() AND i.hub_metro_id IS DISTINCT FROM s.metro_id THEN
    RETURN 'For now this class is open to this city''s HUB instructors only (until '
           || to_char(o.priority_until AT TIME ZONE s.time_zone, 'FMMon FMDD') || ').';
  END IF;
  IF EXISTS (SELECT 1 FROM assignments a
              WHERE a.session_id = s.id AND a.instructor_id = i.id AND a.status = 'assigned') THEN
    RETURN 'You already teach this class.';
  END IF;
  IF EXISTS (SELECT 1 FROM assignments a
              WHERE a.instructor_id = i.id AND a.status = 'assigned' AND a.session_range && s.time_range) THEN
    RETURN 'You already teach another class at that time.';
  END IF;
  IF p_for_choice AND EXISTS (SELECT 1 FROM class_offers o2
                                JOIN class_offer_requests r2 ON r2.id = o2.chosen_request_id
                                JOIN sessions s2 ON s2.id = o2.session_id
                               WHERE o2.id <> o.id AND o2.status = 'chosen' AND r2.instructor_id = i.id
                                 AND s2.status = 'scheduled' AND s2.time_range && s.time_range) THEN
    RETURN 'Already chosen for another class at that time (waiting for Airtable).';
  END IF;
  IF EXISTS (SELECT 1 FROM time_off t WHERE t.instructor_id = i.id AND t.during && s.time_range) THEN
    RETURN 'You''re away (time off) at that time.';
  END IF;
  RETURN NULL;
END $$;

-- A request is made (or made again after withdrawing) only when the instructor may request the class.
CREATE OR REPLACE FUNCTION trg_bid_request_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE why text;
BEGIN
  IF TG_OP = 'INSERT' AND NEW.status <> 'pending' THEN
    RAISE EXCEPTION 'A new request starts as pending.' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'pending' AND (TG_OP = 'INSERT' OR OLD.status = 'withdrawn') THEN
    why := bid_block_reason(NEW.instructor_id, NEW.class_offer_id, false);
    IF why IS NOT NULL THEN
      RAISE EXCEPTION '%', why USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS class_offer_requests_rules ON class_offer_requests;
CREATE TRIGGER class_offer_requests_rules BEFORE INSERT OR UPDATE OF status ON class_offer_requests
  FOR EACH ROW EXECUTE FUNCTION trg_bid_request_rules();

-- Choosing: the request belongs to this offer and is still live, the instructor still qualifies, and the
-- person choosing may approve who teaches (lead) or add helper instructors (co) in the class's city.
CREATE OR REPLACE FUNCTION trg_bid_choice_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  r class_offer_requests%ROWTYPE;
  metro bigint;
  why text;
BEGIN
  SELECT * INTO r FROM class_offer_requests WHERE id = NEW.chosen_request_id;
  IF NOT FOUND OR r.class_offer_id <> NEW.id OR r.status NOT IN ('pending', 'chosen') THEN
    RAISE EXCEPTION 'That request isn''t a live request for this class.' USING ERRCODE = 'check_violation';
  END IF;
  why := bid_block_reason(r.instructor_id, NEW.id, true);
  IF why IS NOT NULL THEN
    RAISE EXCEPTION 'This instructor can''t be chosen: %', why USING ERRCODE = 'check_violation';
  END IF;
  SELECT metro_id INTO metro FROM sessions WHERE id = NEW.session_id;
  IF NOT user_has_permission(NEW.chosen_by_user_id,
                             CASE NEW.role WHEN 'lead' THEN 'teaching.award' ELSE 'teaching.helper_assign' END,
                             metro) THEN
    RAISE EXCEPTION 'You can''t choose who teaches classes in this city.' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS class_offers_choice_rules ON class_offers;
CREATE TRIGGER class_offers_choice_rules BEFORE UPDATE ON class_offers
  FOR EACH ROW WHEN (NEW.status = 'chosen' AND (OLD.status <> 'chosen' OR NEW.chosen_request_id IS DISTINCT FROM OLD.chosen_request_id))
  EXECUTE FUNCTION trg_bid_choice_rules();

-- When an instructor is assigned to a class with an open or chosen offer for that role: if they requested it,
-- their request is awarded and linked to the assignment (the others are declined); if they didn't, the offer
-- closes (someone else got the class, e.g. named in Airtable).
CREATE OR REPLACE FUNCTION trg_assignment_settles_offer() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  o class_offers%ROWTYPE;
  r class_offer_requests%ROWTYPE;
BEGIN
  SELECT * INTO o FROM class_offers
   WHERE session_id = NEW.session_id AND role = NEW.role AND status IN ('open', 'chosen') FOR NO KEY UPDATE;
  IF NOT FOUND THEN
    RETURN NEW;
  END IF;
  SELECT * INTO r FROM class_offer_requests
   WHERE class_offer_id = o.id AND instructor_id = NEW.instructor_id AND status IN ('pending', 'chosen');
  IF FOUND THEN
    NEW.class_offer_request_id := coalesce(NEW.class_offer_request_id, r.id);
    UPDATE class_offer_requests SET status = 'awarded', decided_at = now() WHERE id = r.id;
    UPDATE class_offer_requests SET status = 'declined', decided_at = now()
     WHERE class_offer_id = o.id AND id <> r.id AND status IN ('pending', 'chosen');
    UPDATE class_offers SET status = 'awarded', chosen_request_id = r.id, chosen_at = coalesce(chosen_at, now()),
                            closed_at = now(),
                            closed_reason = CASE WHEN o.chosen_request_id = r.id THEN 'Awarded to the chosen instructor.'
                                                 ELSE 'Awarded: the instructor who requested it was assigned.' END
     WHERE id = o.id;
  ELSE
    UPDATE class_offer_requests SET status = 'closed', decided_at = now()
     WHERE class_offer_id = o.id AND status IN ('pending', 'chosen');
    UPDATE class_offers SET status = 'cancelled', closed_at = now(),
                            closed_reason = 'Another instructor was assigned.'
     WHERE id = o.id;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS assignments_settle_offer ON assignments;
CREATE TRIGGER assignments_settle_offer BEFORE INSERT ON assignments
  FOR EACH ROW WHEN (NEW.status = 'assigned')
  EXECUTE FUNCTION trg_assignment_settles_offer();

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'class_offer_requests_set_updated_at') THEN
    CREATE TRIGGER class_offer_requests_set_updated_at BEFORE UPDATE ON class_offer_requests
      FOR EACH ROW EXECUTE FUNCTION set_updated_at();
  END IF;
END $$;

-- 0014: replacing Enrollware for the Ops Hub (columns on existing tables).
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_class_numbers text[] NOT NULL DEFAULT '{}';
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_numbers_set_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_numbers_set_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE addons ADD COLUMN IF NOT EXISTS ships boolean NOT NULL DEFAULT false;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_payment_method_id text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_card_brand text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_card_last4 text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS card_saved_at timestamptz;

-- 0016: vendor application review (columns, constraints and the status trigger on the 0015 tables).
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS status_changed_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS user_account_id bigint REFERENCES user_accounts (id);
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS follow_token_hash bytea;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS follow_token_expires_at timestamptz;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS date_of_birth date;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS checks_done_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS vendor_applications_follow_token_key ON vendor_applications (follow_token_hash)
  WHERE follow_token_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS vendor_applications_account_idx ON vendor_applications (user_account_id)
  WHERE user_account_id IS NOT NULL;
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS check_details jsonb;
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS expires_on date;
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'application';
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS replaces_document_id bigint
  REFERENCES vendor_application_documents (id);
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS replaced_at timestamptz;
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS decided_by_user_id bigint REFERENCES user_accounts (id);
CREATE INDEX IF NOT EXISTS vendor_application_documents_current_idx ON vendor_application_documents (vendor_application_id)
  WHERE replaced_at IS NULL;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_applications_status_fkey') THEN
    ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_status_fkey
      FOREIGN KEY (status) REFERENCES vendor_application_statuses (code);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_applications_follow_token') THEN
    ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_follow_token
      CHECK ((follow_token_hash IS NULL) = (follow_token_expires_at IS NULL));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_application_documents_source_check') THEN
    ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_source_check
      CHECK (source IN ('application', 'resubmission'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_application_documents_resubmitted') THEN
    ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_resubmitted
      CHECK (replaces_document_id IS NULL OR source = 'resubmission');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'vendor_applications_status') THEN
    CREATE TRIGGER vendor_applications_status BEFORE INSERT OR UPDATE OF status ON vendor_applications
      FOR EACH ROW EXECUTE FUNCTION trg_vendor_application_status();
  END IF;
END $$;

-- 0018: the Handbook acknowledgment and the signed Professional Responsibilities Agreement (on the 0015 tables).
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS handbook_read_at timestamptz;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_application_documents_doc_type_check'
                    AND pg_get_constraintdef(oid) LIKE '%responsibilities_agreement%') THEN
    ALTER TABLE vendor_application_documents DROP CONSTRAINT IF EXISTS vendor_application_documents_doc_type_check;
    ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_doc_type_check CHECK (doc_type IN (
      'resume', 'drivers_license', 'instructor_cert', 'cert_update', 'equipment_photo',
      'background_check', 'w9', 'liability_insurance', 'responsibilities_agreement'));
  END IF;
END $$;

-- 0019: certificates read at upload, the applicant's corrections, consent, terms and signatures.
ALTER TABLE vendor_application_documents ADD COLUMN IF NOT EXISTS stated_details jsonb;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS documents_consent_at timestamptz;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS signature_name text;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS signed_at timestamptz;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS responsibilities_signed_at timestamptz;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS terms_version text;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS sms_transactional boolean NOT NULL DEFAULT false;
ALTER TABLE vendor_applications ADD COLUMN IF NOT EXISTS sms_marketing boolean NOT NULL DEFAULT false;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS certs_last_year integer
  CHECK (certs_last_year IS NULL OR certs_last_year BETWEEN 0 AND 1000000);
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS liability_insurance text
  CHECK (liability_insurance IN ('yes', 'by_agreement'));
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS red_cross_instructor text
  CHECK (red_cross_instructor IN ('yes', 'will_bridge'));
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS growth_support text CHECK (growth_support IN (
  'certifications_only', 'group_calls', 'marketing', 'operations', 'other'));
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS growth_support_other text;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS signature_name text;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS signed_at timestamptz;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS terms_version text;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS sms_transactional boolean NOT NULL DEFAULT false;
ALTER TABLE associate_applications ADD COLUMN IF NOT EXISTS sms_marketing boolean NOT NULL DEFAULT false;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_applications_signed') THEN
    ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_signed
      CHECK ((signature_name IS NULL) = (signed_at IS NULL));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'associate_applications_signed') THEN
    ALTER TABLE associate_applications ADD CONSTRAINT associate_applications_signed
      CHECK ((signature_name IS NULL) = (signed_at IS NULL));
  END IF;
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vendor_application_documents_cert_typed'
                AND pg_get_constraintdef(oid) NOT LIKE '%cert_key IS NULL OR%') THEN
    ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_cert_typed;
    ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_cert_typed CHECK (
      cert_key IS NULL OR doc_type IN ('instructor_cert', 'cert_update'));
  END IF;
END $$;

-- 0020: the rest of Airtable's Instructors fields, and the lead status.
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS airtable_status           text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS do_not_contact            boolean NOT NULL DEFAULT false;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS employment_types          text[] NOT NULL DEFAULT '{}';
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS rclc_name                 text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS rclc_email                citext;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS business_name             text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS qb_registered_business_name text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS quickbooks_vendor         text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS quickbooks_prefix         text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS address_line1             text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS address_line2             text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS additional_emails         text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS additional_phone          text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS website_url               text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS lead_source               text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS lead_source_detail        text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS referral                  text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS date_added_on             date;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS sms_opt_out               boolean NOT NULL DEFAULT false;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS email_opt_out             boolean NOT NULL DEFAULT false;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS curriculums               text[] NOT NULL DEFAULT '{}';
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS certifications            text[] NOT NULL DEFAULT '{}';
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS aha_2025_update_complete  boolean;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS aha_with_nbc              boolean;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS aha_tc_alignment_validated boolean;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS additional_arc_alignments text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS certs_per_year            integer CHECK (certs_per_year >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_aed_trainers    integer CHECK (equipment_aed_trainers >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_adult_manikins  integer CHECK (equipment_adult_manikins >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_adult_bvms      integer CHECK (equipment_adult_bvms >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_pediatric_manikins integer CHECK (equipment_pediatric_manikins >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_pediatric_bvms  integer CHECK (equipment_pediatric_bvms >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS equipment_limb_trainers   integer CHECK (equipment_limb_trainers >= 0);
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS has_av_equipment          boolean;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS additional_equipment      text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS has_liability_insurance   boolean;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS onboarding_status         text[] NOT NULL DEFAULT '{}';
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS onboarding_on             date;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS onboarding_approved_on    date;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS associate_call_on         date;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS handbook_signed_on        date;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS onboarding_checks         text[] NOT NULL DEFAULT '{}';
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS enrollware_username       text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS max_travel_hours          text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS weekly_hours              jsonb;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS location_orphan           boolean NOT NULL DEFAULT false;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS desired_monthly_income    text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS contact_status_reason     text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS onboarding_goals          text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS teaching_experience       text;
ALTER TABLE instructors ADD COLUMN IF NOT EXISTS additional_notes          text;
CREATE INDEX IF NOT EXISTS instructors_status_idx ON instructors (status) WHERE source_deleted_at IS NULL;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'instructors_status_check'
                AND pg_get_constraintdef(oid) NOT LIKE '%lead%') THEN
    ALTER TABLE instructors DROP CONSTRAINT instructors_status_check;
    ALTER TABLE instructors ADD CONSTRAINT instructors_status_check
      CHECK (status IN ('onboarding', 'active', 'inactive', 'suspended', 'lead'));
  END IF;
END $$;

-- 0021: certified helpers, and the one-lead / one-helper-instructor index that leaves them out.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'assignments_role_check'
                AND pg_get_constraintdef(oid) NOT LIKE '%certified_helper%') THEN
    ALTER TABLE assignments DROP CONSTRAINT assignments_role_check;
    ALTER TABLE assignments ADD CONSTRAINT assignments_role_check CHECK (role IN ('lead', 'co', 'certified_helper'));
  END IF;
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'pay_records_role_check'
                AND pg_get_constraintdef(oid) NOT LIKE '%certified_helper%') THEN
    ALTER TABLE pay_records DROP CONSTRAINT pay_records_role_check;
    ALTER TABLE pay_records ADD CONSTRAINT pay_records_role_check CHECK (role IN ('lead', 'co', 'certified_helper'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'assignments_one_per_role'
                    AND indexdef LIKE '%role = ANY%') THEN
    DROP INDEX IF EXISTS assignments_one_per_role;
    CREATE UNIQUE INDEX assignments_one_per_role ON assignments (session_id, role)
      WHERE status = 'assigned' AND role IN ('lead', 'co');
  END IF;
END $$;
CREATE OR REPLACE FUNCTION trg_certified_helper_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  s sessions%ROWTYPE;
  i instructors%ROWTYPE;
  family text;
  types text[];
  most integer;
  others integer;
BEGIN
  SELECT * INTO s FROM sessions WHERE id = NEW.session_id;
  SELECT code INTO family FROM course_families WHERE id = s.course_family_id;
  IF family IS DISTINCT FROM 'IT' THEN
    RAISE EXCEPTION 'A certified helper is only for Instructor Training classes.' USING ERRCODE = 'check_violation';
  END IF;
  IF (TG_OP = 'INSERT' OR OLD.status <> 'assigned') AND (s.status <> 'scheduled' OR s.starts_at <= now()) THEN
    RAISE EXCEPTION 'This class has started or is no longer on.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT * INTO i FROM instructors WHERE id = NEW.instructor_id;
  IF i.status = 'suspended' OR i.source_deleted_at IS NOT NULL OR coalesce(i.removal_status, '') = 'Removed' THEN
    RAISE EXCEPTION 'This person''s instructor record is suspended or removed.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT coalesce(array_agg(t), '{}') INTO types
    FROM app_settings, jsonb_array_elements_text(value) AS t WHERE key = 'certified_helper_cert_types';
  IF NOT EXISTS (SELECT 1 FROM instructor_certs c
                  WHERE c.instructor_id = i.id AND c.cert_type = ANY (types) AND c.expires_on >= s.local_date) THEN
    RAISE EXCEPTION 'A certified helper needs a certification (Adult CPR/AED or higher) that is current on the class date.'
      USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM time_off t WHERE t.instructor_id = i.id AND t.during && s.time_range) THEN
    RAISE EXCEPTION 'This person is away (time off) at that time.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT coalesce((SELECT (value #>> '{}')::integer FROM app_settings WHERE key = 'certified_helper_max'), 2) INTO most;
  SELECT count(*) INTO others FROM assignments
   WHERE session_id = NEW.session_id AND role = 'certified_helper' AND status = 'assigned' AND id IS DISTINCT FROM NEW.id;
  IF others >= most THEN
    RAISE EXCEPTION 'This class already has % certified helper(s), the most it can have.', others
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.source = 'console' AND NOT user_has_permission(NEW.awarded_by_user_id, 'teaching.helper_assign', s.metro_id) THEN
    RAISE EXCEPTION 'You can''t add certified helpers to classes in this city.' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.rate_cents := coalesce(NEW.rate_cents,
                             (SELECT (value #>> '{}')::integer FROM app_settings WHERE key = 'certified_helper_pay_cents'));
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS assignments_certified_helper_rules ON assignments;
CREATE TRIGGER assignments_certified_helper_rules BEFORE INSERT OR UPDATE OF role, status, session_id, instructor_id
  ON assignments FOR EACH ROW WHEN (NEW.role = 'certified_helper' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_certified_helper_rules();

-- 0022: four roles, one per account. If the publish step dropped roles.is_retired, add it back and re-mark the
-- retired roles (they already grant nothing).
ALTER TABLE roles ADD COLUMN IF NOT EXISTS is_retired boolean NOT NULL DEFAULT false;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'trg_user_roles_one_role')
     AND NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'user_roles_one_role') THEN
    CREATE TRIGGER user_roles_one_role BEFORE INSERT ON user_roles
      FOR EACH ROW EXECUTE FUNCTION trg_user_roles_one_role();
  END IF;
END $$;
UPDATE roles SET is_retired = true
 WHERE code IN ('manager', 'operations', 'helper_recruiting', 'location_approver', 'viewer', 'user') AND NOT is_retired
   AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'user_roles_one_role');

-- 0023: the waiting list with a saved card. Columns, checks and indexes the publish step could drop.
UPDATE sessions SET waitlist_limit = 0 WHERE location_type = 'one_instructor' AND waitlist_limit <> 0;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS buyer_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS stripe_customer_id text;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS saved_payment_method_id text;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS saved_card_brand text;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS saved_card_last4 text;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS card_saved_at timestamptz;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS card_livemode boolean;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS setup_checkout_session_id text UNIQUE;
ALTER TABLE waitlist_entries ADD COLUMN IF NOT EXISTS card_problem text;
ALTER TABLE waitlist_offers ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'pay_link';
ALTER TABLE waitlist_offers ADD COLUMN IF NOT EXISTS failure_reason text;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'waitlist_entries_status_check'
                    AND pg_get_constraintdef(oid) LIKE '%card_declined%') THEN
    ALTER TABLE waitlist_entries DROP CONSTRAINT IF EXISTS waitlist_entries_status_check;
    ALTER TABLE waitlist_entries ADD CONSTRAINT waitlist_entries_status_check CHECK (status IN (
      'card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined', 'converted', 'removed', 'left',
      'skipped', 'card_abandoned', 'closed_no_seat'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'waitlist_offers_status_check'
                    AND pg_get_constraintdef(oid) LIKE '%declined%') THEN
    ALTER TABLE waitlist_offers DROP CONSTRAINT IF EXISTS waitlist_offers_status_check;
    ALTER TABLE waitlist_offers ADD CONSTRAINT waitlist_offers_status_check
      CHECK (status IN ('queued', 'sent', 'accepted', 'expired', 'withdrawn', 'declined'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'waitlist_offers_kind_check') THEN
    ALTER TABLE waitlist_offers ADD CONSTRAINT waitlist_offers_kind_check CHECK (kind IN ('pay_link', 'auto_charge'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'waitlist_entries_one_live'
                    AND indexdef LIKE '%card_declined%') THEN
    DROP INDEX IF EXISTS waitlist_entries_one_live;
    CREATE UNIQUE INDEX waitlist_entries_one_live ON waitlist_entries (session_id, email)
      WHERE status IN ('card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_views WHERE viewname = 'waitlist_queue' AND definition LIKE '%card_declined%') THEN
    DROP VIEW IF EXISTS waitlist_queue;
    CREATE VIEW waitlist_queue AS
    SELECT e.*, row_number() OVER (PARTITION BY e.session_id ORDER BY e.joined_at, e.id) AS position
      FROM waitlist_entries e
     WHERE e.status IN ('waiting', 'offered', 'offer_expired', 'card_declined');
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS waitlist_entries_card_pending_idx ON waitlist_entries (status_changed_at)
  WHERE status = 'card_pending';
CREATE OR REPLACE FUNCTION trg_waitlist_limit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_limit integer; v_waiting integer;
BEGIN
  SELECT waitlist_limit INTO v_limit FROM sessions WHERE id = NEW.session_id FOR NO KEY UPDATE;
  SELECT COALESCE(sum(party_size), 0) INTO v_waiting FROM waitlist_entries
   WHERE session_id = NEW.session_id AND status IN ('card_pending', 'waiting', 'offered');
  IF v_waiting > v_limit THEN
    RAISE EXCEPTION 'waitlist for session % is full (% waiting, limit %)', NEW.session_id, v_waiting, v_limit
      USING ERRCODE = 'check_violation', HINT = 'nbc_waitlist_full';
  END IF;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS waitlist_entries_limit ON waitlist_entries;
CREATE CONSTRAINT TRIGGER waitlist_entries_limit
  AFTER INSERT OR UPDATE OF status, party_size, session_id ON waitlist_entries
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.status IN ('card_pending', 'waiting', 'offered'))
  EXECUTE FUNCTION trg_waitlist_limit();
CREATE TABLE IF NOT EXISTS waitlist_entry_people (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  waitlist_entry_id  bigint NOT NULL REFERENCES waitlist_entries (id) ON DELETE CASCADE,
  position           smallint NOT NULL CHECK (position BETWEEN 1 AND 12),
  first_name         text NOT NULL,
  last_name          text NOT NULL,
  email              citext NOT NULL,
  phone_e164         text CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  created_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (waitlist_entry_id, position),
  UNIQUE (waitlist_entry_id, email)
);
CREATE OR REPLACE FUNCTION trg_waitlist_person_same_course() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_months integer; v_family smallint; v_starts timestamptz; v_clash timestamptz; v_course text;
BEGIN
  SELECT (value #>> '{}')::integer INTO v_months FROM app_settings WHERE key = 'same_course_block_months';
  IF COALESCE(v_months, 0) <= 0 THEN
    RETURN NEW;
  END IF;
  SELECT s.course_family_id, s.starts_at, cf.name INTO v_family, v_starts, v_course
    FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id JOIN course_families cf ON cf.id = s.course_family_id
   WHERE w.id = NEW.waitlist_entry_id;
  SELECT s.starts_at INTO v_clash
    FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.attendee_email = NEW.email AND s.course_family_id = v_family
     AND s.starts_at > v_starts - make_interval(months => v_months)
     AND s.starts_at < v_starts + make_interval(months => v_months)
     AND (r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
          OR (r.status = 'pending' AND EXISTS (SELECT 1 FROM seat_holds h WHERE h.id = r.seat_hold_id
                                                 AND h.status = 'active' AND h.expires_at > now())))
   ORDER BY s.starts_at LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'same course within % months: % already has % on %', v_months, NEW.email, v_course,
      to_char(v_clash, 'YYYY-MM-DD') USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS waitlist_entry_people_same_course ON waitlist_entry_people;
CREATE TRIGGER waitlist_entry_people_same_course BEFORE INSERT OR UPDATE OF email ON waitlist_entry_people
  FOR EACH ROW EXECUTE FUNCTION trg_waitlist_person_same_course();

-- 0024: self-service transfers, credit codes and certificate links. What the publish step could drop.
INSERT INTO app_settings (key, value, description) VALUES
  ('transfer_cutoff_hours', '24',
   'Transfers: no move inside this many hours of either class (self-service, or a customer''s request to customer service).'),
  ('self_transfer_days', '14',
   'Self-service transfers: classes starting within this many days are offered.'),
  ('self_transfer_miles', '15',
   'Self-service transfers: classes within this many miles of the booked location are offered.'),
  ('self_transfers_per_seat', '1',
   'Self-service transfers: how many times a student can move one seat themselves (a class NBC cancelled doesn''t count).'),
  ('credit_valid_days', '365',
   'Credit codes: how many days a new credit code can be used.'),
  ('credit_reminder_days', '30',
   'Credit codes: remind the holder of an unused credit this often (in days); 0 sends no reminders.'),
  ('certificate_delay_hours', '24',
   'Certificates: the student''s page shows a delay notice when no certificate link is recorded this many hours after class.'),
  ('class_search_embed_sites', '"*"',
   'Class search on another website: the sites allowed to show it in a frame, separated by spaces (* for any website).')
ON CONFLICT (key) DO NOTHING;

-- Certificate links, and the seat turned into a credit.
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS certificate_url text CHECK (certificate_url ~ '^https://');
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS certificate_recorded_at timestamptz;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'registrations_cancel_reason_code_check'
                    AND pg_get_constraintdef(oid) LIKE '%credit%') THEN
    ALTER TABLE registrations DROP CONSTRAINT IF EXISTS registrations_cancel_reason_code_check;
    ALTER TABLE registrations ADD CONSTRAINT registrations_cancel_reason_code_check CHECK (cancel_reason_code IN (
      'customer_request', 'late_notice', 'late_arrival', 'nbc_low_enrollment', 'nbc_weather', 'nbc_other', 'duplicate',
      'admin', 'credit'));
  END IF;
END $$;

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('booking.credit',     'Bookings', 'Turn a booked seat into a credit code', false),
  ('certificate.record', 'Bookings', 'Record a student''s Red Cross certificate link', false)
ON CONFLICT DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'booking.credit'), ('customer_service', 'certificate.record')
ON CONFLICT DO NOTHING;

-- Credit codes.
CREATE TABLE IF NOT EXISTS credit_codes (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                    text NOT NULL UNIQUE CHECK (code ~ '^NBC-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$'),
  amount_cents            integer NOT NULL CHECK (amount_cents > 0),
  balance_cents           integer NOT NULL CHECK (balance_cents >= 0),
  status                  text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'used', 'void')),
  source_registration_id  bigint UNIQUE REFERENCES registrations (id),
  issued_to_first_name    text NOT NULL,
  issued_to_email         citext NOT NULL,
  via                     text NOT NULL CHECK (via IN ('student', 'staff')),
  issued_by_user_id       bigint REFERENCES user_accounts (id),
  gift_email              citext,
  gift_sent_at            timestamptz,
  expires_at              timestamptz NOT NULL,
  last_reminded_at        timestamptz,
  livemode                boolean NOT NULL,
  void_reason             text,
  voided_at               timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CHECK (balance_cents <= amount_cents),
  CHECK (status <> 'used' OR balance_cents = 0),
  CHECK (status <> 'void' OR voided_at IS NOT NULL),
  CHECK (via <> 'staff' OR issued_by_user_id IS NOT NULL)
);
DROP TRIGGER IF EXISTS credit_codes_set_updated_at ON credit_codes;
CREATE TRIGGER credit_codes_set_updated_at BEFORE UPDATE ON credit_codes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE INDEX IF NOT EXISTS credit_codes_email_idx ON credit_codes (issued_to_email);
CREATE INDEX IF NOT EXISTS credit_codes_reminder_idx ON credit_codes (last_reminded_at) WHERE status = 'active';
COMMENT ON TABLE credit_codes IS '[OWNED] A booked seat turned into credit (0024): a code anyone can use at checkout, worth what the seat paid. The seat is cancelled with reason ''credit''; the money stays with NBC until the code is used.';

CREATE TABLE IF NOT EXISTS credit_redemptions (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  credit_code_id  bigint NOT NULL REFERENCES credit_codes (id),
  order_id        bigint NOT NULL UNIQUE REFERENCES orders (id),
  amount_cents    integer NOT NULL CHECK (amount_cents > 0),
  created_at      timestamptz NOT NULL DEFAULT now(),
  reversed_at     timestamptz
);
CREATE INDEX IF NOT EXISTS credit_redemptions_code_idx ON credit_redemptions (credit_code_id);
COMMENT ON TABLE credit_redemptions IS '[OWNED] A credit code used on an order (0024). Held when the seats are held; given back (reversed_at) when the order lapses or is cancelled unpaid.';

-- A credit is worth at most what its seat has left (paid, less refunds done or on their way), and the seat must have
-- been turned in for it.
CREATE OR REPLACE FUNCTION trg_credit_issue() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r record;
BEGIN
  IF NEW.source_registration_id IS NULL THEN
    RETURN NEW;
  END IF;
  SELECT rg.status, rg.cancel_reason_code, rg.amount_paid_cents - rg.amount_refunded_cents
           - (SELECT coalesce(sum(f.amount_cents), 0) FROM refunds f
               WHERE f.registration_id = rg.id AND f.status IN ('requested', 'approved', 'processing')) AS left_cents
    INTO r FROM registrations rg WHERE rg.id = NEW.source_registration_id;
  IF r.status IS DISTINCT FROM 'cancelled' OR r.cancel_reason_code IS DISTINCT FROM 'credit' THEN
    RAISE EXCEPTION 'credit needs its seat turned in (registration %)', NEW.source_registration_id
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.amount_cents > r.left_cents THEN
    RAISE EXCEPTION 'credit of % is more than the seat has left (%)', NEW.amount_cents, r.left_cents
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS credit_codes_issue ON credit_codes;
CREATE TRIGGER credit_codes_issue BEFORE INSERT ON credit_codes FOR EACH ROW EXECUTE FUNCTION trg_credit_issue();

-- Using a code takes its amount off the balance; it must be active, unexpired and have enough left.
CREATE OR REPLACE FUNCTION trg_credit_redeem() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c record;
BEGIN
  SELECT id, status, balance_cents, expires_at INTO c FROM credit_codes WHERE id = NEW.credit_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'credit code % is not active', NEW.credit_code_id USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.amount_cents > c.balance_cents THEN
    RAISE EXCEPTION 'credit code % has % left, not %', NEW.credit_code_id, c.balance_cents, NEW.amount_cents
      USING ERRCODE = 'check_violation';
  END IF;
  UPDATE credit_codes SET balance_cents = balance_cents - NEW.amount_cents,
         status = CASE WHEN balance_cents - NEW.amount_cents = 0 THEN 'used' ELSE status END, updated_at = now()
   WHERE id = c.id;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS credit_redemptions_redeem ON credit_redemptions;
CREATE TRIGGER credit_redemptions_redeem BEFORE INSERT ON credit_redemptions
  FOR EACH ROW EXECUTE FUNCTION trg_credit_redeem();

-- Giving a held amount back.
CREATE OR REPLACE FUNCTION trg_credit_reverse() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_codes SET balance_cents = balance_cents + OLD.amount_cents,
         status = CASE WHEN status = 'used' THEN 'active' ELSE status END, updated_at = now()
   WHERE id = OLD.credit_code_id;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS credit_redemptions_reverse ON credit_redemptions;
CREATE TRIGGER credit_redemptions_reverse BEFORE UPDATE OF reversed_at ON credit_redemptions
  FOR EACH ROW WHEN (OLD.reversed_at IS NULL AND NEW.reversed_at IS NOT NULL)
  EXECUTE FUNCTION trg_credit_reverse();

-- An order that lapses or is cancelled before it's paid gives its credit back.
CREATE OR REPLACE FUNCTION trg_order_releases_credit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_redemptions SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS orders_release_credit ON orders;
CREATE TRIGGER orders_release_credit AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_credit();

-- The 24-hour rule and the self-service limit on transfers.
CREATE OR REPLACE FUNCTION trg_transfer_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_hours integer; v_limit integer; v_to timestamptz; v_from timestamptz; v_used integer;
BEGIN
  IF NEW.via <> 'customer_link' AND NEW.reason <> 'customer_request' THEN
    RETURN NEW;                       -- NBC moved or cancelled the class, or a correction
  END IF;
  SELECT coalesce((value #>> '{}')::integer, 24) INTO v_hours FROM app_settings WHERE key = 'transfer_cutoff_hours';
  v_hours := coalesce(v_hours, 24);
  SELECT starts_at INTO v_to FROM sessions WHERE id = NEW.to_session_id;
  SELECT starts_at INTO v_from FROM sessions WHERE id = NEW.from_session_id;
  IF v_to <= now() THEN
    RETURN NEW;                       -- history: the seat's class already happened (imported or practice records)
  END IF;
  IF v_to < now() + make_interval(hours => v_hours) THEN
    RAISE EXCEPTION 'transfer inside % hours: the new class starts too soon', v_hours USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.reason = 'customer_request' AND v_from < now() + make_interval(hours => v_hours) THEN
    RAISE EXCEPTION 'transfer inside % hours: the booked class starts too soon', v_hours
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.via = 'customer_link' AND NEW.reason = 'customer_request' THEN
    SELECT coalesce((value #>> '{}')::integer, 1) INTO v_limit FROM app_settings WHERE key = 'self_transfers_per_seat';
    SELECT count(*) INTO v_used FROM registration_transfers
     WHERE registration_id = NEW.registration_id AND via = 'customer_link' AND reason = 'customer_request';
    IF v_used >= coalesce(v_limit, 1) THEN
      RAISE EXCEPTION 'self-service transfers used up for registration %', NEW.registration_id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS registration_transfers_rules ON registration_transfers;
CREATE TRIGGER registration_transfers_rules BEFORE INSERT ON registration_transfers
  FOR EACH ROW EXECUTE FUNCTION trg_transfer_rules();

-- 0025: team alerts, confirm reminders, Airtable write-back, Enrollware history. What the publish step could drop.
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
  ('history.view',   'Bookings',  'See a student''s Enrollware history', false)
ON CONFLICT DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'alerts.view'), ('customer_service', 'history.view')
ON CONFLICT DO NOTHING;

-- Confirm reminders on each assignment.
ALTER TABLE assignments ADD COLUMN IF NOT EXISTS confirm_reminders_sent integer NOT NULL DEFAULT 0
  CHECK (confirm_reminders_sent >= 0);
ALTER TABLE assignments ADD COLUMN IF NOT EXISTS last_confirm_reminder_at timestamptz;

-- What happened to an approved availability change in Airtable.
ALTER TABLE instructor_requests ADD COLUMN IF NOT EXISTS airtable_written_at timestamptz;
ALTER TABLE instructor_requests ADD COLUMN IF NOT EXISTS airtable_problem text;

-- Team alerts.
CREATE TABLE IF NOT EXISTS team_alerts (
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
CREATE INDEX IF NOT EXISTS team_alerts_open_idx ON team_alerts (desk, created_at) WHERE handled_at IS NULL;
COMMENT ON TABLE team_alerts IS '[OWNED] Something a desk must act on, raised once by the engine (dedupe_key); the Ops Hub shows it on the desk and marks it handled (0025).';

-- Enrollware's history.
CREATE TABLE IF NOT EXISTS enrollware_name_maps (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind           text NOT NULL CHECK (kind IN ('course', 'location')),
  enrollware_name text NOT NULL CHECK (length(trim(enrollware_name)) > 0),
  maps_to        text NOT NULL CHECK (length(trim(maps_to)) > 0),
  loaded_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  loaded_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, enrollware_name)
);
COMMENT ON TABLE enrollware_name_maps IS 'Enrollware course and location names and what they are called here (Bre''s mapping files), used by the Enrollware imports (0025).';

CREATE TABLE IF NOT EXISTS enrollware_history_imports (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  file_name           text NOT NULL,
  rows_total          integer NOT NULL CHECK (rows_total >= 0),
  summary             jsonb NOT NULL DEFAULT '{}',
  imported_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE enrollware_history_imports IS 'Each Enrollware export loaded as history, and what came of it (0025).';

CREATE TABLE IF NOT EXISTS enrollware_history_classes (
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
CREATE INDEX IF NOT EXISTS enrollware_history_classes_when_idx ON enrollware_history_classes (starts_local);
COMMENT ON TABLE enrollware_history_classes IS '[COPY] A class as Enrollware had it (0025): kept for history and the cross-check; session_id is the matching class here when there is one. Enrollware is retired, so nothing changes it but a newer export.';

CREATE TABLE IF NOT EXISTS enrollware_history_seats (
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
CREATE INDEX IF NOT EXISTS enrollware_history_seats_email_idx ON enrollware_history_seats (email);
CREATE INDEX IF NOT EXISTS enrollware_history_seats_class_idx ON enrollware_history_seats (class_id);
COMMENT ON TABLE enrollware_history_seats IS '[COPY] A student''s registration as Enrollware had it (0025), with its Enrollware status. The customer history the Ops Hub shows; never a seat here.';


-- 0026: staff groups, alert routing, class changes, helper-instructor timing, desk settings, birth dates.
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
  ('co_instructor_min_enrollment', '{"BLS": 10, "FA_CPR_AED": 13}',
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
  ('class.change',    'Classes',   'Replace a class with another (students accept the new one)', false)
ON CONFLICT DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'class.change')
ON CONFLICT DO NOTHING;

-- Staff groups.
CREATE TABLE IF NOT EXISTS staff_groups (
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
  ('refund_approvers', 'Refund approvers', 'While anyone is listed, only they approve refunds (Celine).', 5)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS staff_group_members (
  group_code        text NOT NULL REFERENCES staff_groups (code),
  user_account_id   bigint NOT NULL REFERENCES user_accounts (id),
  added_by_user_id  bigint REFERENCES user_accounts (id),
  added_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (group_code, user_account_id)
);
COMMENT ON TABLE staff_group_members IS '[OWNED] Who is in each staff group (0026), set from the Ops Hub''s settings page.';

-- Which group gets each kind of alert, and how.
CREATE TABLE IF NOT EXISTS alert_routes (
  kind                text PRIMARY KEY,
  group_code          text NOT NULL REFERENCES staff_groups (code),
  urgent              boolean NOT NULL DEFAULT false,     -- also posted to Microsoft Teams
  email               boolean NOT NULL DEFAULT true,      -- each member emailed (through GHL)
  updated_by_user_id  bigint REFERENCES user_accounts (id),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
DROP TRIGGER IF EXISTS alert_routes_set_updated_at ON alert_routes;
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
  ('co_instructor_released', 'vendor_relations', false, true),
  ('class_change_low_moves', 'customer_service', false, true),
  ('roster_note', 'class_processing', false, true)
ON CONFLICT DO NOTHING;


ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped',
  'roster_missing', 'instructor_drop_after_hours', 'class_cancelled_location', 'co_instructor_released',
  'class_change_low_moves', 'roster_note'));
ALTER TABLE team_alerts DROP CONSTRAINT IF EXISTS team_alerts_desk_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_desk_check CHECK (desk IN (
  'vendor_relations', 'customer_service', 'va_manager', 'class_processing'));

-- While Refund approvers has members, only they (and a Superadmin, 0029) approve a refund that needs approval.
CREATE OR REPLACE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id)
     AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                      WHERE ur.user_account_id = NEW.approved_by_user_id AND ur.revoked_at IS NULL
                        AND ro.grants_all) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS refunds_approver_group ON refunds;
CREATE TRIGGER refunds_approver_group BEFORE INSERT OR UPDATE OF approved_by_user_id ON refunds
  FOR EACH ROW WHEN (NEW.requires_manager_approval)
  EXECUTE FUNCTION trg_refund_approver_group();

ALTER TABLE assignments ADD COLUMN IF NOT EXISTS unassign_reported_at timestamptz;
ALTER TABLE assignments ADD COLUMN IF NOT EXISTS unassign_reported_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS cancel_notified_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS co_cancelled_at timestamptz;

-- A helper instructor is never added inside co_instructor_no_add_hours of class (an Airtable sync is left alone),
-- and one secured opens the class up to the room's maximum.
CREATE OR REPLACE FUNCTION trg_co_instructor_timing() RETURNS trigger LANGUAGE plpgsql AS $$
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
DROP TRIGGER IF EXISTS assignments_co_timing ON assignments;
CREATE TRIGGER assignments_co_timing BEFORE INSERT ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_timing();

CREATE OR REPLACE FUNCTION trg_co_instructor_opens_room() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE sessions SET capacity = room_max_student_count, capacity_basis = 'co_instructor', co_cancelled_at = NULL
   WHERE id = NEW.session_id AND location_type = 'co_instructor' AND status = 'scheduled'
     AND (capacity_basis <> 'co_instructor' OR capacity < room_max_student_count);
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS assignments_co_opens_room ON assignments;
CREATE TRIGGER assignments_co_opens_room AFTER INSERT OR UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_opens_room();

-- A helper instructor leaving (released, removed) takes the extra seats away again, never below the seats taken.
CREATE OR REPLACE FUNCTION trg_co_instructor_leaves() RETURNS trigger LANGUAGE plpgsql AS $$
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
DROP TRIGGER IF EXISTS assignments_co_leaves ON assignments;
CREATE TRIGGER assignments_co_leaves AFTER UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND OLD.status = 'assigned' AND NEW.status <> 'assigned')
  EXECUTE FUNCTION trg_co_instructor_leaves();

ALTER TABLE action_tokens DROP CONSTRAINT IF EXISTS action_tokens_purpose_check;
ALTER TABLE action_tokens ADD CONSTRAINT action_tokens_purpose_check CHECK (purpose IN (
  'sign_in_link', 'waitlist_offer', 'rebook_choice', 'phone_checkout', 'account_invite', 'class_change'));

CREATE TABLE IF NOT EXISTS class_changes (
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

CREATE TABLE IF NOT EXISTS class_change_seats (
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
CREATE INDEX IF NOT EXISTS class_change_seats_registration_idx ON class_change_seats (registration_id);
COMMENT ON TABLE class_change_seats IS '[OWNED] Each student''s answer to a class change: waiting, accepted (moved), declined, or moved by staff (0026).';

DROP TRIGGER IF EXISTS class_change_seats_set_updated_at ON class_change_seats;
CREATE TRIGGER class_change_seats_set_updated_at BEFORE UPDATE ON class_change_seats
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

ALTER TABLE registrations ADD COLUMN IF NOT EXISTS attendee_birth_date date
  CHECK (attendee_birth_date IS NULL OR attendee_birth_date BETWEEN DATE '1900-01-01' AND DATE '2100-01-01');


-- 0027: corporate codes.
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('corporate.manage', 'Payments', 'Make corporate codes, add seats, see who used them', false)
ON CONFLICT DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'corporate.manage')
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS corporate_codes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                text NOT NULL UNIQUE CHECK (code ~ '^NBC-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$'),
  company_name        text NOT NULL CHECK (length(trim(company_name)) > 0),
  poc_user_id         bigint NOT NULL REFERENCES user_accounts (id),
  seats_total         integer NOT NULL CHECK (seats_total > 0 AND seats_total <= 5000),
  course_family_ids   bigint[] NOT NULL DEFAULT '{}',       -- empty: any course
  expires_at          timestamptz NOT NULL,
  status              text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'void')),
  livemode            boolean NOT NULL,
  note                text,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  voided_at           timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (status <> 'void' OR voided_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS corporate_codes_poc_idx ON corporate_codes (poc_user_id);
COMMENT ON TABLE corporate_codes IS '[OWNED] Seats bought by a company, usable at checkout by anyone with the code until expires_at, for the courses listed (0027).';
DROP TRIGGER IF EXISTS corporate_codes_set_updated_at ON corporate_codes;
CREATE TRIGGER corporate_codes_set_updated_at BEFORE UPDATE ON corporate_codes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TABLE IF NOT EXISTS corporate_code_uses (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  corporate_code_id   bigint NOT NULL REFERENCES corporate_codes (id),
  registration_id     bigint NOT NULL UNIQUE REFERENCES registrations (id),
  order_id            bigint NOT NULL REFERENCES orders (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  reversed_at         timestamptz
);
CREATE INDEX IF NOT EXISTS corporate_code_uses_code_idx ON corporate_code_uses (corporate_code_id) WHERE reversed_at IS NULL;
COMMENT ON TABLE corporate_code_uses IS '[LEDGER] Each seat a corporate code paid for; reversed_at when its order lapsed (0027).';

-- A seat taken from a code: the code is live, the course is allowed, and a seat is left.
CREATE OR REPLACE FUNCTION trg_corporate_code_use() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  c corporate_codes%ROWTYPE;
  v_family bigint;
  v_used integer;
BEGIN
  SELECT * INTO c FROM corporate_codes WHERE id = NEW.corporate_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'corporate code % is not active', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT s.course_family_id INTO v_family FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.id = NEW.registration_id;
  IF cardinality(c.course_family_ids) > 0 AND NOT (v_family = ANY (c.course_family_ids)) THEN
    RAISE EXCEPTION 'corporate code % does not cover this course', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT count(*) INTO v_used FROM corporate_code_uses WHERE corporate_code_id = c.id AND reversed_at IS NULL;
  IF v_used >= c.seats_total THEN
    RAISE EXCEPTION 'corporate code % has no seats left', c.code USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS corporate_code_uses_check ON corporate_code_uses;
CREATE TRIGGER corporate_code_uses_check BEFORE INSERT ON corporate_code_uses
  FOR EACH ROW EXECUTE FUNCTION trg_corporate_code_use();

-- An order that lapses or is cancelled before it's paid gives its seats back.
CREATE OR REPLACE FUNCTION trg_order_releases_corporate_seats() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE corporate_code_uses SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS orders_release_corporate_seats ON orders;
CREATE TRIGGER orders_release_corporate_seats AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_corporate_seats();

-- One code generator: a code is never both a credit code and a corporate code.
CREATE OR REPLACE FUNCTION trg_code_not_taken() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (TG_TABLE_NAME = 'credit_codes' AND EXISTS (SELECT 1 FROM corporate_codes WHERE code = NEW.code))
     OR (TG_TABLE_NAME = 'corporate_codes' AND EXISTS (SELECT 1 FROM credit_codes WHERE code = NEW.code)) THEN
    RAISE EXCEPTION 'code % is already taken', NEW.code USING ERRCODE = 'unique_violation';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS credit_codes_code_not_taken ON credit_codes;
CREATE TRIGGER credit_codes_code_not_taken BEFORE INSERT ON credit_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();
DROP TRIGGER IF EXISTS corporate_codes_code_not_taken ON corporate_codes;
CREATE TRIGGER corporate_codes_code_not_taken BEFORE INSERT ON corporate_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();

-- 0028 (12/29). INSTRUCTOR PORTAL: only active 1099 instructors can sign in to the instructor portal.
-- Airtable's Instructors table is the source: STATUS Active and Employment Type including 1099, still in Airtable.
-- Everyone else with an instructor account is deactivated (reason 'not_active_1099'), and comes back by itself
-- when Airtable makes them active 1099 again. Staff accounts linked to an instructor record are left alone.

ALTER TABLE instructors
  ADD COLUMN IF NOT EXISTS portal_eligible boolean GENERATED ALWAYS AS
    (status = 'active' AND '1099' = ANY (employment_types) AND source_deleted_at IS NULL) STORED;
COMMENT ON COLUMN instructors.portal_eligible IS
  'Active in Airtable, Employment Type 1099, still in Airtable: may sign in to the instructor portal (0028).';

ALTER TABLE user_accounts
  ADD COLUMN IF NOT EXISTS deactivated_reason text CHECK (deactivated_reason IN ('not_active_1099'));
COMMENT ON COLUMN user_accounts.deactivated_reason IS
  'Why the database deactivated the account: not_active_1099 = an instructor who is not active 1099 in Airtable (0028).';

-- Is this account an instructor-only account (no staff role)?
CREATE OR REPLACE FUNCTION is_instructor_only_account(p_user bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code = 'instructor' AND revoked_at IS NULL)
     AND NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code IN ('admin', 'customer_service')
                                                AND revoked_at IS NULL)
$$;

-- Apply the rule to one instructor's account.
CREATE OR REPLACE FUNCTION apply_instructor_portal_rule() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.user_account_id IS NULL OR NOT is_instructor_only_account(NEW.user_account_id) THEN
    RETURN NULL;
  END IF;
  IF NEW.portal_eligible THEN
    UPDATE user_accounts SET status = 'active', deactivated_reason = NULL, updated_at = now()
     WHERE id = NEW.user_account_id AND status = 'deactivated' AND deactivated_reason = 'not_active_1099';
  ELSE
    UPDATE user_accounts SET status = 'deactivated', deactivated_reason = 'not_active_1099', updated_at = now()
     WHERE id = NEW.user_account_id AND status IN ('active', 'invited');
  END IF;
  RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_instructor_portal_rule ON instructors;
CREATE TRIGGER trg_instructor_portal_rule
  AFTER INSERT OR UPDATE OF status, employment_types, source_deleted_at, user_account_id ON instructors
  FOR EACH ROW EXECUTE FUNCTION apply_instructor_portal_rule();

-- Refuse to switch an instructor-only account back on while its instructor isn't active 1099.
CREATE OR REPLACE FUNCTION refuse_ineligible_instructor_account() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'active' AND OLD.status IS DISTINCT FROM 'active' AND is_instructor_only_account(NEW.id)
     AND EXISTS (SELECT 1 FROM instructors i WHERE i.user_account_id = NEW.id AND NOT i.portal_eligible) THEN
    RAISE EXCEPTION 'only active 1099 instructors can sign in: this instructor is not Active with Employment Type 1099 in Airtable'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'active' THEN
    NEW.deactivated_reason := NULL;
  END IF;
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_refuse_ineligible_instructor_account ON user_accounts;
CREATE TRIGGER trg_refuse_ineligible_instructor_account
  BEFORE UPDATE OF status ON user_accounts
  FOR EACH ROW EXECUTE FUNCTION refuse_ineligible_instructor_account();

-- 0030: an add-on's course limited to one format (blended or classroom)
ALTER TABLE addon_courses ADD COLUMN IF NOT EXISTS delivery_mode text;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'addon_courses'::regclass
                    AND conname = 'addon_courses_delivery_mode_check') THEN
    ALTER TABLE addon_courses ADD CONSTRAINT addon_courses_delivery_mode_check
      CHECK (delivery_mode IN ('blended', 'classroom'));
  END IF;
END $$;
INSERT INTO app_settings (key, value, description) VALUES
  ('bring_a_friend_courses', '["FA_CPR_AED", "BLS"]',
   'Bring a Friend: the courses (by code) it''s offered with. As on Enrollware: not Instructor Training.')
ON CONFLICT (key) DO NOTHING;

-- 0031: the Ops Hub's service role; Customer service staff switched off as ops_hub_staff
ALTER TABLE roles ADD COLUMN IF NOT EXISTS is_service boolean NOT NULL DEFAULT false;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'user_accounts'::regclass
                    AND conname = 'user_accounts_deactivated_reason_check'
                    AND pg_get_constraintdef(oid) LIKE '%ops_hub_staff%') THEN
    ALTER TABLE user_accounts DROP CONSTRAINT IF EXISTS user_accounts_deactivated_reason_check;
    ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_deactivated_reason_check
      CHECK (deactivated_reason IN ('not_active_1099', 'ops_hub_staff'));
  END IF;
END $$;
CREATE OR REPLACE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id)
     AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                      WHERE ur.user_account_id = NEW.approved_by_user_id AND ur.revoked_at IS NULL
                        AND (ro.grants_all OR ro.is_service)) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $fn$;

-- 0032: staff alerts come from the Ops Hub
INSERT INTO app_settings (key, value, description) VALUES
  ('engine_staff_alerts', 'false',
   'Staff alerts: the engine also emails the group and posts urgent ones to Teams (off: the Ops Hub sends them; '
   'the engine only records them).')
ON CONFLICT (key) DO NOTHING;

-- 0033: virtual classes
ALTER TABLE metros ADD COLUMN IF NOT EXISTS is_virtual boolean NOT NULL DEFAULT false;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS is_virtual boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX IF NOT EXISTS metros_one_virtual ON metros ((true)) WHERE is_virtual;
CREATE UNIQUE INDEX IF NOT EXISTS sites_one_virtual ON sites ((true)) WHERE is_virtual;
ALTER TABLE session_private_details ADD COLUMN IF NOT EXISTS join_url text;
ALTER TABLE session_private_details ADD COLUMN IF NOT EXISTS join_notes text;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS virtual_kit text;
ALTER TABLE addons ADD COLUMN IF NOT EXISTS books_virtual_course text;
ALTER TABLE order_addons ADD COLUMN IF NOT EXISTS session_id bigint REFERENCES sessions (id);
ALTER TABLE order_addons ADD COLUMN IF NOT EXISTS registration_made_id bigint REFERENCES registrations (id);
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['products', 'sessions', 'booking_questions', 'addon_courses'] LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = t::regclass AND conname = t || '_delivery_mode_check'
                      AND pg_get_constraintdef(oid) LIKE '%virtual%') THEN
      EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', t, t || '_delivery_mode_check');
      EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (delivery_mode IN (''blended'', ''classroom'', ''virtual''))',
                     t, t || '_delivery_mode_check');
    END IF;
  END LOOP;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'session_private_details'::regclass
                    AND conname = 'session_private_details_join_url_check') THEN
    ALTER TABLE session_private_details ADD CONSTRAINT session_private_details_join_url_check
      CHECK (join_url ~ '^https://[^\s]+$');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'registrations'::regclass
                    AND conname = 'registrations_virtual_kit_check') THEN
    ALTER TABLE registrations ADD CONSTRAINT registrations_virtual_kit_check CHECK (virtual_kit IN ('bought', 'own'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'sessions_no_room_overlap'
                    AND pg_get_constraintdef(oid) LIKE '%virtual%') THEN
    ALTER TABLE sessions DROP CONSTRAINT IF EXISTS sessions_no_room_overlap;
    ALTER TABLE sessions ADD CONSTRAINT sessions_no_room_overlap
      EXCLUDE USING gist (room_id WITH =, time_range WITH &&) WHERE (status <> 'cancelled' AND delivery_mode <> 'virtual');
  END IF;
END $$;
CREATE OR REPLACE FUNCTION trg_session_virtual_site() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF (NEW.delivery_mode = 'virtual') IS DISTINCT FROM (SELECT is_virtual FROM sites WHERE id = NEW.site_id) THEN
    RAISE EXCEPTION 'a virtual class must be on the online location, and only a virtual class can be (session %)',
      NEW.id USING ERRCODE = 'check_violation', HINT = 'nbc_virtual_site';
  END IF;
  RETURN NEW;
END $fn$;
DROP TRIGGER IF EXISTS sessions_virtual_site ON sessions;
CREATE TRIGGER sessions_virtual_site BEFORE INSERT OR UPDATE OF site_id, delivery_mode ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_virtual_site();

-- 0034: the class-day checklist and Finalize the Class
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS roster_verified_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS class_over_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS finalized_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS finalized_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS class_notes text;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS finalize_review jsonb NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS sessions_finalized_idx ON sessions (finalized_at) WHERE finalized_at IS NOT NULL;
CREATE OR REPLACE FUNCTION trg_session_finalize_complete() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE missing text;
BEGIN
  IF NEW.finalized_at IS NULL OR OLD.finalized_at IS NOT NULL THEN
    RETURN NEW;
  END IF;
  IF NEW.roster_verified_at IS NULL OR NEW.class_over_at IS NULL THEN
    missing := 'the roster isn''t verified, or the class isn''t marked over';
  ELSIF coalesce((NEW.finalize_review ->> 'delivered')::boolean, false) IS NOT TRUE
     OR coalesce((NEW.finalize_review ->> 'roster')::boolean, false) IS NOT TRUE
     OR coalesce((NEW.finalize_review ->> 'graded')::boolean, false) IS NOT TRUE THEN
    missing := 'a review box isn''t ticked';
  ELSIF EXISTS (SELECT 1 FROM registrations WHERE session_id = NEW.id AND status IN ('confirmed', 'awaiting_payment')) THEN
    missing := 'a student has no grade (Complete or No show)';
  ELSIF NEW.delivery_mode <> 'virtual' AND EXISTS (
          SELECT 1 FROM registrations r WHERE r.session_id = NEW.id AND r.status = 'completed'
             AND NOT EXISTS (SELECT 1 FROM roster_signatures s WHERE s.registration_id = r.id)) THEN
    missing := 'a student marked Complete hasn''t signed the roster';
  END IF;
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'class % can''t be finalized: %', NEW.id, missing
      USING ERRCODE = 'check_violation', HINT = 'nbc_finalize_incomplete';
  END IF;
  RETURN NEW;
END $fn$;
DROP TRIGGER IF EXISTS sessions_finalize_complete ON sessions;
CREATE TRIGGER sessions_finalize_complete BEFORE UPDATE OF finalized_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_finalize_complete();

-- 0036: temporary passwords.
ALTER TABLE user_identities ADD COLUMN IF NOT EXISTS must_change boolean NOT NULL DEFAULT false;

-- 0037: online booking closes before class day.
INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_online_close_hours', '5',
   'Online booking closes this many hours before a class starts (0 = sells online until it starts). Customer service can still book by phone until the class starts.'),
  ('bring_a_friend_max_friends', '2',
   'Bring a Friend: how many friends one booking can add (each at the Bring a Friend price).'),
  ('self_service_credit_enabled', 'false',
   'Students can turn a seat into a credit code from their booking page. Off until after launch (Phase 2): the page says the option isn''t available yet; the team can still issue credits.'),
  ('business_booking_min_seats', '2',
   'A business booking is for at least this many seats; an individual books one seat (plus Bring a Friend).'),
  ('online_courses', '[]',
   'The online-only courses listed under "Online (non-certification)" in the class search: a list of {"name", "note", "price_cents", "url"}.')
ON CONFLICT (key) DO NOTHING;
DELETE FROM app_settings WHERE key = 'checkout_online_close_days';
CREATE OR REPLACE FUNCTION online_sales_close(p_starts timestamptz, p_tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN h.hours <= 0 THEN NULL ELSE p_starts - make_interval(hours => h.hours) END
    FROM (SELECT coalesce((SELECT CASE WHEN jsonb_typeof(value) = 'number' THEN (value #>> '{}')::int END
                             FROM app_settings WHERE key = 'checkout_online_close_hours'), 5) AS hours) h
$$;
COMMENT ON FUNCTION online_sales_close(timestamptz, text) IS 'When online booking closes for a class starting at p_starts (checkout_online_close_hours before it; NULL = until it starts) (0037, hours since 0039).';

CREATE OR REPLACE FUNCTION trg_session_sales_close() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.sales_close_at := online_sales_close(NEW.starts_at, NEW.time_zone);
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS sessions_sales_close ON sessions;
CREATE TRIGGER sessions_sales_close BEFORE INSERT OR UPDATE OF starts_at, time_zone, sales_close_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_sales_close();

-- Changing the setting moves every class that hasn't started.
CREATE OR REPLACE FUNCTION trg_online_close_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.key = 'checkout_online_close_hours' AND NEW.value IS DISTINCT FROM OLD.value THEN
    UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now();     -- the sessions trigger recomputes it
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS app_settings_online_close ON app_settings;
CREATE TRIGGER app_settings_online_close AFTER UPDATE OF value ON app_settings
  FOR EACH ROW EXECUTE FUNCTION trg_online_close_setting();
CREATE OR REPLACE FUNCTION trg_hold_requires_live_session() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s record;
BEGIN
  SELECT se.status, se.is_published, se.starts_at, se.sales_close_at, m.booking_system
    INTO s
    FROM sessions se JOIN metros m ON m.id = se.metro_id
   WHERE se.id = NEW.session_id;
  IF s.status <> 'scheduled' OR s.booking_system <> 'engine' OR s.starts_at <= now() THEN
    RAISE EXCEPTION 'session % is not open for booking (status %, metro on %)',
      NEW.session_id, s.status, s.booking_system USING ERRCODE = 'check_violation';
  END IF;
  -- Public and phone sales also need the publish flag; website checkouts also need an open sales window (0037).
  -- (Waitlist offers run to the waitlist cut-off; invoice registrations skip holds.)
  IF TG_TABLE_NAME = 'seat_holds' THEN
    IF (NEW.kind IN ('checkout', 'phone_link') AND NOT s.is_published)
       OR (NEW.kind = 'checkout' AND s.sales_close_at IS NOT NULL AND now() >= s.sales_close_at) THEN
      RAISE EXCEPTION 'session % is not on sale', NEW.session_id USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;

-- 0039: individual or business bookings.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS booking_type text NOT NULL DEFAULT 'individual' CHECK (booking_type IN ('individual', 'business'));
ALTER TABLE orders ADD COLUMN IF NOT EXISTS business_name text CHECK (business_name IS NULL OR length(trim(business_name)) BETWEEN 1 AND 200);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS business_website text CHECK (business_website IS NULL OR length(business_website) <= 300);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS business_employees text CHECK (business_employees IS NULL OR business_employees IN ('1-10', '11-50', '51-200', '201-500', '500+'));
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'orders_business_named') THEN
    ALTER TABLE orders ADD CONSTRAINT orders_business_named CHECK (booking_type <> 'business' OR business_name IS NOT NULL);
  END IF;
END $$;

-- 0040: SC- and BC- code prefixes, and a lapsed order gives a discount code's use back.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'credit_codes_code_check'
                    AND pg_get_constraintdef(oid) LIKE '%(NBC|SC)%') THEN
    ALTER TABLE credit_codes DROP CONSTRAINT IF EXISTS credit_codes_code_check;
    ALTER TABLE credit_codes ADD CONSTRAINT credit_codes_code_check
      CHECK (code ~ '^(NBC|SC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'corporate_codes_code_check'
                    AND pg_get_constraintdef(oid) LIKE '%(NBC|BC)%') THEN
    ALTER TABLE corporate_codes DROP CONSTRAINT IF EXISTS corporate_codes_code_check;
    ALTER TABLE corporate_codes ADD CONSTRAINT corporate_codes_code_check
      CHECK (code ~ '^(NBC|BC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$');
  END IF;
  IF to_regclass('discount_code_uses') IS NOT NULL
     AND to_regprocedure('trg_order_releases_discount()') IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'orders_release_discount') THEN
    CREATE TRIGGER orders_release_discount AFTER UPDATE OF status ON orders
      FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
      EXECUTE FUNCTION trg_order_releases_discount();
  END IF;
END $$;

-- 0041: mailing address on orders, follow-up questions, Stripe ids on discount codes.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS mail_line1 text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS mail_line2 text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS mail_city text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS mail_state text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS mail_zip text;
ALTER TABLE booking_questions ADD COLUMN IF NOT EXISTS follow_up text;
ALTER TABLE discount_codes ADD COLUMN IF NOT EXISTS stripe_coupon_id text;
ALTER TABLE discount_codes ADD COLUMN IF NOT EXISTS stripe_promotion_code_id text;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'orders_mail_state') THEN
    ALTER TABLE orders ADD CONSTRAINT orders_mail_state CHECK (mail_state IS NULL OR mail_state ~ '^[A-Z]{2}$');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'orders_mail_zip') THEN
    ALTER TABLE orders ADD CONSTRAINT orders_mail_zip CHECK (mail_zip IS NULL OR mail_zip ~ '^[0-9]{5}(-[0-9]{4})?$');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'booking_questions_follow_up') THEN
    ALTER TABLE booking_questions ADD CONSTRAINT booking_questions_follow_up
      CHECK (follow_up IS NULL OR (follow_up = 'contact' AND kind = 'yes_no'));
  END IF;
END $$;

-- 0042: NBC's shared Zoom room for online classes.
INSERT INTO app_settings (key, value, description) VALUES
  ('virtual_join_url', '""',
   'Online classes: the Zoom link students get when their class has no link of its own (NBC''s shared Zoom room, as Enrollware sent it). Blank: they get the how-to-join text until the instructor adds a link.')
ON CONFLICT (key) DO NOTHING;

-- 0043: birth month and year on the account; the business seat caps and the instructor renewal code.
ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS birth_year smallint;
ALTER TABLE user_accounts ADD COLUMN IF NOT EXISTS birth_month smallint;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'user_accounts_birth_year') THEN
    ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_birth_year CHECK (birth_year BETWEEN 1900 AND 2100);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'user_accounts_birth_month') THEN
    ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_birth_month CHECK (birth_month BETWEEN 1 AND 12);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'user_accounts_birth_both') THEN
    ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_birth_both CHECK ((birth_year IS NULL) = (birth_month IS NULL));
  END IF;
END $$;
INSERT INTO app_settings (key, value, description) VALUES
  ('business_booking_max_seats_bls', '9', 'A business can book up to this many BLS seats online.'),
  ('instructor_renewal_promo_code', '"DC-NBCVNDR"',
   'The promo code shown on the instructor dashboard for renewing their base certification (Enrollware''s NBCVNDR: 40% off for active NBC vendors and 1099 instructors). Empty: not shown.')
ON CONFLICT (key) DO NOTHING;
INSERT INTO app_settings (key, value, description) VALUES
  ('class_change_min_students', '3',
   'A class changed to a new date or time: when fewer than this many of its students move to the new class (or the course''s own minimum, if higher), the team is told to cancel the new class.')
ON CONFLICT (key) DO NOTHING;

-- 0044: the per-student roster note (held from certificate processing until resolved) and its list of options.
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note text;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note_detail text;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note_at timestamptz;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note_resolved_at timestamptz;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS roster_note_resolved_by_user_id bigint REFERENCES user_accounts (id);
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'registrations_roster_note_shape') THEN
    ALTER TABLE registrations ADD CONSTRAINT registrations_roster_note_shape CHECK (
      (roster_note IS NULL OR length(trim(roster_note)) BETWEEN 1 AND 200)
      AND (roster_note_detail IS NULL OR (roster_note IS NOT NULL AND length(roster_note_detail) <= 1000))
      AND ((roster_note IS NULL) = (roster_note_at IS NULL))
      AND ((roster_note_resolved_at IS NULL) = (roster_note_resolved_by_user_id IS NULL))
      AND (roster_note_resolved_at IS NULL OR roster_note IS NOT NULL));
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS registrations_roster_note_held_idx ON registrations (session_id)
  WHERE roster_note IS NOT NULL AND roster_note_resolved_at IS NULL;
INSERT INTO app_settings (key, value, description) VALUES
  ('roster_note_options',
   '["Left early: count as a no show", "Stayed and wants Pediatric added", "Left early: wants Adult only", "Other (explain in the details)"]',
   'Roster: the notes an instructor can pick for a student, one per line. A student with a note is held from certificate processing until the office resolves it. Starter list from the 12/30 meeting examples; Bre''s final list replaces it.')
ON CONFLICT (key) DO NOTHING;
