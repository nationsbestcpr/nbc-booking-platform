-- 0014: What the Ops Hub still reads from or writes to Enrollware, kept here instead (12/2).
--
--   * the Red Cross class number (CLS) of each class;
--   * kits and supplies that ship: the address asked at booking, and shipped / tracking;
--   * the customer's card saved at checkout (Stripe keeps it; the booking keeps Stripe's ids), to charge a price
--     difference without a payment link;
--   * card disputes (chargebacks) from Stripe;
--   * extra pay for instructors (the hub's Special Pay lines), beside the pay record of each class.
--
-- The app uses these on the test site only until the live site switches them on (app/features.py). Additive only
-- (no DROP), and every change checks first, so it runs cleanly after Replit's publish step has copied the new
-- tables and columns from the development database.
-- Frozen: later changes to db/schema.sql never change this file.

-- Permissions ------------------------------------------------------------------------------------------------
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('class.red_cross_number', 'Classes',  'Record a class''s Red Cross class number (CLS)', false),
  ('shipping.manage',        'Bookings', 'Mark kits and supplies shipped, with tracking; fix a shipping address', false),
  ('payment.charge_saved_card', 'Money', 'Charge the card a customer saved at checkout (a price difference)', false),
  ('pay.adjust',             'Teaching', 'Add extra pay for an instructor (special pay) and mark it paid', false)
ON CONFLICT (code) DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, p FROM (VALUES ('operations', 'class.red_cross_number'), ('manager', 'class.red_cross_number'),
                         ('customer_service', 'shipping.manage'), ('manager', 'shipping.manage'),
                         ('customer_service', 'payment.charge_saved_card'), ('manager', 'payment.charge_saved_card'),
                         ('operations', 'pay.adjust'), ('manager', 'pay.adjust')) AS x (r, p)
WHERE EXISTS (SELECT 1 FROM roles WHERE code = x.r)
ON CONFLICT DO NOTHING;

-- The Red Cross class number -----------------------------------------------------------------------------------
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_class_numbers text[] NOT NULL DEFAULT '{}';
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_numbers_set_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS red_cross_numbers_set_by_user_id bigint REFERENCES user_accounts (id);
COMMENT ON COLUMN sessions.red_cross_class_numbers IS 'The Red Cross Learning Center class number(s) (CLS) of this class, from the Red Cross class list (the Ops Hub sends them) or typed by staff.';

-- Kits and supplies that ship ----------------------------------------------------------------------------------
ALTER TABLE addons ADD COLUMN IF NOT EXISTS ships boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN addons.ships IS 'A physical item NBC posts (a kit, supplies): the booking page asks where to send it.';

CREATE TABLE IF NOT EXISTS addon_shipments (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_addon_id      bigint NOT NULL UNIQUE REFERENCES order_addons (id),
  ship_to_name        text NOT NULL CHECK (length(trim(ship_to_name)) > 0),
  address_line1       text NOT NULL CHECK (length(trim(address_line1)) > 0),
  address_line2       text,
  city                text NOT NULL CHECK (length(trim(city)) > 0),
  state_code          text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code         text NOT NULL CHECK (postal_code ~ '^[0-9]{5}(-[0-9]{4})?$'),
  status              text NOT NULL DEFAULT 'to_ship' CHECK (status IN ('to_ship', 'shipped', 'delivered', 'cancelled')),
  carrier             text,
  tracking_number     text,
  shipped_on          date,
  shipped_by_user_id  bigint REFERENCES user_accounts (id),
  note                text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT addon_shipments_shipped_complete CHECK (status NOT IN ('shipped', 'delivered') OR shipped_on IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS addon_shipments_status_idx ON addon_shipments (status, created_at);
DROP TRIGGER IF EXISTS addon_shipments_set_updated_at ON addon_shipments;
CREATE TRIGGER addon_shipments_set_updated_at BEFORE UPDATE ON addon_shipments
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE addon_shipments IS '[OWNED] Where a shipped add-on (kit, supplies) goes, and whether it went (replaces Enrollware''s Delivery / Date Shipped / Tracking # fields).';

-- The card saved at checkout ---------------------------------------------------------------------------------
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_payment_method_id text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_card_brand text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS saved_card_last4 text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS card_saved_at timestamptz;
COMMENT ON COLUMN orders.saved_payment_method_id IS 'Stripe''s id for the card the buyer agreed to save at checkout (the card itself stays at Stripe).';

-- Card disputes ------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payment_disputes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  stripe_dispute_id   text NOT NULL UNIQUE,          -- 'dp_...'
  payment_id          bigint REFERENCES payments (id),
  order_id            bigint REFERENCES orders (id),
  stripe_charge_id    text,
  amount_cents        integer NOT NULL CHECK (amount_cents >= 0),
  reason              text,                          -- Stripe's: fraudulent, product_not_received, ...
  status              text NOT NULL,                 -- Stripe's: needs_response, under_review, won, lost, ...
  evidence_due_by     timestamptz,
  opened_at           timestamptz NOT NULL DEFAULT now(),
  closed_at           timestamptz,
  livemode            boolean NOT NULL,
  raw                 jsonb NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payment_disputes_order_idx ON payment_disputes (order_id);
DROP TRIGGER IF EXISTS payment_disputes_set_updated_at ON payment_disputes;
CREATE TRIGGER payment_disputes_set_updated_at BEFORE UPDATE ON payment_disputes
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE payment_disputes IS '[MIRROR of Stripe] Card disputes (chargebacks) as Stripe reports them; the evidence is sent in Stripe.';

-- Extra pay for instructors ----------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pay_adjustments (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id       bigint NOT NULL REFERENCES instructors (id),
  session_id          bigint REFERENCES sessions (id),
  pay_record_id       bigint REFERENCES pay_records (id),
  kind                text NOT NULL CHECK (kind IN ('extra_pay', 'travel', 'helper', 'correction', 'other')),
  amount_cents        integer NOT NULL CHECK (amount_cents <> 0),
  reason              text NOT NULL CHECK (length(trim(reason)) > 0),
  status              text NOT NULL DEFAULT 'to_pay' CHECK (status IN ('to_pay', 'paid', 'void')),
  paid_at             timestamptz,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  decided_by_user_id  bigint REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pay_adjustments_paid_complete CHECK (status <> 'paid' OR paid_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS pay_adjustments_status_idx ON pay_adjustments (status, created_at);
CREATE INDEX IF NOT EXISTS pay_adjustments_instructor_idx ON pay_adjustments (instructor_id);
DROP TRIGGER IF EXISTS pay_adjustments_set_updated_at ON pay_adjustments;
CREATE TRIGGER pay_adjustments_set_updated_at BEFORE UPDATE ON pay_adjustments
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();
COMMENT ON TABLE pay_adjustments IS '[OWNED] Extra pay beside a class''s pay record (the Ops Hub''s Special Pay lines; replaces adding it to Enrollware''s Hours field).';
