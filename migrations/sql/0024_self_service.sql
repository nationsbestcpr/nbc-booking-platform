-- 0024: students move or turn in their own bookings, certificate links, and the 24-hour transfer rule (12/16 decisions).
-- Frozen: later edits to db/schema.sql never change what this does.
--
--   * Self-service transfers (p-self-transfer, d-1216-transfer-24h): a student moves their own seat to a class of the
--     same course within self_transfer_miles over the next self_transfer_days. No transfer (self-service, or a
--     customer's request through customer service) inside transfer_cutoff_hours of either class. A student moves a
--     seat themselves at most self_transfers_per_seat times; a class NBC cancelled doesn't count.
--   * Credit codes (d-1216-credit-codes): a booked seat (or one whose class NBC cancelled) can be turned into a credit
--     code worth what the seat paid. The seat is cancelled ('credit'), the code is anyone's to use at checkout, and
--     it can be emailed to a friend. Using a code holds its amount for that order; an order that lapses gives it back.
--   * Certificate links (d-1216-cert-delay): the Ops Hub records each student's Red Cross certificate link; the
--     student's page shows a delay notice when it's missing certificate_delay_hours after class.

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
ALTER TABLE registrations
  ADD COLUMN certificate_url         text CHECK (certificate_url ~ '^https://'),
  ADD COLUMN certificate_recorded_at timestamptz;
ALTER TABLE registrations DROP CONSTRAINT registrations_cancel_reason_code_check;
ALTER TABLE registrations ADD CONSTRAINT registrations_cancel_reason_code_check CHECK (cancel_reason_code IN (
  'customer_request', 'late_notice', 'late_arrival', 'nbc_low_enrollment', 'nbc_weather', 'nbc_other', 'duplicate',
  'admin', 'credit'));

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('booking.credit',     'Bookings', 'Turn a booked seat into a credit code', false),
  ('certificate.record', 'Bookings', 'Record a student''s Red Cross certificate link', false);
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'booking.credit'), ('customer_service', 'certificate.record');

-- Credit codes.
CREATE TABLE credit_codes (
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
CREATE TRIGGER credit_codes_set_updated_at BEFORE UPDATE ON credit_codes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE INDEX credit_codes_email_idx ON credit_codes (issued_to_email);
CREATE INDEX credit_codes_reminder_idx ON credit_codes (last_reminded_at) WHERE status = 'active';
COMMENT ON TABLE credit_codes IS '[OWNED] A booked seat turned into credit (0024): a code anyone can use at checkout, worth what the seat paid. The seat is cancelled with reason ''credit''; the money stays with NBC until the code is used.';

CREATE TABLE credit_redemptions (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  credit_code_id  bigint NOT NULL REFERENCES credit_codes (id),
  order_id        bigint NOT NULL UNIQUE REFERENCES orders (id),
  amount_cents    integer NOT NULL CHECK (amount_cents > 0),
  created_at      timestamptz NOT NULL DEFAULT now(),
  reversed_at     timestamptz
);
CREATE INDEX credit_redemptions_code_idx ON credit_redemptions (credit_code_id);
COMMENT ON TABLE credit_redemptions IS '[OWNED] A credit code used on an order (0024). Held when the seats are held; given back (reversed_at) when the order lapses or is cancelled unpaid.';

-- A credit is worth at most what its seat has left (paid, less refunds done or on their way), and the seat must have
-- been turned in for it.
CREATE FUNCTION trg_credit_issue() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER credit_codes_issue BEFORE INSERT ON credit_codes FOR EACH ROW EXECUTE FUNCTION trg_credit_issue();

-- Using a code takes its amount off the balance; it must be active, unexpired and have enough left.
CREATE FUNCTION trg_credit_redeem() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER credit_redemptions_redeem BEFORE INSERT ON credit_redemptions
  FOR EACH ROW EXECUTE FUNCTION trg_credit_redeem();

-- Giving a held amount back.
CREATE FUNCTION trg_credit_reverse() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_codes SET balance_cents = balance_cents + OLD.amount_cents,
         status = CASE WHEN status = 'used' THEN 'active' ELSE status END, updated_at = now()
   WHERE id = OLD.credit_code_id;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_redemptions_reverse BEFORE UPDATE OF reversed_at ON credit_redemptions
  FOR EACH ROW WHEN (OLD.reversed_at IS NULL AND NEW.reversed_at IS NOT NULL)
  EXECUTE FUNCTION trg_credit_reverse();

-- An order that lapses or is cancelled before it's paid gives its credit back.
CREATE FUNCTION trg_order_releases_credit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_redemptions SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_credit AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_credit();

-- The 24-hour rule and the self-service limit on transfers.
CREATE FUNCTION trg_transfer_rules() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER registration_transfers_rules BEFORE INSERT ON registration_transfers
  FOR EACH ROW EXECUTE FUNCTION trg_transfer_rules();
