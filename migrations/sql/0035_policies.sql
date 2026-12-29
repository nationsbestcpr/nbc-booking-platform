-- 0035 (12/29, build checklist item 20 / e28): NBC's refund and transfer policies, word for word from the Ops Hub's
-- NBC Terms (the 2026 Chargeback Template Terms & Conditions Bre keeps), and the rules the desk uses to suggest a fee
-- or a refund. A later version is added with a new version label; orders keep the version their buyer accepted.
INSERT INTO policy_versions (kind, version, title, body_markdown, rules, effective_from, approved_by) VALUES
  ('booking_terms', '2026-12', 'Class terms', '**Refunds and transfers.** Refunds will be granted to those who cancel 7 days prior to the class. Students may transfer to a different class at no additional cost if they notify us at least 24 hours in advance of their originally scheduled class.

**Less than 24 hours before class.** If notice is given less than 24 hours before the class, the class fee will be lost. Students may re-register for 50% off their new class fee. Only 1 transfer per student, and once a transfer has been completed, no refunds will be granted. Once a class begins, there will be no transfers or refunds. A missed class does not constitute services not received, a defective service, or merchant non-performance.

**Arriving late.** 5 minutes for blended classes; 15 minutes for full-day classes. You will not be allowed to attend if you are late and will be required to register with full payment for another class.

**Blended classes.** Blended Learning Classes REQUIRE the online training to be COMPLETE BEFORE the in-person class. Access to the online coursework is provided via email upon completion of registration.

**Weather.** Nation''s Best CPR follows local school closings and county government offices/libraries as a guideline for cancellations. If a class is held and students do not attend, registration is lost, and a new class registration will be required. All cancellation/transfer fees remain in effect.

**Virtual class kits.** VIRTUAL CLASS KITS are non-refundable.

**Online-only courses.** ONLINE ONLY courses are non-refundable.', NULL, '2026-12-01', 'NBC Terms (Chargeback Template T&C 2026), from the Ops Hub; loaded 12/29 for Bre''s checklist e28'),
  ('instructor_course_terms', '2026-12', 'Instructor Training terms', 'Refunds will be granted to those who cancel 14 days prior to the class. A transfer requested 7-13 days prior to class is charged $60. A transfer requested 4-6 days prior to class is charged 50% of the registration fee. All prerequisites must be completed no less than 3 days prior to the class, and there are no transfers or refunds granted 3 days or less prior to the class start date. Only 1 paid transfer per student; once a transfer has been completed, no refunds will be granted. 5 students are required to hold an Instructor Training class.', NULL, '2026-12-01', 'NBC Terms (Chargeback Template T&C 2026), from the Ops Hub; loaded 12/29 for Bre''s checklist e28'),
  ('refund_transfer_rules', '2026-12', 'Refund and transfer rules', 'The rules the desk uses to suggest a fee or a refund: refunds in full up to 7 days before class; one free transfer up to 24 hours before; inside 24 hours the fee is lost and the student may re-register at 50% off; no change once class starts. Instructor Training: refund up to 14 days before; a transfer 7-13 days before is $60, 4-6 days before is 50% of the fee; nothing 3 days or less before. Virtual kits and online-only courses are non-refundable.', '{"free_transfers": 1, "free_transfer_hours_before": 24, "transfer_fee_cents": 0, "refund_full_days_before": 7, "forfeit_hours_before": 24, "late_rebook_discount_pct": 50, "no_change_after_start": true, "instructor_training": {"refund_full_days_before": 14, "transfer_fee_cents_7_to_13_days": 6000, "transfer_fee_pct_4_to_6_days": 50, "no_change_days_before": 3, "paid_transfers": 1}, "non_refundable": ["virtual_kits", "online_only_courses"]}'::jsonb,
   '2026-12-01', 'NBC Terms (Chargeback Template T&C 2026), from the Ops Hub; loaded 12/29 for Bre''s checklist e28')
ON CONFLICT (kind, version) DO NOTHING;
