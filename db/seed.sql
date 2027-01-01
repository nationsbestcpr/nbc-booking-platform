-- =============================================================================
-- NBC Booking Engine — reference data
-- =============================================================================
-- Values here come from the NBC Booking Launch Hub (as of Oct 13–14, 2026).
-- Locations, sites, rooms, products and classes are NOT seeded: the Airtable
-- sync creates them. Settings marked "OPEN" still need a decision.
-- =============================================================================

BEGIN;

INSERT INTO course_families (code, name, slug, one_instructor_max, min_students_to_run) VALUES
  ('FA_CPR_AED', 'First Aid / CPR / AED',       'first-aid-cpr-aed', 12, NULL),
  ('BLS',        'Basic Life Support (BLS)',     'bls',                9, NULL),
  ('IT',         'Instructor Training',          'instructor-training', 6, 5);  -- "5 students are required to hold a class"

INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_hold_minutes',          '15',    'Seat hold while the customer pays on Stripe (decision D2).'),
  ('stripe_checkout_expiry_minutes', '30',    'Stripe minimum; the engine expires the session itself at the hold limit.'),
  ('waitlist_offer_hours',           '2',     'Pay window for a waitlist offer.'),
  ('waitlist_offer_window_local',    '{"start":"08:00","end":"18:00"}', 'Offers are sent only in these class-local hours.'),
  ('waitlist_cutoff_one_instructor_hours', '24', 'One-instructor locations: waitlist closes 24 h before class.'),
  ('waitlist_cutoff_co_instructor',  '{"local_time":"08:00","days_before":1,"sun_mon_use_saturday":true}',
                                     'Co-instructor locations: 8 AM the day before (Saturday 8 AM for Sunday/Monday classes).'),
  ('waitlist_demand_alert_one_instructor', '3', 'Waiting count that triggers the second-session alert to the OTL.'),
  ('waitlist_enroll_cutoff_hours', '24', 'Waiting list: a freed seat is charged to the saved card and given only up to this many hours before class; the list closes then.'),
  ('waitlist_card_minutes', '60', 'Waiting list: how long a new place waits for its card to be saved before it lapses.'),
  ('co_instructor_pay_cents',        '11000', 'Co-instructor pay used in the break-even formula ($110).'),
  ('certified_helper_pay_cents',     '5000', 'Pay for a certified helper on an Instructor Training class, per class, in cents.'),
  ('certified_helper_max',           '2', 'Most certified helpers on one Instructor Training class (the Red Cross needs 3 people practising: the candidates plus the helpers).'),
  ('certified_helper_cert_types',    '["ARC_FA_CPR_AED_INSTRUCTOR_R25", "ARC_BLS_INSTRUCTOR_R25", "ARC_INSTRUCTOR_TRAINER_R25"]', 'Certifications that let someone be a certified helper (Adult CPR/AED or higher), current on the class date.'),
  ('cert_cost_cents_per_student',    '1000',  'Cert cost per student used in the break-even formula ($10).'),
  ('rule_a_bands',                   '[{"days":[2,3],"pct":67},{"days":[4,6],"pct":50},{"days":[7,9],"pct":42},{"days":[10,14],"pct":33},{"days":[15,30],"pct":25}]',
                                     'Ops Hub trigger to start a co-instructor search (fill % by days out).'),
  ('coverage_alert_days',            '[21,14,7]', 'Days before class that an unassigned class alerts ops; 7 escalates to Jennifer or Bre.'),
  ('instructor_drop_deadline_days',  '7',     'Instructors may release a class up to this many days before it.'),
  ('hub_first_right_days',           '7',     'HUB metros (DFW, Richmond): first right of refusal window.'),
  ('large_refund_threshold_cents',   'null',  'OPEN: refund amount that needs manager approval (not set in the Oct 14 policy).'),
  ('retention_days_client_ip',       '90',    'Purge orders.client_ip / user agent after this many days (proposed).'),
  ('retention_days_webhook_payload', '30',    'Purge webhook_events.payload after this many days (proposed).'),
  ('ghl_custom_field_ids',           '{}',    'GHL custom field ids (session id, site, date, product, Reg Type, UTMs). Differ between sandbox and live.'),
  ('environment',                    '"local"', 'local | staging | production. Set per database; staging uses Stripe test mode and GHL Sandbox 2.'),
  ('airtable_writeback_enabled',     'false', 'Only production writes back to the NBC Master Base (there is one base; staging must not write to it).'),
  ('customer_service_contact',       '{"email":"info@nationsbestcpr.com"}', 'Shown in the "Offer expired" message (waitlist rules §10, recommended).'),
  ('same_course_block_months',       '18',
   'One email can''t book the same course again within this many months of another class of it (Nov 6 decision). 0 turns the rule off.'),
  ('bring_a_friend_enabled',         'true',
   'Offer "Bring a friend" on the booking page and again on the confirmation page.'),
  ('bring_a_friend_discount_cents',  'null',
   'OPEN: discount on a friend''s seat (to confirm). Empty means the friend pays the class price.'),
  ('invite_link_days',               '60',
   'How long the link in an attendee''s invite works (someone booked them a seat).'),
  ('ghl_tags',
   '{"student":"nbc-student","booked_self":"nbc-booked-self","booked_by_other":"nbc-booked-by-someone-else","booker":"nbc-booker","bring_a_friend":"nbc-bring-a-friend","send_invite":"nbc-send-invite","course_prefix":"nbc-course-","city_prefix":"nbc-city-","addon_prefix":"nbc-addon-","payment_link":"nbc-send-payment-link","class_moved":"nbc-class-moved","waitlist":"nbc-waitlist","waitlist_offer":"nbc-waitlist-offer","offer_expired":"nbc-offer-expired","waitlist_no_seat":"nbc-waitlist-no-seat"}',
   'Tags the engine puts on GHL contacts. GHL workflows (emails from templates) start on them; change a name here if a workflow uses another.'),
  ('phone_link_hold_minutes',        '120',
   'How long a payment link sent by customer service holds the seats (30 to 1440 minutes, Stripe''s limits). OPEN: confirm (hub open item 12).'),
  ('invoice_due_days',               '30',
   'Days until an invoice or PO booking is due, unless customer service picks another date. OPEN: NBC''s invoice terms (Jennifer).'),
  ('attendance_instructor_days',     '7',
   'Instructors can mark attendance from class day until this many days after it. Office staff with the attendance permission can mark any time.');

