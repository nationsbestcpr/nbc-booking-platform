-- 0023: the waiting list with a saved card (Build checklist, "Waitlist and seats", 12/17).
-- Frozen: later edits to db/schema.sql never change what this does.
--
--   * Joining saves the person's card (Stripe, setup mode); a new place waits for the card ('card_pending').
--   * A freed seat 24+ hours before class is charged to the saved card and given at once ('auto_charge' offers);
--     inside 24 hours nothing is charged and the list is closed. A refused card: 'card_declined', the place is
--     kept until a new card is saved. Entries without a card (added by staff, imported) keep the pay link.
--   * Students can leave the list themselves ('left').
--   * No waiting list where a co-instructor isn't possible (one-instructor locations: limit 0).
--   * Everyone in a waiting group is named when joining, and the same-course rule (one email, one seat in a
--     course per 18 months) is checked for each of them then, as it is for bookings.

-- One-instructor locations have no waiting list.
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
UPDATE sessions SET waitlist_limit = 0 WHERE location_type = 'one_instructor' AND waitlist_limit <> 0;

-- The saved card and who joined.
ALTER TABLE waitlist_entries
  ADD COLUMN buyer_user_id             bigint REFERENCES user_accounts (id),
  ADD COLUMN stripe_customer_id        text,
  ADD COLUMN saved_payment_method_id   text,
  ADD COLUMN saved_card_brand          text,
  ADD COLUMN saved_card_last4          text,
  ADD COLUMN card_saved_at             timestamptz,
  ADD COLUMN card_livemode             boolean,
  ADD COLUMN setup_checkout_session_id text UNIQUE,
  ADD COLUMN card_problem              text;
ALTER TABLE waitlist_entries DROP CONSTRAINT waitlist_entries_status_check;
ALTER TABLE waitlist_entries ADD CONSTRAINT waitlist_entries_status_check CHECK (status IN (
  'card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined', 'converted', 'removed', 'left',
  'skipped', 'card_abandoned', 'closed_no_seat'));
DROP INDEX waitlist_entries_one_live;
CREATE UNIQUE INDEX waitlist_entries_one_live ON waitlist_entries (session_id, email)
  WHERE status IN ('card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined');
CREATE INDEX waitlist_entries_card_pending_idx ON waitlist_entries (status_changed_at) WHERE status = 'card_pending';
COMMENT ON TABLE waitlist_entries IS '[OWNED] Waitlist, one shared A&P/Adult list per session (co-instructor locations only). Joining saves a card; a seat freed 24+ hours before class is charged to it and given at once. Entries without a card (staff, imports) get a 2-hour pay link instead.';
COMMENT ON COLUMN waitlist_entries.status IS 'card_pending: joined, card not saved yet (lapses to card_abandoned). card_declined: the card was refused when a seat opened; the place is kept until a new card is saved. left: the student left. skipped: someone in the group already had the course within the same-course limit when a seat opened.';
COMMENT ON COLUMN waitlist_entries.saved_payment_method_id IS 'Stripe payment method saved when joining (Checkout, setup mode). Only Stripe ids, the brand and the last 4 digits are kept.';

-- Places count while the card is being saved, so the list can't be overfilled meanwhile.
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
DROP TRIGGER waitlist_entries_limit ON waitlist_entries;
CREATE CONSTRAINT TRIGGER waitlist_entries_limit
  AFTER INSERT OR UPDATE OF status, party_size, session_id ON waitlist_entries
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.status IN ('card_pending', 'waiting', 'offered'))
  EXECUTE FUNCTION trg_waitlist_limit();

DROP VIEW waitlist_queue;
CREATE VIEW waitlist_queue AS
SELECT
  e.*,
  row_number() OVER (PARTITION BY e.session_id ORDER BY e.joined_at, e.id) AS position
FROM waitlist_entries e
WHERE e.status IN ('waiting', 'offered', 'offer_expired', 'card_declined');

-- Everyone in the group, named when joining (position 1 is the person who joined).
CREATE TABLE waitlist_entry_people (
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
COMMENT ON TABLE waitlist_entry_people IS '[OWNED] The people a waiting-list place is for, named when joining; each gets a seat (and is charged for) when one opens.';

-- The same-course rule (one email, one seat in a course per same_course_block_months), checked when joining.
CREATE FUNCTION trg_waitlist_person_same_course() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER waitlist_entry_people_same_course BEFORE INSERT OR UPDATE OF email ON waitlist_entry_people
  FOR EACH ROW EXECUTE FUNCTION trg_waitlist_person_same_course();

-- Offers: a pay link (2 hours) or a charge to the saved card.
ALTER TABLE waitlist_offers
  ADD COLUMN kind           text NOT NULL DEFAULT 'pay_link',
  ADD COLUMN failure_reason text;
ALTER TABLE waitlist_offers ADD CONSTRAINT waitlist_offers_kind_check CHECK (kind IN ('pay_link', 'auto_charge'));
ALTER TABLE waitlist_offers DROP CONSTRAINT waitlist_offers_status_check;
ALTER TABLE waitlist_offers ADD CONSTRAINT waitlist_offers_status_check
  CHECK (status IN ('queued', 'sent', 'accepted', 'expired', 'withdrawn', 'declined'));
COMMENT ON COLUMN waitlist_offers.kind IS 'pay_link: a link to pay within 2 hours (no saved card). auto_charge: the saved card is charged and the seat given at once; declined if the card is refused.';

INSERT INTO app_settings (key, value, description) VALUES
  ('waitlist_enroll_cutoff_hours', '24', 'Waiting list: a freed seat is charged to the saved card and given only up to this many hours before class; the list closes then.'),
  ('waitlist_card_minutes', '60', 'Waiting list: how long a new place waits for its card to be saved before it lapses.');
