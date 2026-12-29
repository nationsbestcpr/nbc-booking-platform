-- 0030 (12/29): an add-on's course can be limited to one format (blended or classroom), so add-ons follow
-- Enrollware's course types: Healthcare CEU access is offered with in-class First Aid/CPR/AED (415, 404) and BLS,
-- not with blended First Aid/CPR/AED (516, 514). NULL = both formats (as before).
ALTER TABLE addon_courses ADD COLUMN delivery_mode text
  CONSTRAINT addon_courses_delivery_mode_check CHECK (delivery_mode IN ('blended', 'classroom'));
COMMENT ON COLUMN addon_courses.delivery_mode IS
  'Only classes of this format (blended or classroom); NULL = both. Course + format = an Enrollware course type.';

-- The Enrollware add-on loaded 12/29 (code hcpm) had First Aid/CPR/AED in every format: classroom only, as in Enrollware.
UPDATE addon_courses c SET delivery_mode = 'classroom'
  FROM addons a, course_families f
 WHERE a.id = c.addon_id AND f.id = c.course_family_id
   AND a.code = 'hcpm' AND f.code = 'FA_CPR_AED' AND c.delivery_mode IS NULL;

-- Bring a Friend only with the courses Enrollware offers it on (First Aid/CPR/AED and BLS course types, not the
-- Instructor course 801). A list of course codes; a value that isn't a list means every course.
INSERT INTO app_settings (key, value, description) VALUES
  ('bring_a_friend_courses', '["FA_CPR_AED", "BLS"]',
   'Bring a Friend: the courses (by code) it''s offered with. As on Enrollware: not Instructor Training.')
ON CONFLICT (key) DO NOTHING;
