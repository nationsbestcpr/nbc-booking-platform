ALTER TABLE discount_codes DROP COLUMN IF EXISTS stripe_promotion_code_id, DROP COLUMN IF EXISTS stripe_coupon_id;
UPDATE booking_questions SET label = 'I agree to receive text messages from Nation''s Best CPR'
 WHERE label = 'Text me about my class: updates, reminders, cancellations and renewal notices';
UPDATE booking_questions SET label = 'Who may receive a copy of your certification?', kind = 'long_text', follow_up = NULL
 WHERE label = 'Would you like someone else to receive a copy of your certification?';
UPDATE booking_questions SET choices = array_remove(choices, 'Other') WHERE label = 'Occupation' AND kind = 'choice';
ALTER TABLE booking_questions DROP COLUMN IF EXISTS follow_up;
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_mail_zip, DROP CONSTRAINT IF EXISTS orders_mail_state,
  DROP COLUMN IF EXISTS mail_zip, DROP COLUMN IF EXISTS mail_state, DROP COLUMN IF EXISTS mail_city,
  DROP COLUMN IF EXISTS mail_line2, DROP COLUMN IF EXISTS mail_line1;
DELETE FROM app_settings WHERE key IN ('business_booking_max_seats', 'business_price_tiers');