-- -----------------------------------------------------------------------------
-- Roles (one dashboard each) and permissions
-- -----------------------------------------------------------------------------
-- sort_order decides which role the app treats as someone's main one after sign-in.
INSERT INTO roles (code, name, description, dashboard_key, sign_in_method, is_staff, is_self_service, grants_all, is_scopable, sort_order) VALUES
  ('admin',             'Superadmin',                'Everything: people and roles, API keys, and every desk action (through the API or the fallback pages).', 'admin',             'microsoft', true,  false, true,  false, 10),
  ('manager',           'Manager',                   'Customer service plus large refunds, extra seats over the limit and the audit log.', 'manager',           'microsoft', true,  false, false, true,  20),
  ('customer_service',  'Customer service',          'Find classes and students; book by phone or invoice; transfer, cancel, refund within policy.', 'customer_service', 'microsoft', true, false, false, true, 30),
  ('operations',        'Operations',                'Teaching side: post classes to instructors, approve who teaches, add helpers, coverage.',     'operations',       'microsoft', true, false, false, true, 40),
  ('helper_recruiting', 'Helper instructor recruiting', 'Gets alerts when a waiting list justifies a helper instructor; sees demand and coverage.', 'helper_recruiting', 'microsoft', true, false, false, true, 50),
  ('location_approver', 'Second-class approver',     'Gets alerts when a small room has enough people waiting for a second class.',      'location_approver', 'microsoft', true,  false, false, true,  60),
  ('viewer',            'Viewer',                    'Read-only overview: classes, waiting lists, coverage and reports.',                'viewer',            'microsoft', true,  false, false, true,  70),
  ('instructor',        'Instructor',                'Own classes only: requests, schedule, class lists, attendance, availability, pay. Same role whether lead or helper in a class.', 'instructor', 'password', false, false, false, false, 80),
  ('student',           'Student',                   'Has booked a class: sees their bookings and certificates. Granted automatically when a seat is paid for.', 'student', 'password', false, true, false, false, 90),
  ('user',              'User',                      'Anyone with an account: browse and book classes, manage their profile. Every new account starts here.',     'user',    'password', false, true, false, false, 100);

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  -- Classes
  ('class.view',               'Classes',     'See every class, live seat numbers and class lists', false),
  ('class.packet_view',        'Classes',     'See private class details (access code, on-site contact)', false),
  ('class.roster_export',      'Classes',     'Export a class list for the Red Cross', false),
  ('class.capacity_override',  'Classes',     'Add seats beyond a class''s limit (with a reason)', false),
  ('class.sync_now',           'Classes',     'Pull a class from the planning spreadsheet right now', false),
  ('class.red_cross_number',   'Classes',     'Record a class''s Red Cross class number (CLS)', false),
  -- Students and bookings
  ('student.view',             'Students',    'Find students; see their bookings, payments, transfers, notes and messages', false),
  ('student.edit',             'Students',    'Fix a student''s name, email or phone; resend the confirmation', false),
  ('student.note',             'Students',    'Add notes', false),
  ('booking.create_phone',     'Bookings',    'Book a caller by sending a payment link', false),
  ('booking.create_invoice',   'Bookings',    'Book a company on an invoice or purchase order', false),
  ('booking.transfer',         'Bookings',    'Move a student to another class', false),
  ('booking.transfer_bulk',    'Bookings',    'Move all students of a cancelled class, or send pick-a-date links', false),
  ('booking.cancel',           'Bookings',    'Cancel a booking', false),
  ('booking.attendance',       'Bookings',    'Check students in and mark Complete / No Show on any class', false),
  ('shipping.manage',          'Bookings',    'Mark kits and supplies shipped, with tracking; fix a shipping address', false),
  -- Money
  ('payment.view',             'Money',       'See payments and refunds', false),
  ('refund.issue',             'Money',       'Refund within the written policy, below the large-refund threshold', false),
  ('refund.approve_large',     'Money',       'Approve refunds above the large-refund threshold', false),
  ('payment.charge_saved_card', 'Money',      'Charge the card a customer saved at checkout (a price difference)', false),
  -- Waiting lists
  ('waitlist.view',            'Waiting lists', 'See waiting lists and offers', false),
  ('waitlist.manage',          'Waiting lists', 'Remove people; re-offer a seat after "Offer expired"', false),
  -- Teaching (office side)
  ('instructor.view',          'Teaching',    'See instructor profiles, certifications and availability', false),
  ('instructor.manage',        'Teaching',    'Add instructors, verify certifications and equipment, invite to the portal', false),
  ('teaching.coverage_view',   'Teaching',    'See classes that still need an instructor', false),
  ('teaching.post_offer',      'Teaching',    'Post classes for instructors to request', false),
  ('teaching.award',           'Teaching',    'Approve who teaches a class', false),
  ('teaching.helper_assign',   'Teaching',    'Add or remove a helper instructor or a certified helper', false),
  ('pay.view_all',             'Teaching',    'See every instructor pay record', false),
  ('pay.approve',              'Teaching',    'Approve pay records for export to bookkeeping', false),
  ('pay.adjust',               'Teaching',    'Add extra pay for an instructor (special pay) and mark it paid', false),
  -- Alerts (who receives them)
  ('alert.coverage',           'Alerts',      'Receive 21 / 14 / 7-day "no instructor yet" alerts', false),
  ('alert.helper_demand',      'Alerts',      'Receive "waiting list justifies a helper instructor" alerts', false),
  ('alert.second_session',     'Alerts',      'Receive "enough waiting for a second class" alerts', false),
  -- Instructor's own records
  ('own.classes_view',         'My teaching', 'My classes: live seats, waiting count, class list and private details', true),
  ('own.attendance',           'My teaching', 'Check in and mark my students Complete / No Show', true),
  ('own.roster_export',        'My teaching', 'Export my class list for the Red Cross', true),
  ('own.offers_request',       'My teaching', 'See open classes I qualify for and request them', true),
  ('own.class_release',        'My teaching', 'Release a class up to 7 days before it', true),
  ('own.availability_manage',  'My teaching', 'Set my availability and time off', true),
  ('own.certs_view',           'My teaching', 'See my certifications and expiry dates', true),
  ('own.pay_view',             'My teaching', 'See my pay records', true),
  -- Customer self-service
  ('self.profile_manage',      'My account',  'Update my name, email, phone and password', true),
  ('self.book',                'My account',  'Book classes for myself or a group', true),
  ('self.bookings_view',       'My account',  'See my bookings, receipts and certificates', true),
  -- Administration
  ('user.manage',              'Admin',       'Invite people; grant and revoke roles', false),
  ('api_key.manage',           'Admin',       'Create and switch off the keys other tools (the NBC Ops Hub) use to call the booking engine', false),
  ('role.manage',              'Admin',       'Change which permissions each role grants', false),
  ('user.impersonate',         'Admin',       'View the app as another account (read-only), to see what they see', false),
  ('settings.manage',          'Admin',       'Change business settings (hold minutes, alert days, ...)', false),
  ('booking_setup.manage',     'Admin',       'Add and change booking questions and add-ons', false),
  ('content.edit',             'Admin',       'Edit public page wording', false),
  ('content.approve',          'Admin',       'Approve public page wording', false),
  ('system.health_view',       'Admin',       'See sync status, the unsynced list and data problems', false),
  ('system.issue_resolve',     'Admin',       'Mark data problems resolved', false),
  ('audit.view',               'Admin',       'See the full action log', false),
  ('report.view',              'Admin',       'See reports and numbers', false);

