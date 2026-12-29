-- 0040: promo codes (12/29 meeting). One list for the three kinds, each with its own prefix:
--   SC-  student credit (a seat turned into credit; credit_codes)
--   BC-  business / bulk seats a company paid for (corporate_codes)
--   DC-  discount: percent or dollars off, always with an end date (new: discount_codes)
-- Codes made before keep their NBC- prefix and still work.

ALTER TABLE credit_codes DROP CONSTRAINT credit_codes_code_check;
ALTER TABLE credit_codes ADD CONSTRAINT credit_codes_code_check
  CHECK (code ~ '^(NBC|SC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$');
ALTER TABLE corporate_codes DROP CONSTRAINT corporate_codes_code_check;
ALTER TABLE corporate_codes ADD CONSTRAINT corporate_codes_code_check
  CHECK (code ~ '^(NBC|BC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$');

CREATE TABLE discount_codes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                text NOT NULL UNIQUE CHECK (code ~ '^DC-[A-Z0-9]{3,24}$'),
  percent_off         integer CHECK (percent_off BETWEEN 1 AND 100),
  amount_off_cents    integer CHECK (amount_off_cents > 0),
  expires_at          timestamptz NOT NULL,
  max_uses            integer CHECK (max_uses > 0),
  course_family_ids   bigint[] NOT NULL DEFAULT '{}',      -- empty: any course
  reason              text NOT NULL CHECK (length(trim(reason)) > 0),
  red_cross_match     boolean NOT NULL DEFAULT false,
  proof               text,                                -- a link or note showing the Red Cross price
  status              text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'void')),
  livemode            boolean NOT NULL,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  voided_at           timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT discount_codes_one_kind CHECK ((percent_off IS NULL) <> (amount_off_cents IS NULL)),
  CONSTRAINT discount_codes_proof CHECK (NOT red_cross_match OR length(trim(coalesce(proof, ''))) > 0),
  CHECK (status <> 'void' OR voided_at IS NOT NULL)
);
COMMENT ON TABLE discount_codes IS '[OWNED] A DC- promo code (0040): percent or dollars off an order until expires_at, optionally limited to some courses and a number of uses. A Red Cross price match needs proof.';

CREATE TABLE discount_code_uses (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  discount_code_id  bigint NOT NULL REFERENCES discount_codes (id),
  order_id          bigint NOT NULL UNIQUE REFERENCES orders (id),
  amount_cents      integer NOT NULL CHECK (amount_cents > 0),
  created_at        timestamptz NOT NULL DEFAULT now(),
  reversed_at       timestamptz
);
CREATE INDEX discount_code_uses_code_idx ON discount_code_uses (discount_code_id) WHERE reversed_at IS NULL;
COMMENT ON TABLE discount_code_uses IS '[LEDGER] A DC- code used on an order (0040); reversed_at when the order lapses or is cancelled unpaid.';

-- A use: the code is live, from the same site (test or live), for this course, with uses left.
CREATE FUNCTION trg_discount_code_use() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c discount_codes%ROWTYPE; o record; v_used integer;
BEGIN
  SELECT * INTO c FROM discount_codes WHERE id = NEW.discount_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'discount code % is not active', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT o2.livemode, (SELECT s.course_family_id FROM registrations r JOIN sessions s ON s.id = r.session_id
                         WHERE r.order_id = o2.id LIMIT 1) AS course_family_id
    INTO o FROM orders o2 WHERE o2.id = NEW.order_id;
  IF o.livemode IS DISTINCT FROM c.livemode THEN
    RAISE EXCEPTION 'discount code % is from the other site', c.code USING ERRCODE = 'check_violation';
  END IF;
  IF cardinality(c.course_family_ids) > 0 AND NOT (o.course_family_id = ANY (c.course_family_ids)) THEN
    RAISE EXCEPTION 'discount code % does not cover this course', c.code USING ERRCODE = 'check_violation';
  END IF;
  IF c.max_uses IS NOT NULL THEN
    SELECT count(*) INTO v_used FROM discount_code_uses WHERE discount_code_id = c.id AND reversed_at IS NULL;
    IF v_used >= c.max_uses THEN
      RAISE EXCEPTION 'discount code % is used up', c.code USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER discount_code_uses_check BEFORE INSERT ON discount_code_uses
  FOR EACH ROW EXECUTE FUNCTION trg_discount_code_use();

-- An order that lapses or is cancelled before it's paid gives the use back.
CREATE FUNCTION trg_order_releases_discount() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE discount_code_uses SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_discount AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_discount();

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('promo_code.manage', 'Payments', 'Make promo codes (discount, student credit, business), extend or stop them', false)
ON CONFLICT (code) DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'promo_code.manage')
ON CONFLICT DO NOTHING;
