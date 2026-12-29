ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_business_named;
ALTER TABLE orders DROP COLUMN IF EXISTS business_employees, DROP COLUMN IF EXISTS business_website,
  DROP COLUMN IF EXISTS business_name, DROP COLUMN IF EXISTS booking_type;
DELETE FROM app_settings WHERE key IN ('checkout_online_close_hours', 'bring_a_friend_max_friends',
                                       'self_service_credit_enabled', 'business_booking_min_seats', 'online_courses');
UPDATE metros SET name = 'Online' WHERE slug = 'online' AND name = 'Virtual';
UPDATE sites SET name = 'Online (Zoom)' WHERE slug = 'online' AND name = 'Virtual (Zoom)' AND is_virtual;
INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_online_close_days', '1',
   'Online booking closes at midnight (class time), this many days ahead: 1 = when the class day starts, so no same-day booking online; 2 = a day earlier; 0 = sells until the class starts. Customer service can still book by phone until the class starts.')
ON CONFLICT (key) DO NOTHING;
UPDATE app_settings SET value = 'null' WHERE key = 'bring_a_friend_price_cents';
UPDATE app_settings SET value = 'false' WHERE key = 'require_birth_date';
CREATE OR REPLACE FUNCTION online_sales_close(p_starts timestamptz, p_tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN d.days <= 0 THEN NULL
              ELSE ((((p_starts AT TIME ZONE p_tz)::date) - (d.days - 1))::timestamp) AT TIME ZONE p_tz END
    FROM (SELECT coalesce((SELECT CASE WHEN jsonb_typeof(value) = 'number' THEN (value #>> '{}')::int END
                             FROM app_settings WHERE key = 'checkout_online_close_days'), 1) AS days) d
$$;
COMMENT ON FUNCTION online_sales_close(timestamptz, text) IS 'When online booking closes for a class starting at p_starts in time zone p_tz (checkout_online_close_days; NULL = until it starts) (0037).';
CREATE OR REPLACE FUNCTION trg_online_close_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.key = 'checkout_online_close_days' AND NEW.value IS DISTINCT FROM OLD.value THEN
    UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now();     -- the sessions trigger recomputes it
  END IF;
  RETURN NEW;
END $$;
UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now() - interval '1 day';
