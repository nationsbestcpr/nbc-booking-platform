-- 0021: certified helpers on Instructor Training classes, and no instructor chosen for two classes at the same
-- time (Kim's desk, 12/17: "Confirm the engine blocks instructor double booking, and that assignments support
-- co-instructor and certified-helper roles").
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- A certified helper is a third role on a class, beside the lead and the helper instructor ('co'). The Red Cross
-- needs certified helpers (Adult CPR/AED or higher) on an Instructor Training class with fewer than 3 candidates;
-- NBC pays a helper a flat amount and schedules them for about an hour. The class's Instructor Trainer can't be one
-- (the clash rule already stops one person holding two places on a class).
ALTER TABLE assignments DROP CONSTRAINT assignments_role_check;
ALTER TABLE assignments ADD CONSTRAINT assignments_role_check CHECK (role IN ('lead', 'co', 'certified_helper'));
ALTER TABLE pay_records DROP CONSTRAINT pay_records_role_check;
ALTER TABLE pay_records ADD CONSTRAINT pay_records_role_check CHECK (role IN ('lead', 'co', 'certified_helper'));

-- One lead and at most one helper instructor per class; certified helpers have their own limit (a setting).
DROP INDEX assignments_one_per_role;
CREATE UNIQUE INDEX assignments_one_per_role ON assignments (session_id, role)
  WHERE status = 'assigned' AND role IN ('lead', 'co');

INSERT INTO app_settings (key, value, description) VALUES
  ('certified_helper_pay_cents', '5000',
   'Pay for a certified helper on an Instructor Training class, per class, in cents.'),
  ('certified_helper_max', '2',
   'Most certified helpers on one Instructor Training class (the Red Cross needs 3 people practising: the candidates plus the helpers).'),
  ('certified_helper_cert_types', '["ARC_FA_CPR_AED_INSTRUCTOR_R25", "ARC_BLS_INSTRUCTOR_R25", "ARC_INSTRUCTOR_TRAINER_R25"]',
   'Certifications that let someone be a certified helper (Adult CPR/AED or higher), current on the class date.');

COMMENT ON TABLE assignments IS '[OWNED from portal launch; MIRROR: Airtable before] Who teaches a class, as lead or co-instructor, and the certified helpers on an Instructor Training class. Written back to Airtable.';
COMMENT ON TABLE instructor_certs IS '[OWNED] ARC certifications. A lead or co-instructor needs one valid on the class date; so does a certified helper (any type in the certified_helper_cert_types setting).';

UPDATE permissions SET description = 'Add or remove a helper instructor or a certified helper'
 WHERE code = 'teaching.helper_assign';

-- Who may be a certified helper on a class (the database decides; the Ops Hub and the API only ask).
CREATE FUNCTION trg_certified_helper_rules() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER assignments_certified_helper_rules BEFORE INSERT OR UPDATE OF role, status, session_id, instructor_id
  ON assignments FOR EACH ROW WHEN (NEW.role = 'certified_helper' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_certified_helper_rules();

-- Double booking: NBC can't choose an instructor who is already chosen (still waiting for Airtable) for another
-- class at the same time. Assigned classes were already covered: the database refuses two overlapping assignments.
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