-- The Integrations page (system.health_view, system.issue_resolve) is admin-only (0006).

-- customer_service
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'customer_service', unnest(ARRAY[
  'class.view', 'student.view', 'student.edit', 'student.note',
  'booking.create_phone', 'booking.create_invoice', 'booking.transfer', 'booking.transfer_bulk', 'booking.cancel',
  'payment.view', 'refund.issue', 'waitlist.view', 'waitlist.manage',
  'shipping.manage', 'payment.charge_saved_card']);

-- manager = customer service + the manager-only decisions
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'manager', permission_code FROM role_permissions WHERE role_code = 'customer_service'
UNION
SELECT 'manager', unnest(ARRAY[
  'refund.approve_large', 'class.capacity_override', 'class.packet_view', 'booking.attendance',
  'teaching.coverage_view', 'audit.view', 'report.view', 'content.approve',
  'class.red_cross_number', 'pay.adjust']);

-- operations
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'operations', unnest(ARRAY[
  'class.view', 'class.packet_view', 'class.roster_export', 'class.sync_now', 'booking.attendance',
  'waitlist.view', 'instructor.view', 'instructor.manage',
  'teaching.coverage_view', 'teaching.post_offer', 'teaching.award', 'teaching.helper_assign',
  'pay.view_all', 'alert.coverage', 'content.edit', 'class.red_cross_number', 'pay.adjust']);

