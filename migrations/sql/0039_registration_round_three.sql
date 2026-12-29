-- 0039: registration changes from the 12/29 morning meeting (Bre, Jennifer, Christopher).
-- 1. Online booking closes 5 hours before class (hours, not days): checkout_online_close_hours replaces
--    checkout_online_close_days. 0 = sells until the class starts. Phone bookings still run until the start.
-- 2. Bring a Friend is $75 from now on, for one or two friends in the first offer (bring_a_friend_max_friends).
-- 3. Date of birth is required (a Red Cross requirement).
-- 4. Credits from the student's page are paused until after launch (self_service_credit_enabled, Phase 2).
-- 5. A booking is made as an individual (one seat) or as a business (two seats or more, with the business's name,
--    website and size): orders.booking_type and business_*.
INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_online_close_hours', '5',
   'Online booking closes this many hours before a class starts (0 = sells online until it starts). Customer service can still book by phone until the class starts.'),
  ('bring_a_friend_max_friends', '2',
   'Bring a Friend: how many friends one booking can add (each at the Bring a Friend price).'),
  ('self_service_credit_enabled', 'false',
   'Students can turn a seat into a credit code from their booking page. Off until after launch (Phase 2): the page says the option isn''t available yet; the team can still issue credits.'),
  ('business_booking_min_seats', '2',
   'A business booking is for at least this many seats; an individual books one seat (plus Bring a Friend).'),
  ('online_courses', '[]',
   'The online-only courses listed under "Online (non-certification)" in the class search: a list of {"name", "note", "price_cents", "url"}.')
ON CONFLICT (key) DO NOTHING;
DELETE FROM app_settings WHERE key = 'checkout_online_close_days';
-- Virtual classes are "Virtual", never "Online" (online means the online-only, non-certification courses).
UPDATE metros SET name = 'Virtual' WHERE slug = 'online' AND name = 'Online';
UPDATE sites SET name = 'Virtual (Zoom)' WHERE slug = 'online' AND name = 'Online (Zoom)' AND is_virtual;
UPDATE app_settings SET value = '7500' WHERE key = 'bring_a_friend_price_cents';
UPDATE app_settings SET value = 'true' WHERE key = 'require_birth_date';

CREATE OR REPLACE FUNCTION online_sales_close(p_starts timestamptz, p_tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN h.hours <= 0 THEN NULL ELSE p_starts - make_interval(hours => h.hours) END
    FROM (SELECT coalesce((SELECT CASE WHEN jsonb_typeof(value) = 'number' THEN (value #>> '{}')::int END
                             FROM app_settings WHERE key = 'checkout_online_close_hours'), 5) AS hours) h
$$;
COMMENT ON FUNCTION online_sales_close(timestamptz, text) IS 'When online booking closes for a class starting at p_starts (checkout_online_close_hours before it; NULL = until it starts) (0037, hours since 0039).';

CREATE OR REPLACE FUNCTION trg_online_close_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.key = 'checkout_online_close_hours' AND NEW.value IS DISTINCT FROM OLD.value THEN
    UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now();     -- the sessions trigger recomputes it
  END IF;
  RETURN NEW;
END $$;

UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now() - interval '1 day';

ALTER TABLE orders
  ADD COLUMN booking_type text NOT NULL DEFAULT 'individual' CHECK (booking_type IN ('individual', 'business')),
  ADD COLUMN business_name text CHECK (business_name IS NULL OR length(trim(business_name)) BETWEEN 1 AND 200),
  ADD COLUMN business_website text CHECK (business_website IS NULL OR length(business_website) <= 300),
  ADD COLUMN business_employees text CHECK (business_employees IS NULL OR business_employees IN ('1-10', '11-50', '51-200', '201-500', '500+'));
ALTER TABLE orders ADD CONSTRAINT orders_business_named CHECK (booking_type <> 'business' OR business_name IS NOT NULL);
COMMENT ON COLUMN orders.booking_type IS 'individual (one seat, plus Bring a Friend) or business (two seats or more, with the business''s details) (0039).';
