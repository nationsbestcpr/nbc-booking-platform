-- 0041: the 12/29 2:30 PM test review (Bre, Celine, Christopher).
-- 1. Every registration gives a mailing address (street, apartment or suite, city, state, ZIP): laminated cards
--    are mailed there, and a virtual kit ships there (no second address): orders.mail_*.
-- 2. Business bookings: up to business_booking_max_seats online (regular pricing goes to 24 seats; 25 or more is
--    priced by the team), and optional price tiers (business_price_tiers, waiting on Mark's breakdown).
-- 3. Booking questions can ask for a contact when the answer is Yes (follow_up = 'contact'): the certificate copy
--    question becomes yes or no, and only a Yes asks for that person's name and email.
-- 4. Enrollware's questions, as the review asked: "Other" on the occupation list; the text message consent lists
--    only class updates, reminders, cancellations and renewal notices.
-- 5. Discount (DC-) codes are made in Stripe too, so Stripe applies them: discount_codes.stripe_*.
INSERT INTO app_settings (key, value, description) VALUES
  ('business_booking_max_seats', '24',
   'A business can book up to this many seats online. Bigger groups are priced by the team (the page says to contact us).'),
  ('business_price_tiers', '[]',
   'Business booking price tiers: a list of {"min_seats": n, "percent_off": p} or {"min_seats": n, "off_cents": c}, the discount per seat once a business books at least n seats. Empty: business seats cost the same as individual ones.')
ON CONFLICT (key) DO NOTHING;
UPDATE app_settings SET description = 'The online-only courses listed under "Online courses" in the class search: a list of {"name", "note", "price_cents", "url", "certification"} (certification true or false, shown on each course).'
 WHERE key = 'online_courses';

ALTER TABLE orders
  ADD COLUMN mail_line1 text,
  ADD COLUMN mail_line2 text,
  ADD COLUMN mail_city  text,
  ADD COLUMN mail_state text,
  ADD COLUMN mail_zip   text,
  ADD CONSTRAINT orders_mail_state CHECK (mail_state IS NULL OR mail_state ~ '^[A-Z]{2}$'),
  ADD CONSTRAINT orders_mail_zip CHECK (mail_zip IS NULL OR mail_zip ~ '^[0-9]{5}(-[0-9]{4})?$');
COMMENT ON COLUMN orders.mail_line1 IS 'The buyer''s mailing address (0041): laminated cards are mailed here and virtual kits ship here. GHL keeps the contact''s own address.';

ALTER TABLE booking_questions
  ADD COLUMN follow_up text CONSTRAINT booking_questions_follow_up CHECK (follow_up IS NULL OR (follow_up = 'contact' AND kind = 'yes_no'));
COMMENT ON COLUMN booking_questions.follow_up IS 'contact: a Yes asks for a person''s name and email (0041, the certificate copy question).';

UPDATE booking_questions SET choices = choices || ARRAY['Other']
 WHERE label = 'Occupation' AND kind = 'choice' AND NOT ('Other' = ANY (choices));
UPDATE booking_questions
   SET label = 'Would you like someone else to receive a copy of your certification?',
       help_text = 'For example your employer or school. To protect your privacy, we only release a copy to the person you name here.',
       kind = 'yes_no', choices = '{}', follow_up = 'contact', updated_at = now()
 WHERE label = 'Who may receive a copy of your certification?';
UPDATE booking_questions
   SET label = 'Text me about my class: updates, reminders, cancellations and renewal notices',
       help_text = NULL, updated_at = now()
 WHERE label = 'I agree to receive text messages from Nation''s Best CPR';

ALTER TABLE discount_codes
  ADD COLUMN stripe_coupon_id text,
  ADD COLUMN stripe_promotion_code_id text;
COMMENT ON COLUMN discount_codes.stripe_promotion_code_id IS 'The same code in Stripe (0041): checkout hands it to Stripe, which takes the discount off.';