-- helper_recruiting
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'helper_recruiting', unnest(ARRAY[
  'class.view', 'waitlist.view', 'instructor.view', 'teaching.coverage_view', 'alert.helper_demand']);

-- location_approver
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'location_approver', unnest(ARRAY['class.view', 'waitlist.view', 'alert.second_session']);

-- viewer
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'viewer', unnest(ARRAY['class.view', 'waitlist.view', 'teaching.coverage_view', 'report.view']);

-- user (every account) and student (has booked)
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'user', unnest(ARRAY['self.profile_manage', 'self.book']);
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'student', unnest(ARRAY['self.profile_manage', 'self.book', 'self.bookings_view']);

-- instructor (lead or helper: same permissions; limited to their own classes)
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'instructor', code FROM permissions WHERE code LIKE 'own.%';

COMMIT;

-- Airtable's three r.25 instructor certifications, and what each lets someone teach (0011).
INSERT INTO cert_type_course_families (cert_type, course_family_id)
SELECT c.cert_type, f.id FROM (VALUES ('ARC_FA_CPR_AED_INSTRUCTOR_R25', 'FA_CPR_AED'),
                                      ('ARC_BLS_INSTRUCTOR_R25', 'BLS'),
                                      ('ARC_INSTRUCTOR_TRAINER_R25', 'IT')) AS c (cert_type, family)
  JOIN course_families f ON f.code = c.family;

-- Running without Enrollware (0012).
INSERT INTO app_settings (key, value, description) VALUES
  ('enrollware_retired', 'false',
   'Enrollware no longer takes bookings: every city books here, and new cities from Airtable start here too (Superadmin → Enrollware cutover).'),
  ('confirm_days_before', '5',
   'Instructors confirm a class in the portal from this many days before it.');
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('system.cutover',      'Admin',    'Move every city off Enrollware and import Enrollware''s registrations', false),
  ('instructor.requests', 'Teaching', 'See and close instructors'' availability changes and "can''t teach" notices', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT DISTINCT role_code, 'instructor.requests' FROM role_permissions WHERE permission_code = 'instructor.manage';

-- Instructor bids (0013).
INSERT INTO app_settings (key, value, description) VALUES
  ('bids_hub_first_days', '7',
   'HUB cities: a class newly open for bids is shown only to that city''s HUB instructors for this many days, then to every qualified instructor.'),
  ('bids_days_ahead', '120',
   'Published classes with no instructor that start within this many days are opened for bids.'),
  ('bids_notice_hour', '9',
   'Hour (US Eastern) after which the day''s "new classes open for you" notice is queued to GHL for each instructor.'),
  ('bids_notice_last_on', 'null',
   'Set by the worker: the Eastern date of the last "new classes open for you" run.');

-- Vendor applications (0015).
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('vendor_application.view', 'Recruiting', 'See vendor instructor applications and open their uploaded documents', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, 'vendor_application.view' FROM (VALUES ('operations'), ('manager')) AS v (r);
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_intro_video_url', 'null',
   'The "Becoming an NBC Vendor" video on /become-a-vendor: a YouTube or Vimeo link, or a direct .mp4 file. Empty: applicants read a short overview instead.');

-- Vendor application review (0016): the built-in statuses, permissions and check settings.
INSERT INTO vendor_application_statuses (code, label, stage, applicant_message, staff_note, built_in, sort_order) VALUES
  ('applied', 'Applied', 'checking',
   'We have your application and are checking your documents. This usually takes a few minutes.',
   'Set when the application is sent. The automatic checks move it on when every document has been read.', true, 10),
  ('needs_fix', 'Needs fix', 'waiting_on_applicant',
   'One or more of your documents needs to be uploaded again. Each one below says why.',
   'A document failed a check the applicant can fix. The applicant uploads a new one from their account; it is checked again.', true, 20),
  ('bridge_course', 'Bridge course', 'waiting_on_applicant',
   'Your instructor certificate is from AHA or HSI. Take the free virtual Red Cross Bridge Course, then upload your new Red Cross instructor certificate below.',
   'Instructor certificate from AHA or HSI only. The applicant uploads the new Red Cross certificate; it is checked again.', true, 30),
  ('manual_review', 'Manual review', 'with_staff',
   'Vendor Relations is reviewing your application. We''ll be in touch.',
   'A check wasn''t sure, or the background check needs a decision. Decide each flagged document, then set the next status.', true, 40),
  ('verified', 'Verified', 'approved',
   'All your documents passed. Vendor Relations will contact you to book your onboarding call.',
   'Every required document passed. Next: the onboarding call.', true, 50),
  ('call_booked', 'Call booked', 'approved',
   'Your onboarding call with Vendor Relations is booked.',
   'Onboarding call scheduled.', true, 60),
  ('signed', 'Signed', 'approved',
   'Your onboarding call is done. Next: the Enrollware tutorial.',
   'Onboarding call done; the Professional Responsibilities Agreement and Handbook are in. Next: the Enrollware tutorial.', true, 70),
  ('active', 'Active', 'active',
   'You''re an active NBC vendor instructor and can request classes.',
   'Enrollware tutorial done; class bidding on.', true, 80),
  ('not_vendor_eligible', 'Not vendor-eligible', 'closed',
   'Thank you for applying. We''re not able to move forward with your vendor application at this time.',
   'Over 2 hours from every location, not willing to drive, or short on equipment.', true, 90),
  ('declined', 'Declined', 'closed',
   'Thank you for applying. We''re not able to move forward with your application.',
   'Disqualifying background check. The applicant is never told the reason.', true, 100),
  ('withdrawn', 'Withdrawn', 'closed',
   'Your application was withdrawn. To apply again, contact Vendor Relations.',
   'The applicant withdrew, or asked us to close it.', true, 110);
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('vendor_application.manage', 'Recruiting',
   'Change a vendor application''s status (with a note), decide flagged documents, write notes and check documents again', false),
  ('vendor_application.statuses', 'Recruiting', 'Add and edit the custom vendor application statuses', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, 'vendor_application.manage' FROM (VALUES ('operations'), ('manager')) AS v (r);
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_checks_min_confidence', '0.8',
   'Vendor document checks: a reading Claude is less sure of than this (0 to 1) goes to manual review instead of passing or failing.'),
  ('vendor_checks_auto_decline', 'false',
   'Vendor document checks: true declines an application whose background check Claude reads as disqualifying; false (the default) sends it to manual review for a person to decide.'),
  ('vendor_background_check_max_age_days', 'null',
   'Vendor document checks: how recent the background check report must be, in days. Empty: no limit (open decision in the build spec).');

-- Which websites may embed the vendor application (0017).
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_form_embed_sites', '"*"',
   'Websites that may show /become-a-vendor in a frame, separated by spaces (https://example.com, https://*.example.com). * means any website.');

