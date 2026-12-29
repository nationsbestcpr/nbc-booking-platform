-- 0037: online booking closes before class day (12/29, Christopher: "dates for today are still able to be booked").
-- checkout_online_close_days (Business settings, Booking and checkout): online booking closes at midnight, class time,
-- at the start of the class day minus (days - 1). 1 (the default) = closes when the class day begins, so nothing sells
-- online on the day itself; 2 = closes the day before; 0 = sells online until the class starts.
-- Every class's sales_close_at follows it (trigger), and the seat_holds rule refuses a website checkout after it.
-- Customer service's phone bookings (Ops Hub, phone_link holds) still sell until the class starts.
INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_online_close_days', '1',
   'Online booking closes at midnight (class time), this many days ahead: 1 = when the class day starts, so no same-day booking online; 2 = a day earlier; 0 = sells until the class starts. Customer service can still book by phone until the class starts.')
ON CONFLICT (key) DO NOTHING;

CREATE OR REPLACE FUNCTION online_sales_close(p_starts timestamptz, p_tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN d.days <= 0 THEN NULL
              ELSE ((((p_starts AT TIME ZONE p_tz)::date) - (d.days - 1))::timestamp) AT TIME ZONE p_tz END
    FROM (SELECT coalesce((SELECT CASE WHEN jsonb_typeof(value) = 'number' THEN (value #>> '{}')::int END
                             FROM app_settings WHERE key = 'checkout_online_close_days'), 1) AS days) d
$$;
COMMENT ON FUNCTION online_sales_close(timestamptz, text) IS 'When online booking closes for a class starting at p_starts in time zone p_tz (checkout_online_close_days; NULL = until it starts) (0037).';

CREATE OR REPLACE FUNCTION trg_session_sales_close() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.sales_close_at := online_sales_close(NEW.starts_at, NEW.time_zone);
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS sessions_sales_close ON sessions;
CREATE TRIGGER sessions_sales_close BEFORE INSERT OR UPDATE OF starts_at, time_zone, sales_close_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_sales_close();

-- Changing the setting moves every class that hasn't started.
CREATE OR REPLACE FUNCTION trg_online_close_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.key = 'checkout_online_close_days' AND NEW.value IS DISTINCT FROM OLD.value THEN
    UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now();     -- the sessions trigger recomputes it
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS app_settings_online_close ON app_settings;
CREATE TRIGGER app_settings_online_close AFTER UPDATE OF value ON app_settings
  FOR EACH ROW EXECUTE FUNCTION trg_online_close_setting();

UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now() - interval '1 day';

-- Website checkouts stop at sales close; phone bookings (customer service) run until the class starts.
CREATE OR REPLACE FUNCTION trg_hold_requires_live_session() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s record;
BEGIN
  SELECT se.status, se.is_published, se.starts_at, se.sales_close_at, m.booking_system
    INTO s
    FROM sessions se JOIN metros m ON m.id = se.metro_id
   WHERE se.id = NEW.session_id;
  IF s.status <> 'scheduled' OR s.booking_system <> 'engine' OR s.starts_at <= now() THEN
    RAISE EXCEPTION 'session % is not open for booking (status %, metro on %)',
      NEW.session_id, s.status, s.booking_system USING ERRCODE = 'check_violation';
  END IF;
  -- Public and phone sales also need the publish flag; website checkouts also need an open sales window (0037).
  -- (Waitlist offers run to the waitlist cut-off; invoice registrations skip holds.)
  IF TG_TABLE_NAME = 'seat_holds' THEN
    IF (NEW.kind IN ('checkout', 'phone_link') AND NOT s.is_published)
       OR (NEW.kind = 'checkout' AND s.sales_close_at IS NOT NULL AND now() >= s.sales_close_at) THEN
      RAISE EXCEPTION 'session % is not on sale', NEW.session_id USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
