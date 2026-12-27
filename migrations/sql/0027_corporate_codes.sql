-- 0027: corporate codes and the company contact's account (Build checklist e13, 12/16 decisions).
-- Frozen: later edits to db/schema.sql never change what this does.
--
--   * A corporate code is a number of seats for one company, until a date, for the courses allowed (none listed:
--     any course). Customer service (Mark) makes it from the Ops Hub's payment desk; the company's point of contact
--     gets a student account (a link to choose their password) and a page with the seats left, who used them and
--     their certificates.
--   * At checkout the code covers whole seats (never add-ons). The database enforces the seats, the date and the
--     courses; an order that lapses gives its seats back.
--   * One code generator for credit and corporate codes: a code is never in both tables.

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('corporate.manage', 'Payments', 'Make corporate codes, add seats, see who used them', false);
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'corporate.manage');

CREATE TABLE corporate_codes (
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
CREATE INDEX corporate_codes_poc_idx ON corporate_codes (poc_user_id);
COMMENT ON TABLE corporate_codes IS '[OWNED] Seats bought by a company, usable at checkout by anyone with the code until expires_at, for the courses listed (0027).';
CREATE TRIGGER corporate_codes_set_updated_at BEFORE UPDATE ON corporate_codes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TABLE corporate_code_uses (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  corporate_code_id   bigint NOT NULL REFERENCES corporate_codes (id),
  registration_id     bigint NOT NULL UNIQUE REFERENCES registrations (id),
  order_id            bigint NOT NULL REFERENCES orders (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  reversed_at         timestamptz
);
CREATE INDEX corporate_code_uses_code_idx ON corporate_code_uses (corporate_code_id) WHERE reversed_at IS NULL;
COMMENT ON TABLE corporate_code_uses IS '[LEDGER] Each seat a corporate code paid for; reversed_at when its order lapsed (0027).';

-- A seat taken from a code: the code is live, the course is allowed, and a seat is left.
CREATE FUNCTION trg_corporate_code_use() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER corporate_code_uses_check BEFORE INSERT ON corporate_code_uses
  FOR EACH ROW EXECUTE FUNCTION trg_corporate_code_use();

-- An order that lapses or is cancelled before it's paid gives its seats back.
CREATE FUNCTION trg_order_releases_corporate_seats() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE corporate_code_uses SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_corporate_seats AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_corporate_seats();

-- One code generator: a code is never both a credit code and a corporate code.
CREATE FUNCTION trg_code_not_taken() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (TG_TABLE_NAME = 'credit_codes' AND EXISTS (SELECT 1 FROM corporate_codes WHERE code = NEW.code))
     OR (TG_TABLE_NAME = 'corporate_codes' AND EXISTS (SELECT 1 FROM credit_codes WHERE code = NEW.code)) THEN
    RAISE EXCEPTION 'code % is already taken', NEW.code USING ERRCODE = 'unique_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_codes_code_not_taken BEFORE INSERT ON credit_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();
CREATE TRIGGER corporate_codes_code_not_taken BEFORE INSERT ON corporate_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();