-- Three ways to apply and the Associate Partner application (0018).
INSERT INTO vendor_form_downloads (code, label, sort_order, link_url) VALUES
  ('w9', 'W-9 form', 10, 'https://www.irs.gov/pub/irs-pdf/fw9.pdf'),
  ('instructor_handbook', 'Instructor Handbook', 20, NULL),
  ('responsibilities_agreement', 'Professional Responsibilities Agreement', 30, NULL);
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('associate_application.view', 'Recruiting', 'See Associate Partner applications', false),
  ('associate_application.manage', 'Recruiting',
   'Change an Associate Partner application''s status (with a note) and write notes', false);
INSERT INTO role_permissions (role_code, permission_code)
SELECT r, p FROM (VALUES ('operations'), ('manager')) AS v (r),
                 (VALUES ('associate_application.view'), ('associate_application.manage')) AS q (p);

-- Certificates read at upload, terms and signatures (0019).
INSERT INTO app_settings (key, value, description) VALUES
  ('recruiting_bridge_url', '"https://www.redcross.org/take-a-class/instructor-training/bridge-courses"',
   'Instructor application: the Red Cross Instructor Bridge page shown to applicants whose certificates are not Red Cross.'),
  ('recruiting_red_cross_rule', '"any_instructor"',
   'Instructor application: the Red Cross certificate a vendor applicant needs. any_instructor: any current Red Cross instructor or instructor trainer certificate; fa_cpr_aed: a Red Cross First Aid/CPR/AED instructor (or instructor trainer) certificate.'),
  ('associate_terms', to_jsonb($t$This form serves as an agreement between Nation's Best CPR and the respondent. This agreement is not the final step in the process and respondent will be contacted by an American Red Cross representative to finalize the transition to Associate.

I acknowledge the desire to establish, or change my instructor status to, an Associate Partner through American Red Cross. Associate status with American Red Cross will be under Nation's Best CPR, LLC as the Primary Training Partner. All certification processing will be my responsibility as will upholding ARC training standards for certificate issuance. Payment for certifications will be made at the time of processing via Red Cross Learning Center.

Additionally, I/Company will be invoiced $10 per certification by Nation's Best CPR and will pay upon receipt, or no more than 5 days from receipt, to avoid termination of this agreement. Nation's Best CPR will invoice once per month for the certifications processed the month prior.

RCLC privileges remain under the control of the company as does all student data. I/Company will be responsible for providing blended learning links to relative students and, if applicable, posting classes on the Class Listing Service.

Associates must have a business name and carry general liability insurance.

At any time either party may submit a 30 day notice to the other party to terminate this agreement. Any outstanding fees will be owed under the current terms. Nation's Best CPR reserves the right to terminate the agreement in the case of non-payment of fees and/or behavior that violates ARC policy.

Current certification rate is $9.50. This rate may decrease but will not increase prior to January 2027.$t$::text),
   'Associate Partner terms the applicant reads and signs on the application (the ARC Associate Agreement form''s terms, word for word, without staff names). Changing the text changes the version recorded with new signatures.');

