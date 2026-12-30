-- 0042: an online class's Zoom link (12/31). Enrollware sends every student of an online class the same link to
-- NBC's Zoom room (in the course's confirmation email), and the instructor starts that room from NBC's Zoom account.
-- virtual_join_url keeps that link: a class without a link of its own uses it, in the confirmation and on the
-- booking. An instructor (or the Ops Hub) can still give one class its own link.
INSERT INTO app_settings (key, value, description) VALUES
  ('virtual_join_url', '""',
   'Online classes: the Zoom link students get when their class has no link of its own (NBC''s shared Zoom room, as Enrollware sent it). Blank: they get the how-to-join text until the instructor adds a link.')
ON CONFLICT (key) DO NOTHING;
