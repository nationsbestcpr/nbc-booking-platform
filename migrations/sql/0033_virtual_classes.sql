-- 0033 (12/29, build checklist item 7, Bre's virtual email): virtual classes.
--
-- A virtual class is held on Zoom: no address and no room for the student. Inside the engine it sits on one
-- built-in location, "Online (Zoom)" in the city "Online", so instructor assignment, pay, close-out, rosters and
-- certificates work the same as for any class. One virtual session sells up to three courses from the same seats
-- (Adult & Pediatric, Adult, First Aid Only). Each student buys the kit for their course (shipped to them) or says
-- they already have one; the hub's shipping desk reads the shipments and adds tracking, which shows on the booking.

-- 1. Virtual is a class type everywhere a class type is checked.
ALTER TABLE products DROP CONSTRAINT products_delivery_mode_check,
  ADD CONSTRAINT products_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom', 'virtual'));
ALTER TABLE sessions DROP CONSTRAINT sessions_delivery_mode_check,
  ADD CONSTRAINT sessions_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom', 'virtual'));
ALTER TABLE booking_questions DROP CONSTRAINT booking_questions_delivery_mode_check,
  ADD CONSTRAINT booking_questions_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom', 'virtual'));
ALTER TABLE addon_courses DROP CONSTRAINT addon_courses_delivery_mode_check,
  ADD CONSTRAINT addon_courses_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom', 'virtual'));

-- 2. The built-in online city and location (one of each).
ALTER TABLE metros ADD COLUMN is_virtual boolean NOT NULL DEFAULT false;
ALTER TABLE sites ADD COLUMN is_virtual boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX metros_one_virtual ON metros ((true)) WHERE is_virtual;
CREATE UNIQUE INDEX sites_one_virtual ON sites ((true)) WHERE is_virtual;

-- The online city books where the other cities book: on the engine once any city has switched.
INSERT INTO metros (slug, name, state_code, market_code, time_zone, booking_system, cutover_at, is_virtual)
SELECT 'online', 'Online', 'VA', 'VIRTUAL', 'America/New_York',
       CASE WHEN EXISTS (SELECT 1 FROM metros WHERE booking_system = 'engine') THEN 'engine' ELSE 'enrollware' END,
       CASE WHEN EXISTS (SELECT 1 FROM metros WHERE booking_system = 'engine') THEN now() END, true
ON CONFLICT (slug) DO UPDATE SET is_virtual = true;
INSERT INTO sites (metro_id, slug, name, address_line1, city, state_code, postal_code, time_zone, is_virtual)
SELECT id, 'online', 'Online (Zoom)', 'Online', 'Online', 'VA', '00000', 'America/New_York', true
  FROM metros WHERE slug = 'online'
ON CONFLICT (metro_id, slug) DO UPDATE SET is_virtual = true;
INSERT INTO rooms (site_id, name, max_student_count)
SELECT id, 'Zoom', 50 FROM sites WHERE is_virtual
ON CONFLICT (site_id, name) DO NOTHING;

-- 3. A virtual class is on the online location, and only a virtual class is. Online classes may run at the same
--    time (each instructor has their own Zoom), so the one-class-per-room rule leaves them out.
CREATE OR REPLACE FUNCTION trg_session_virtual_site() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.delivery_mode = 'virtual') IS DISTINCT FROM (SELECT is_virtual FROM sites WHERE id = NEW.site_id) THEN
    RAISE EXCEPTION 'a virtual class must be on the online location, and only a virtual class can be (session %)',
      NEW.id USING ERRCODE = 'check_violation', HINT = 'nbc_virtual_site';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_virtual_site BEFORE INSERT OR UPDATE OF site_id, delivery_mode ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_virtual_site();

ALTER TABLE sessions DROP CONSTRAINT sessions_no_room_overlap;
ALTER TABLE sessions ADD CONSTRAINT sessions_no_room_overlap
  EXCLUDE USING gist (room_id WITH =, time_range WITH &&) WHERE (status <> 'cancelled' AND delivery_mode <> 'virtual');

-- 4. How students join, per class (private: never on public pages; the booked student and the instructor see it).
ALTER TABLE session_private_details ADD COLUMN join_url text CHECK (join_url ~ '^https://[^\s]+$');
ALTER TABLE session_private_details ADD COLUMN join_notes text;

-- 5. Each seat in a virtual class: the kit was bought with it, or the student has their own.
ALTER TABLE registrations ADD COLUMN virtual_kit text CHECK (virtual_kit IN ('bought', 'own'));

-- 6. The three kits (shipped; prices on the Add-ons page). Not offered as ordinary extras: the virtual booking form
--    asks about the kit for the course the student picks.
INSERT INTO addons (code, name, description, price_cents, per, show_on_booking_page, ships) VALUES
  ('virtual-adult-pediatric-kit', 'Virtual Adult & Pediatric First Aid/CPR/AED kit (shipping included)',
   'Adult manikin, infant manikin, AED trainer and first aid supplies, shipped to you with a prepaid return label.',
   8000, 'seat', false, true),
  ('virtual-adult-only-kit', 'Virtual Adult First Aid/CPR/AED kit (shipping included)',
   'Adult manikin, AED trainer and first aid supplies, shipped to you with a prepaid return label.',
   6000, 'seat', false, true),
  ('virtual-first-aid-only-kit', 'Virtual First Aid Only kit (shipping included)',
   'Limb trainer, gloves, gauze pads and a gauze roll, shipped to you.',
   1500, 'seat', false, true)
ON CONFLICT (code) DO UPDATE SET ships = true;

-- 7. An add-on that comes with a seat in a virtual class: BLS students add Virtual First Aid ("vfa") and pick the
--    class before finishing. The pick is kept on the add-on; once the booking is paid the engine enrolls them in it.
ALTER TABLE addons ADD COLUMN books_virtual_course text CHECK (books_virtual_course IN ('A&P', 'Adult', 'First Aid'));
ALTER TABLE order_addons ADD COLUMN session_id bigint REFERENCES sessions (id);
ALTER TABLE order_addons ADD COLUMN registration_made_id bigint REFERENCES registrations (id);
UPDATE addons SET books_virtual_course = 'First Aid' WHERE code = 'vfa';

-- 8. Settings.
INSERT INTO app_settings (key, value, description) VALUES
  ('virtual_kit_days', '7',
   'Virtual classes: a kit can be bought only for a class at least this many days away (time to ship it). Closer '
   'classes are for students who already have a kit.'),
  ('virtual_join_default', '"Your instructor emails the Zoom link the day before class. Join 10 minutes early from a computer with a camera, with your kit open beside you."',
   'Virtual classes: how to join, when a class has no Zoom link of its own yet (shown in the confirmation and on the booking).')
ON CONFLICT (key) DO NOTHING;