-- Four roles, one per account (0022): Superadmin, Customer service, Instructor, Student. The retired roles stay for
-- the history but grant nothing; Customer service takes their office permissions and Student takes User's.
INSERT INTO role_permissions (role_code, permission_code)
SELECT DISTINCT 'customer_service', permission_code FROM role_permissions
 WHERE role_code IN ('manager', 'operations', 'helper_recruiting', 'location_approver', 'viewer')
ON CONFLICT DO NOTHING;
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'student', permission_code FROM role_permissions WHERE role_code = 'user'
ON CONFLICT DO NOTHING;
DELETE FROM role_permissions
 WHERE role_code IN ('manager', 'operations', 'helper_recruiting', 'location_approver', 'viewer', 'user');
UPDATE roles SET is_retired = true,
       description = 'Retired 12/17: its people and permissions moved to ' ||
                     CASE code WHEN 'user' THEN 'Student.' ELSE 'Customer service.' END
 WHERE code IN ('manager', 'operations', 'helper_recruiting', 'location_approver', 'viewer', 'user');
UPDATE roles SET description = 'All office work: students and bookings, refunds and their approval, extra seats, '
                               'classes, instructors and teaching, recruiting, pay, alerts and reports. People, '
                               'roles, API keys and settings stay with the Superadmin.'
 WHERE code = 'customer_service';
UPDATE roles SET description = 'Every customer account: book classes, see their bookings, receipts and '
                               'certificates. Given when the account is made. Instructor and staff accounts '
                               'never hold it: they book with a separate student account.'
 WHERE code = 'student';

-- Self-service transfers, credit codes and certificate links (0024).
INSERT INTO app_settings (key, value, description) VALUES
  ('transfer_cutoff_hours', '24',
   'Transfers: no move inside this many hours of either class (self-service, or a customer''s request to customer service).'),
  ('self_transfer_days', '14',
   'Self-service transfers: classes starting within this many days are offered.'),
  ('self_transfer_miles', '15',
   'Self-service transfers: classes within this many miles of the booked location are offered.'),
  ('self_transfers_per_seat', '1',
   'Self-service transfers: how many times a student can move one seat themselves (a class NBC cancelled doesn''t count).'),
  ('credit_valid_days', '365',
   'Credit codes: how many days a new credit code can be used.'),
  ('credit_reminder_days', '30',
   'Credit codes: remind the holder of an unused credit this often (in days); 0 sends no reminders.'),
  ('certificate_delay_hours', '24',
   'Certificates: the student''s page shows a delay notice when no certificate link is recorded this many hours after class.'),
  ('class_search_embed_sites', '"*"',
   'Class search on another website: the sites allowed to show it in a frame, separated by spaces (* for any website).');
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('booking.credit',     'Bookings', 'Turn a booked seat into a credit code', false),
  ('certificate.record', 'Bookings', 'Record a student''s Red Cross certificate link', false);
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'booking.credit'), ('customer_service', 'certificate.record');

-- Team alerts, confirm reminders, Airtable write-back, reports, community link, Enrollware history (0025).
INSERT INTO app_settings (key, value, description) VALUES
  ('community_url', '""',
   'Student portal: the address of the NBC community in GHL (blank hides the link).'),
  ('unconfirmed_alert_hours', '36',
   'Instructors: alert vendor relations when an assigned instructor hasn''t confirmed this many hours before class.'),
  ('confirm_reminder_hours', '20',
   'Instructors: hours between confirm reminders to an instructor who hasn''t confirmed a class.'),
  ('airtable_instructor_writeback', 'false',
   'Instructors: write availability changes to Airtable''s Instructors table when the team approves them.');
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('alerts.view',    'Oversight', 'See team alerts and mark them handled', false),
  ('reports.view',   'Oversight', 'See manager reports (bookings, money, classes)', false),
  ('history.view',   'Bookings',  'See a student''s Enrollware history', false);
INSERT INTO role_permissions (role_code, permission_code)
VALUES ('customer_service', 'alerts.view'), ('customer_service', 'history.view');

