-- 0023 downgrade: the free waiting list with pay links only, and one-instructor locations list again.
-- Frozen: later edits to db/schema.sql never change what this does. Refuses while any place depends on 0023.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM waitlist_entries WHERE status IN ('card_pending', 'card_declined', 'left', 'skipped',
                                                             'card_abandoned'))
     OR EXISTS (SELECT 1 FROM waitlist_offers WHERE kind = 'auto_charge' OR status = 'declined') THEN
    RAISE EXCEPTION 'Waiting-list places or offers use the saved-card rules (0023); remove them before downgrading.';
  END IF;
END $$;

DELETE FROM app_settings WHERE key IN ('waitlist_enroll_cutoff_hours', 'waitlist_card_minutes');

ALTER TABLE waitlist_offers DROP CONSTRAINT waitlist_offers_status_check;
ALTER TABLE waitlist_offers ADD CONSTRAINT waitlist_offers_status_check
  CHECK (status IN ('queued', 'sent', 'accepted', 'expired', 'withdrawn'));
ALTER TABLE waitlist_offers DROP CONSTRAINT waitlist_offers_kind_check;
ALTER TABLE waitlist_offers DROP COLUMN kind, DROP COLUMN failure_reason;

DROP TRIGGER waitlist_entry_people_same_course ON waitlist_entry_people;
DROP FUNCTION trg_waitlist_person_same_course();
DROP TABLE waitlist_entry_people;

DROP VIEW waitlist_queue;

DROP TRIGGER waitlist_entries_limit ON waitlist_entries;
CREATE OR REPLACE FUNCTION trg_waitlist_limit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_limit integer; v_waiting integer;
BEGIN
  SELECT waitlist_limit INTO v_limit FROM sessions WHERE id = NEW.session_id FOR NO KEY UPDATE;
  SELECT COALESCE(sum(party_size), 0) INTO v_waiting FROM waitlist_entries
   WHERE session_id = NEW.session_id AND status IN ('waiting', 'offered');
  IF v_waiting > v_limit THEN
    RAISE EXCEPTION 'waitlist for session % is full (% waiting, limit %)', NEW.session_id, v_waiting, v_limit
      USING ERRCODE = 'check_violation', HINT = 'nbc_waitlist_full';
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER waitlist_entries_limit
  AFTER INSERT OR UPDATE OF status, party_size, session_id ON waitlist_entries
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.status IN ('waiting', 'offered'))
  EXECUTE FUNCTION trg_waitlist_limit();

DROP INDEX waitlist_entries_card_pending_idx;
DROP INDEX waitlist_entries_one_live;
CREATE UNIQUE INDEX waitlist_entries_one_live ON waitlist_entries (session_id, email)
  WHERE status IN ('waiting', 'offered', 'offer_expired');
ALTER TABLE waitlist_entries DROP CONSTRAINT waitlist_entries_status_check;
ALTER TABLE waitlist_entries ADD CONSTRAINT waitlist_entries_status_check CHECK (status IN (
  'waiting', 'offered', 'offer_expired', 'converted', 'removed', 'closed_no_seat'));
ALTER TABLE waitlist_entries
  DROP COLUMN buyer_user_id, DROP COLUMN stripe_customer_id, DROP COLUMN saved_payment_method_id,
  DROP COLUMN saved_card_brand, DROP COLUMN saved_card_last4, DROP COLUMN card_saved_at, DROP COLUMN card_livemode,
  DROP COLUMN setup_checkout_session_id, DROP COLUMN card_problem;
CREATE VIEW waitlist_queue AS
SELECT
  e.*,
  row_number() OVER (PARTITION BY e.session_id ORDER BY e.joined_at, e.id) AS position
FROM waitlist_entries e
WHERE e.status IN ('waiting', 'offered', 'offer_expired');
COMMENT ON TABLE waitlist_entries IS '[OWNED] Free waitlist, one shared A&P/Adult list per session. "Offer expired" students keep their place but are not re-offered automatically.';
COMMENT ON COLUMN waitlist_entries.status IS NULL;

CREATE OR REPLACE FUNCTION trg_session_waitlist_rules() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.room_max_student_count > NEW.one_instructor_max THEN
    NEW.location_type := 'co_instructor';
    NEW.waitlist_limit := LEAST(NEW.room_max_student_count - NEW.one_instructor_max, NEW.one_instructor_max);
  ELSE
    NEW.location_type := 'one_instructor';
    NEW.capacity_basis := 'one_instructor';
    NEW.waitlist_limit := NEW.one_instructor_max;
  END IF;
  RETURN NEW;
END $$;
UPDATE sessions SET waitlist_limit = one_instructor_max WHERE location_type = 'one_instructor';
