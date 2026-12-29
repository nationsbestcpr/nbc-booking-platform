DELETE FROM app_settings WHERE key IN ('virtual_kit_days', 'virtual_join_default');
ALTER TABLE order_addons DROP COLUMN registration_made_id;
ALTER TABLE order_addons DROP COLUMN session_id;
ALTER TABLE addons DROP COLUMN books_virtual_course;
ALTER TABLE registrations DROP COLUMN virtual_kit;
ALTER TABLE session_private_details DROP COLUMN join_notes;
ALTER TABLE session_private_details DROP COLUMN join_url;
ALTER TABLE sessions DROP CONSTRAINT sessions_no_room_overlap;
ALTER TABLE sessions ADD CONSTRAINT sessions_no_room_overlap
  EXCLUDE USING gist (room_id WITH =, time_range WITH &&) WHERE (status <> 'cancelled');
DROP TRIGGER sessions_virtual_site ON sessions;
DROP FUNCTION trg_session_virtual_site();
DELETE FROM session_products WHERE delivery_mode = 'virtual';
DELETE FROM session_airtable_records WHERE session_id IN (SELECT id FROM sessions WHERE delivery_mode = 'virtual');
DELETE FROM sessions WHERE delivery_mode = 'virtual';
DELETE FROM rooms WHERE site_id IN (SELECT id FROM sites WHERE is_virtual);
DELETE FROM sites WHERE is_virtual;
DELETE FROM metros WHERE is_virtual;
DROP INDEX sites_one_virtual;
DROP INDEX metros_one_virtual;
ALTER TABLE sites DROP COLUMN is_virtual;
ALTER TABLE metros DROP COLUMN is_virtual;
DELETE FROM products WHERE delivery_mode = 'virtual';
DELETE FROM booking_questions WHERE delivery_mode = 'virtual';
DELETE FROM addon_courses WHERE delivery_mode = 'virtual';
ALTER TABLE products DROP CONSTRAINT products_delivery_mode_check,
  ADD CONSTRAINT products_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom'));
ALTER TABLE sessions DROP CONSTRAINT sessions_delivery_mode_check,
  ADD CONSTRAINT sessions_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom'));
ALTER TABLE booking_questions DROP CONSTRAINT booking_questions_delivery_mode_check,
  ADD CONSTRAINT booking_questions_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom'));
ALTER TABLE addon_courses DROP CONSTRAINT addon_courses_delivery_mode_check,
  ADD CONSTRAINT addon_courses_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom'));
