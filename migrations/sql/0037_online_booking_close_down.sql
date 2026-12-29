DROP TRIGGER IF EXISTS app_settings_online_close ON app_settings;
DROP FUNCTION IF EXISTS trg_online_close_setting();
DROP TRIGGER IF EXISTS sessions_sales_close ON sessions;
DROP FUNCTION IF EXISTS trg_session_sales_close();
DROP FUNCTION IF EXISTS online_sales_close(timestamptz, text);
UPDATE sessions SET sales_close_at = NULL;
DELETE FROM app_settings WHERE key = 'checkout_online_close_days';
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
  -- Public and phone sales also need the publish flag and an open sales window.
  -- (Waitlist offers run to the waitlist cut-off; invoice registrations skip holds.)
  IF TG_TABLE_NAME = 'seat_holds' THEN
    IF NEW.kind IN ('checkout', 'phone_link')
       AND (NOT s.is_published OR (s.sales_close_at IS NOT NULL AND now() >= s.sales_close_at)) THEN
      RAISE EXCEPTION 'session % is not on sale', NEW.session_id USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
