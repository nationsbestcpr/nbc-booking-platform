-- 0013: Instructor bids. Instructors request open classes in their portal; NBC chooses who teaches.
--
-- Airtable's ASSIGN INSTRUCTOR still decides who leads a class (the booking app never writes it): choosing a
-- lead instructor marks the offer 'chosen' until someone types the name into Airtable and the sync makes the
-- assignment, which the database then links to the request ('awarded'). A helper instructor is assigned
-- by the booking app at once (nothing in Airtable assigns helpers).
--
-- Safe to run after Replit's publish step has already copied the new tables, columns, indexes and constraints
-- from the development database (it does that before the app starts and runs this): every change here checks
-- first. The functions and triggers below only come from here.

-- Offers: 'chosen' (waiting for Airtable), who chose, and why an offer closed ---------------------------------
ALTER TABLE class_offers DROP CONSTRAINT IF EXISTS class_offers_status_check;
ALTER TABLE class_offers ADD CONSTRAINT class_offers_status_check
  CHECK (status IN ('open', 'chosen', 'awarded', 'cancelled'));
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_request_id bigint;
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS chosen_at timestamptz;
ALTER TABLE class_offers ADD COLUMN IF NOT EXISTS closed_reason text;
ALTER TABLE class_offers DROP CONSTRAINT IF EXISTS class_offers_chosen_request_fkey;
ALTER TABLE class_offers ADD CONSTRAINT class_offers_chosen_request_fkey
  FOREIGN KEY (chosen_request_id) REFERENCES class_offer_requests (id);
ALTER TABLE class_offers DROP CONSTRAINT IF EXISTS class_offers_chosen_complete;
ALTER TABLE class_offers ADD CONSTRAINT class_offers_chosen_complete
  CHECK (status <> 'chosen' OR (chosen_request_id IS NOT NULL AND chosen_by_user_id IS NOT NULL AND chosen_at IS NOT NULL));
ALTER TABLE class_offers DROP CONSTRAINT IF EXISTS class_offers_closed_complete;
ALTER TABLE class_offers ADD CONSTRAINT class_offers_closed_complete
  CHECK (status IN ('open', 'chosen') OR closed_at IS NOT NULL);
DROP INDEX IF EXISTS class_offers_one_open;
CREATE UNIQUE INDEX class_offers_one_open ON class_offers (session_id, role) WHERE status IN ('open', 'chosen');
CREATE INDEX IF NOT EXISTS class_offers_status_idx ON class_offers (status, opened_at);
COMMENT ON COLUMN class_offers.status IS 'open: instructors may request it; chosen: NBC picked a request (a lead waits for Airtable''s ASSIGN INSTRUCTOR); awarded: the picked instructor is assigned; cancelled: closed without a pick from this offer (closed_reason says why).';

-- Requests: 'chosen' and 'closed', the winner notice, and updated_at for the feeds ----------------------------
ALTER TABLE class_offer_requests DROP CONSTRAINT IF EXISTS class_offer_requests_status_check;
ALTER TABLE class_offer_requests ADD CONSTRAINT class_offer_requests_status_check
  CHECK (status IN ('pending', 'chosen', 'awarded', 'declined', 'withdrawn', 'closed'));
ALTER TABLE class_offer_requests ADD COLUMN IF NOT EXISTS awarded_notice_at timestamptz;   -- the winner's GHL notice was queued
ALTER TABLE class_offer_requests ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
DROP TRIGGER IF EXISTS class_offer_requests_set_updated_at ON class_offer_requests;
CREATE TRIGGER class_offer_requests_set_updated_at BEFORE UPDATE ON class_offer_requests
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE INDEX IF NOT EXISTS class_offer_requests_instructor_idx ON class_offer_requests (instructor_id, status);

-- Which instructors were told about which open class (the daily notice lists only new ones) -------------------
CREATE TABLE IF NOT EXISTS class_offer_notices (
  class_offer_id  bigint NOT NULL REFERENCES class_offers (id) ON DELETE CASCADE,
  instructor_id   bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  noticed_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (class_offer_id, instructor_id)
);
COMMENT ON TABLE class_offer_notices IS '[OWNED] Open classes already listed in an instructor''s "new classes for you" notice (sent through GHL).';

-- Who may request a class, and who may still be chosen for it ------------------------------------------------
-- NULL = allowed; otherwise the reason, in the words the instructor sees. p_for_choice: checking a request NBC
-- is about to choose (the offer may already be 'chosen', and the HUB first-dibs window no longer matters).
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

-- Settings -----------------------------------------------------------------------------------------------------
INSERT INTO app_settings (key, value, description) VALUES
  ('bids_hub_first_days', '7',
   'HUB cities: a class newly open for bids is shown only to that city''s HUB instructors for this many days, then to every qualified instructor.'),
  ('bids_days_ahead', '120',
   'Published classes with no instructor that start within this many days are opened for bids.'),
  ('bids_notice_hour', '9',
   'Hour (US Eastern) after which the day''s "new classes open for you" notice is queued to GHL for each instructor.'),
  ('bids_notice_last_on', 'null',
   'Set by the worker: the Eastern date of the last "new classes open for you" run.')
ON CONFLICT (key) DO NOTHING;
