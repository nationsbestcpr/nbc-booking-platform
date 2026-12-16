-- 0021 downgrade: certified helpers removed, and choosing goes back to the 0013 rules.
-- Frozen: later edits to db/schema.sql never change what this does.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM assignments WHERE role = 'certified_helper')
     OR EXISTS (SELECT 1 FROM pay_records WHERE role = 'certified_helper') THEN
    RAISE EXCEPTION 'Certified helpers are recorded on classes; remove them before going below 0021.';
  END IF;
END $$;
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

COMMENT ON TABLE assignments IS '[OWNED from portal launch; MIRROR: Airtable before] Who teaches a class, as lead or co-instructor. Written back to Airtable.';
COMMENT ON TABLE instructor_certs IS '[OWNED] ARC certifications. A lead or co-instructor needs one valid on the class date.';
DROP TRIGGER assignments_certified_helper_rules ON assignments;
DROP FUNCTION trg_certified_helper_rules();
UPDATE permissions SET description = 'Add or remove a helper instructor' WHERE code = 'teaching.helper_assign';
DELETE FROM app_settings WHERE key IN ('certified_helper_pay_cents', 'certified_helper_max', 'certified_helper_cert_types');
DROP INDEX assignments_one_per_role;
CREATE UNIQUE INDEX assignments_one_per_role ON assignments (session_id, role) WHERE status = 'assigned';
ALTER TABLE pay_records DROP CONSTRAINT pay_records_role_check;
ALTER TABLE pay_records ADD CONSTRAINT pay_records_role_check CHECK (role IN ('lead', 'co'));
ALTER TABLE assignments DROP CONSTRAINT assignments_role_check;
ALTER TABLE assignments ADD CONSTRAINT assignments_role_check CHECK (role IN ('lead', 'co'));
