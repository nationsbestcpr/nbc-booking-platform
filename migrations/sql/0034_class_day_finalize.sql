-- 0034 (12/29, build checklist item 8, Bre/Kim/Ella): the class-day checklist and "Finalize the Class".
--
-- On class day the instructor: (1) verifies the roster and collects signatures, (2) marks the roster verified (from
-- 5 minutes after the start for blended classes, 15 for classes done all in class; after that a student who hasn't
-- checked in can only be a No show, the Red Cross rule on late arrivals), (3) marks the class over, (4) grades every
-- student Complete or No show, (5) may add notes, (6) ticks three review boxes, and (7) finalizes. Finalizing
-- records the time (the hub's 2-hour rule and HUB bonus use it) and sends the class, signed roster, grades and notes
-- to the Ops Hub, which sends them on for certificates. The database refuses a finalize with anything missing.
ALTER TABLE sessions ADD COLUMN roster_verified_at timestamptz;
ALTER TABLE sessions ADD COLUMN class_over_at timestamptz;
ALTER TABLE sessions ADD COLUMN finalized_at timestamptz;
ALTER TABLE sessions ADD COLUMN finalized_by_user_id bigint REFERENCES user_accounts (id);
ALTER TABLE sessions ADD COLUMN class_notes text;
ALTER TABLE sessions ADD COLUMN finalize_review jsonb NOT NULL DEFAULT '{}';
CREATE INDEX sessions_finalized_idx ON sessions (finalized_at) WHERE finalized_at IS NOT NULL;

CREATE OR REPLACE FUNCTION trg_session_finalize_complete() RETURNS trigger LANGUAGE plpgsql AS $$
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
END $$;
CREATE TRIGGER sessions_finalize_complete BEFORE UPDATE OF finalized_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_finalize_complete();

INSERT INTO app_settings (key, value, description) VALUES
  ('roster_lock_minutes', '{"blended": 5, "classroom": 15, "virtual": 5}',
   'Class day: minutes after the start when the instructor can verify the roster; after that a student who hasn''t '
   'checked in can only be a No show (Red Cross rule on late arrivals). By class type.')
ON CONFLICT (key) DO NOTHING;