-- 0026: desk links, alert routing, helper-instructor cutoff, Bring a Friend price, birth dates
INSERT INTO app_settings (key, value, description) VALUES
  ('google_review_url', '""',
   'Desk: the Google review link customer service sends a student (blank: the action is off).'),
  ('class_survey_url', '""',
   'Desk: the class survey link, with {booking}, {class}, {first_name}, {last_name}, {email}, {course}, {date} filled in (blank: off).'),
  ('red_cross_support', '{"email": "support@redcrosstraining.org", "phone": "1-800-733-2767"}',
   'Student portal: Red Cross Training Support, for certificate name corrections.'),
  ('unconfirmed_list_days', '3',
   'Instructors: the daily not-confirmed list (DialMyCalls) covers classes this many days out.'),
  ('roster_missing_hours', '24',
   'Alerts: a class still not finished (roster open) this many hours after it ends goes to Class processing.'),
  ('business_hours', '{"start": "08:00", "end": "17:00", "days": [1, 2, 3, 4, 5]}',
   'Alerts: an instructor dropping a class outside these hours (class''s time zone; 1 = Monday) goes to Class processing.'),
  ('co_instructor_cutoff_hours', '36',
   'Helper instructors: hours before class when a helper slot is released if enrollment is below the course''s minimum.'),
  ('co_instructor_min_enrollment', '{"BLS": 10, "FA_CPR_AED": 13}',
   'Helper instructors: students needed (by course code) to keep a helper instructor at the cutoff.'),
  ('co_instructor_no_add_hours', '24',
   'Helper instructors: no helper instructor is added inside this many hours of class.'),
  ('bring_a_friend_price_cents', '7500',
   'Bring a Friend: the friend''s seat price in cents (blank: the discount below is used instead).'),
  ('require_birth_date', 'true',
   'Booking: ask each student''s birth date at registration (under-18 shows on the roster).'),
  ('bring_a_friend_courses', '["FA_CPR_AED", "BLS"]',
   'Bring a Friend: the courses (by code) it''s offered with. As on Enrollware: not Instructor Training.'),
  ('engine_staff_alerts', 'false',
   'Staff alerts: the engine also emails the group and posts urgent ones to Teams (off: the Ops Hub sends them; '
   'the engine only records them).')
ON CONFLICT (key) DO NOTHING;

INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('alerts.settings', 'Oversight', 'Choose who gets each team alert, and who is in each staff group', false),
  ('class.change',    'Classes',   'Replace a class with another (students accept the new one)', false);
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'class.change');

INSERT INTO staff_groups (code, name, description, sort_order) VALUES
  ('vendor_relations', 'Vendor relations', 'Instructor confirmations, drops and coverage (Kim).', 1),
  ('customer_service', 'Customer service', 'Payments, waiting lists and student questions.', 2),
  ('va_manager', 'VA manager', 'Oversight of the virtual assistants (Celine).', 3),
  ('class_processing', 'Class processing', 'Rosters, certificates, IT prerequisites, after-hours drops (Ella).', 4),
  ('refund_approvers', 'Refund approvers', 'While anyone is listed, only they approve refunds (Celine).', 5);
INSERT INTO alert_routes (kind, group_code, urgent, email) VALUES
  ('instructor_unconfirmed', 'vendor_relations', true, true),
  ('instructor_cant_teach', 'vendor_relations', true, true),
  ('paid_without_seat', 'customer_service', false, true),
  ('certificate_late', 'class_processing', false, true),
  ('waitlist_skipped', 'customer_service', false, true),
  ('roster_missing', 'class_processing', false, true),
  ('instructor_drop_after_hours', 'class_processing', true, true),
  ('class_cancelled_location', 'customer_service', false, true),
  ('co_instructor_released', 'vendor_relations', false, true),
  ('class_change_low_moves', 'customer_service', false, true),
  ('roster_note', 'class_processing', false, true);

-- 0027: corporate codes
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('corporate.manage', 'Payments', 'Make corporate codes, add seats, see who used them', false);
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'corporate.manage');

-- 0040: promo codes (SC-, BC-, DC-)
INSERT INTO permissions (code, area, description, own_records_only) VALUES
  ('promo_code.manage', 'Payments', 'Make promo codes (discount, student credit, business), extend or stop them', false);
INSERT INTO role_permissions (role_code, permission_code) VALUES ('customer_service', 'promo_code.manage');


-- Three roles people hold (0031): Superadmin, Instructor and Student. Customer service works in the NBC Ops Hub; its
-- role becomes the Ops Hub's own service account (the hub vouches for the person it acts for and the name is logged).
UPDATE roles SET name = 'NBC Ops Hub (service account)',
       description = 'The Ops Hub''s own account in the booking app: what the hub may do for its staff. Nobody is '
                     'given this role or signs in with it; customer service works in the Ops Hub.',
       is_service = true, is_self_service = true
 WHERE code = 'customer_service';
INSERT INTO user_accounts (email, display_name, status, email_verified_at)
VALUES ('opshub-service@nationsbestcpr.com', 'NBC Ops Hub', 'active', now())
ON CONFLICT (email) DO NOTHING;
INSERT INTO user_roles (user_account_id, role_code)
SELECT a.id, 'customer_service' FROM user_accounts a
 WHERE a.email = 'opshub-service@nationsbestcpr.com'
   AND NOT EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id AND ur.revoked_at IS NULL);


