DELETE FROM app_settings WHERE key = 'bring_a_friend_courses';
ALTER TABLE addon_courses DROP COLUMN IF EXISTS delivery_mode;