-- 0033: virtual classes. The built-in online city, location and Zoom "room"; the three kits; settings.
INSERT INTO metros (slug, name, state_code, market_code, time_zone, booking_system, cutover_at, is_virtual)
SELECT 'online', 'Virtual', 'VA', 'VIRTUAL', 'America/New_York',
       CASE WHEN EXISTS (SELECT 1 FROM metros WHERE booking_system = 'engine') THEN 'engine' ELSE 'enrollware' END,
       CASE WHEN EXISTS (SELECT 1 FROM metros WHERE booking_system = 'engine') THEN now() END, true
ON CONFLICT (slug) DO UPDATE SET is_virtual = true;
INSERT INTO sites (metro_id, slug, name, address_line1, city, state_code, postal_code, time_zone, is_virtual)
SELECT id, 'online', 'Virtual (Zoom)', 'Online', 'Online', 'VA', '00000', 'America/New_York', true
  FROM metros WHERE slug = 'online'
ON CONFLICT (metro_id, slug) DO UPDATE SET is_virtual = true;
INSERT INTO rooms (site_id, name, max_student_count)
SELECT id, 'Zoom', 50 FROM sites WHERE is_virtual
ON CONFLICT (site_id, name) DO NOTHING;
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
UPDATE addons SET books_virtual_course = 'First Aid' WHERE code = 'vfa';
INSERT INTO app_settings (key, value, description) VALUES
  ('virtual_kit_days', '7',
   'Virtual classes: a kit can be bought only for a class at least this many days away (time to ship it). Closer '
   'classes are for students who already have a kit.'),
  ('virtual_join_default', '"Your instructor emails the Zoom link the day before class. Join 10 minutes early from a computer with a camera, with your kit open beside you."',
   'Virtual classes: how to join, when a class has no Zoom link of its own yet (shown in the confirmation and on the booking).')
ON CONFLICT (key) DO NOTHING;

-- 0034: class day
INSERT INTO app_settings (key, value, description) VALUES
  ('roster_lock_minutes', '{"blended": 5, "classroom": 15, "virtual": 5}',
   'Class day: minutes after the start when the instructor can verify the roster; after that a student who hasn''t '
   'checked in can only be a No show (Red Cross rule on late arrivals). By class type.')
ON CONFLICT (key) DO NOTHING;

-- 0035: NBC's refund and transfer policies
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

-- 0037: online booking closes before class (hours since 0039); 0039: Bring a Friend friends, credits paused, business bookings.
INSERT INTO app_settings (key, value, description) VALUES
  ('checkout_online_close_hours', '5',
   'Online booking closes this many hours before a class starts (0 = sells online until it starts). Customer service can still book by phone until the class starts.'),
  ('bring_a_friend_max_friends', '2',
   'Bring a Friend: how many friends one booking can add (each at the Bring a Friend price).'),
  ('self_service_credit_enabled', 'false',
   'Students can turn a seat into a credit code from their booking page. Off until after launch (Phase 2): the page says the option isn''t available yet; the team can still issue credits.'),
  ('business_booking_min_seats', '2',
   'A business booking is for at least this many seats; an individual books one seat (plus Bring a Friend).'),
  ('online_courses', '[]',
   'The online-only courses listed under "Online courses" in the class search: a list of {"name", "note", "price_cents", "url", "certification"} (certification true or false, shown on each course).'),
  ('business_booking_max_seats', '12',
   'A business can book up to this many seats online (9 for BLS: business_booking_max_seats_bls). Bigger groups are priced by the team (the page says to contact us).'),
  ('business_booking_max_seats_bls', '9', 'A business can book up to this many BLS seats online.'),
  ('class_change_min_students', '3',
   'A class changed to a new date or time: when fewer than this many of its students move to the new class (or the course''s own minimum, if higher), the team is told to cancel the new class.'),
  ('instructor_renewal_promo_code', '"DC-NBCVNDR"',
   'The promo code shown on the instructor dashboard for renewing their base certification (Enrollware''s NBCVNDR: 40% off for active NBC vendors and 1099 instructors). Empty: not shown.'),
  ('business_price_tiers', '[]',
   'Business booking price tiers: a list of {"min_seats": n, "percent_off": p} or {"min_seats": n, "off_cents": c}, the discount per seat once a business books at least n seats. Empty: business seats cost the same as individual ones.')
ON CONFLICT (key) DO NOTHING;
INSERT INTO app_settings (key, value, description) VALUES
  ('roster_note_options',
   '["Left early: count as a no show", "Stayed and wants Pediatric added", "Left early: wants Adult only", "Other (explain in the details)"]',
   'Roster: the notes an instructor can pick for a student, one per line. A student with a note is held from certificate processing until the office resolves it. Starter list from the 12/30 meeting examples; Bre''s final list replaces it.')
ON CONFLICT (key) DO NOTHING;

-- 0042: NBC's shared Zoom room for online classes.
INSERT INTO app_settings (key, value, description) VALUES
  ('virtual_join_url', '""',
   'Online classes: the Zoom link students get when their class has no link of its own (NBC''s shared Zoom room, as Enrollware sent it). Blank: they get the how-to-join text until the instructor adds a link.')
ON CONFLICT (key) DO NOTHING;
