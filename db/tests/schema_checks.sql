-- =============================================================================
-- Schema checks: run against a database loaded with schema.sql + seed.sql.
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/tests/schema_checks.sql
-- Everything runs in one transaction and is rolled back. Any failed check
-- raises an exception and stops the script.
-- The concurrent last-seat test needs two connections: db/tests/last_seat_race.sh
-- =============================================================================
\set QUIET on
\pset tuples_only on
\pset format unaligned
BEGIN;

-- expect_error(sql, sqlstate): passes only if running sql raises that sqlstate
-- (deferred constraint triggers are forced to fire inside the call).
CREATE FUNCTION pg_temp.expect_error(p_sql text, p_state text, p_label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  BEGIN
    EXECUTE p_sql;
    SET CONSTRAINTS ALL IMMEDIATE;
    SET CONSTRAINTS ALL DEFERRED;
  EXCEPTION WHEN OTHERS THEN
    IF SQLSTATE = p_state THEN
      RAISE NOTICE 'PASS  %', p_label;
      RETURN;
    END IF;
    RAISE EXCEPTION 'FAIL  % (got % %, wanted %)', p_label, SQLSTATE, SQLERRM, p_state;
  END;
  RAISE EXCEPTION 'FAIL  % (no error raised)', p_label;
END $$;

CREATE FUNCTION pg_temp.check(p_ok boolean, p_label text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF NOT p_ok THEN RAISE EXCEPTION 'FAIL  %', p_label; END IF;
  RAISE NOTICE 'PASS  %', p_label;
END $$;

-- ---------------------------------------------------------------------------
-- Fixtures: Richmond, one co-instructor room (20) and one small room (12).
-- ---------------------------------------------------------------------------
INSERT INTO user_accounts (email, display_name, status) VALUES
  ('cs@example.test', 'CS Agent', 'active'),
  ('mgr@example.test', 'Manager', 'active');
-- A test-only role with the pre-0022 customer service permissions (within policy, no approvals), beside the real
-- Customer service role, which has all office work since 0022.
INSERT INTO roles (code, name, description, dashboard_key, sign_in_method, is_staff, is_scopable, sort_order)
VALUES ('test_cs_limited', 'Limited CS (test)', 'test role', 'customer_service', 'microsoft', true, true, 31);
INSERT INTO role_permissions (role_code, permission_code)
SELECT 'test_cs_limited', unnest(ARRAY[
  'class.view', 'student.view', 'student.edit', 'student.note',
  'booking.create_phone', 'booking.create_invoice', 'booking.transfer', 'booking.transfer_bulk', 'booking.cancel',
  'payment.view', 'refund.issue', 'waitlist.view', 'waitlist.manage', 'shipping.manage', 'payment.charge_saved_card']);
INSERT INTO user_roles (user_account_id, role_code)
SELECT id, 'test_cs_limited' FROM user_accounts WHERE email = 'cs@example.test'
UNION ALL SELECT id, 'customer_service' FROM user_accounts WHERE email = 'mgr@example.test';

INSERT INTO metros (slug, name, state_code, market_code, time_zone, is_hub, booking_system, cutover_at)
VALUES ('richmond-va', 'Richmond', 'VA', 'RVA', 'America/New_York', true, 'engine', now());

INSERT INTO sites (metro_id, slug, name, address_line1, address_line2, city, state_code, postal_code, time_zone)
SELECT id, 'henrico', 'Henrico (Three Chopt)', '8100 Three Chopt Rd', 'Suite 124', 'Richmond', 'VA', '23229', 'America/New_York'
FROM metros WHERE slug = 'richmond-va';

INSERT INTO rooms (site_id, name, max_student_count)
SELECT id, 'Big', 20 FROM sites WHERE slug = 'henrico'
UNION ALL SELECT id, 'Small', 12 FROM sites WHERE slug = 'henrico';

INSERT INTO products (course_family_id, code, name, short_name, delivery_mode, ghl_course_code, base_price_cents)
SELECT id, 'AP_BL', 'A&P FA/CPR/AED Blended', 'A&P', 'blended', 'AP', 10800 FROM course_families WHERE code = 'FA_CPR_AED'
UNION ALL SELECT id, 'AD_BL', 'Adult FA/CPR/AED Blended', 'Adult', 'blended', 'ADULT', 8800 FROM course_families WHERE code = 'FA_CPR_AED'
UNION ALL SELECT id, 'BLS_BL', 'BLS Blended', 'BLS', 'blended', 'BLS', 8800 FROM course_families WHERE code = 'BLS';

-- S1: FA class in the big room (co-instructor possible). S2: FA class in the small room.
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity, location_type, waitlist_limit)
SELECT m.id, si.id, r.id, cf.id, 'blended',
       '2027-01-16 14:00+00', '2027-01-16 18:00+00', 'America/New_York', '2027-01-16-henrico',
       true, 12, r.max_student_count, 12, 'co_instructor', 8
FROM metros m, sites si, rooms r, course_families cf
WHERE m.slug = 'richmond-va' AND si.slug = 'henrico' AND r.site_id = si.id AND r.name = 'Big' AND cf.code = 'FA_CPR_AED';

INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity, location_type, waitlist_limit)
SELECT m.id, si.id, r.id, cf.id, 'blended',
       '2027-01-16 14:00+00', '2027-01-16 18:00+00', 'America/New_York', '2027-01-16-henrico-small',
       true, 12, r.max_student_count, 12, 'one_instructor', 12
FROM metros m, sites si, rooms r, course_families cf
WHERE m.slug = 'richmond-va' AND si.slug = 'henrico' AND r.site_id = si.id AND r.name = 'Small' AND cf.code = 'FA_CPR_AED';

INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
SELECT s.id, p.id, p.course_family_id, p.delivery_mode, p.base_price_cents
FROM sessions s JOIN products p ON p.course_family_id = s.course_family_id AND p.delivery_mode = s.delivery_mode;

CREATE TEMP TABLE ids AS
SELECT
  (SELECT id FROM sessions WHERE slug = '2027-01-16-henrico')        AS s1,
  (SELECT id FROM sessions WHERE slug = '2027-01-16-henrico-small')  AS s2,
  (SELECT id FROM products WHERE code = 'AP_BL')                     AS ap,
  (SELECT id FROM products WHERE code = 'AD_BL')                     AS adult,
  (SELECT id FROM products WHERE code = 'BLS_BL')                    AS bls,
  (SELECT id FROM user_accounts WHERE email = 'cs@example.test')       AS cs,
  (SELECT id FROM user_accounts WHERE email = 'mgr@example.test')      AS mgr;

-- Book n seats of a product as one paid web order (hold → confirmed), the
-- way the engine will: hold first, then convert in the webhook transaction.
CREATE FUNCTION pg_temp.book(p_session bigint, p_product bigint, n int, p_tag text) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE o bigint; h bigint; i int;
BEGIN
  INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode)
  VALUES ('web', 'Buyer', p_tag, p_tag || '@example.test', false) RETURNING id INTO o;
  INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
  VALUES (p_session, o, 'checkout', n, now() + interval '15 minutes') RETURNING id INTO h;
  FOR i IN 1..n LOOP
    INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id,
                               attendee_first_name, attendee_last_name, attendee_email, unit_price_cents)
    VALUES (o, h, p_session, p_product, 'Student', p_tag || i, p_tag || i || '@example.test', 10800);
  END LOOP;
  -- Webhook: confirm registrations BEFORE releasing the hold (worst order).
  UPDATE registrations SET status = 'confirmed', confirmed_at = now() WHERE seat_hold_id = h;
  UPDATE seat_holds SET status = 'converted', released_at = now() WHERE id = h;
  UPDATE orders SET status = 'paid', paid_at = now() WHERE id = o;
  SET CONSTRAINTS ALL IMMEDIATE;
  SET CONSTRAINTS ALL DEFERRED;
  RETURN o;
END $$;

-- ---------------------------------------------------------------------------
-- Seat pool
-- ---------------------------------------------------------------------------
SELECT pg_temp.book(s1, ap, 7, 'ap') FROM ids;
SELECT pg_temp.book(s1, adult, 5, 'adult') FROM ids;
SELECT pg_temp.check((SELECT sold_seats = 12 AND seats_left = 0 FROM session_availability, ids WHERE session_id = s1),
  'A&P (7) and Adult (5) come out of one 12-seat pool, converting holds in any order');

SELECT pg_temp.expect_error(format('SELECT pg_temp.book(%s, %s, 1, %L)', s1, ap, 'thirteenth'), '23514',
  '13th seat refused') FROM ids;

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
     SELECT %s, %s, course_family_id, delivery_mode, 8800 FROM products WHERE id = %s$q$, s1, bls, bls), '23503',
  'BLS product cannot be sold from an FA/CPR/AED session') FROM ids;

-- ---------------------------------------------------------------------------
-- Holds
-- ---------------------------------------------------------------------------
INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode)
VALUES ('web', 'Lapsed', 'Hold', 'lapsed@example.test', false);
INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
SELECT s2, (SELECT id FROM orders WHERE buyer_email = 'lapsed@example.test'), 'checkout', 12, now() + interval '15 minutes' FROM ids;
SELECT pg_temp.check((SELECT seats_left = 0 FROM session_availability, ids WHERE session_id = s2),
  'active hold takes seats');
UPDATE seat_holds SET expires_at = now() - interval '1 second'
WHERE order_id = (SELECT id FROM orders WHERE buyer_email = 'lapsed@example.test');
SELECT pg_temp.check((SELECT seats_left = 12 FROM session_availability, ids WHERE session_id = s2),
  'expired hold releases its seats even before the expiry job runs');

-- ---------------------------------------------------------------------------
-- Capacity changes, overrides, co-instructors
-- ---------------------------------------------------------------------------
SELECT pg_temp.expect_error(format('UPDATE sessions SET capacity = 11 WHERE id = %s', s1), '23514',
  'class max cannot drop below seats sold') FROM ids;

SELECT pg_temp.expect_error(format('UPDATE sessions SET capacity = 21 WHERE id = %s', s1), '23514',
  'class max cannot exceed the room''s Max Student Count') FROM ids;

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO seat_overrides (session_id, seats, reason, approved_by_user_id) VALUES (%s, 1, 'VIP', %s)$q$, s1, cs),
  '42501', 'a role without the permission cannot approve a capacity override') FROM ids;

INSERT INTO seat_overrides (session_id, seats, reason, approved_by_user_id)
SELECT s1, 1, 'Employer group of 8 needs one more', mgr FROM ids;
SELECT pg_temp.book(s1, ap, 1, 'override') FROM ids;
SELECT pg_temp.check((SELECT sold_seats = 13 AND seats_left = 0 FROM session_availability, ids WHERE session_id = s1),
  'manager override adds a 13th seat');

SELECT pg_temp.expect_error(format(
  'UPDATE seat_overrides SET revoked_at = now(), revoked_by_user_id = %s WHERE session_id = %s', mgr, s1),
  '23514', 'override cannot be revoked once its seat is sold') FROM ids;

INSERT INTO instructors (first_name, last_name, email) VALUES
  ('Lead', 'One', 'lead1@example.test'), ('Co', 'Two', 'co2@example.test'), ('Co', 'Three', 'co3@example.test');

INSERT INTO assignments (session_id, instructor_id, role, source)
SELECT s1, (SELECT id FROM instructors WHERE email = 'lead1@example.test'), 'lead', 'portal' FROM ids;

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO assignments (session_id, instructor_id, role, source)
     SELECT %s, id, 'co', 'console' FROM instructors WHERE email = 'co2@example.test'$q$, s2),
  '23514', 'no co-instructor at a one-instructor room') FROM ids;

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO assignments (session_id, instructor_id, role, source)
     SELECT %s, id, 'lead', 'portal' FROM instructors WHERE email = 'lead1@example.test'$q$, s2),
  '23P01', 'instructor cannot teach two overlapping classes') FROM ids;

INSERT INTO assignments (session_id, instructor_id, role, source)
SELECT s1, (SELECT id FROM instructors WHERE email = 'co2@example.test'), 'co', 'console' FROM ids;
UPDATE sessions SET capacity = 20, capacity_basis = 'co_instructor' FROM ids WHERE id = s1;
SELECT pg_temp.check((SELECT seat_limit = 21 AND seats_left = 8 FROM session_availability, ids WHERE session_id = s1),
  'co-instructor raises class max to the room limit (20 + 1 override)');

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO assignments (session_id, instructor_id, role, source)
     SELECT %s, id, 'co', 'console' FROM instructors WHERE email = 'co3@example.test'$q$, s1),
  '23505', 'only one co-instructor per class') FROM ids;

-- Rescheduling moves the instructors' blocked time with the class.
UPDATE sessions SET starts_at = starts_at + interval '1 day', ends_at = ends_at + interval '1 day',
                    previous_starts_at = starts_at, rescheduled_at = now()
FROM ids WHERE sessions.id = s1;
SELECT pg_temp.check((SELECT bool_and(a.session_range = s.time_range) FROM assignments a JOIN sessions s ON s.id = a.session_id, ids WHERE s.id = s1),
  'reschedule keeps assignment time ranges in step');
SELECT pg_temp.check((SELECT local_date = '2027-01-17' FROM sessions, ids WHERE id = s1),
  'local_date follows the class time zone');

-- ---------------------------------------------------------------------------
-- Rooms, orders, transfers
-- ---------------------------------------------------------------------------
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                          one_instructor_max, room_max_student_count, capacity)
     SELECT metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at + interval '1 hour', ends_at + interval '1 hour',
            time_zone, 'clash', 12, 12, 12 FROM sessions WHERE id = %s$q$, s2),
  '23P01', 'two live classes cannot overlap in one room') FROM ids;

SELECT pg_temp.expect_error(
  $q$WITH o AS (INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode)
               VALUES ('web','Dup','Email','dup@example.test', false) RETURNING id),
          h AS (INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
                SELECT (SELECT s2 FROM ids), id, 'checkout', 2, now() + interval '15 min' FROM o RETURNING id, order_id)
     INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name, attendee_last_name,
                                attendee_email, unit_price_cents)
     SELECT h.order_id, h.id, (SELECT s2 FROM ids), (SELECT ap FROM ids), 'A', x::text, 'same@example.test', 10800
     FROM h, generate_series(1,2) x$q$,
  '23505', 'two attendees in one order need different emails (else GHL merges them)');

SELECT pg_temp.book(s2, ap, 12, 'small') FROM ids;
SELECT pg_temp.expect_error(format(
  $q$UPDATE registrations SET session_id = %s
     WHERE id = (SELECT id FROM registrations WHERE session_id = %s AND status = 'confirmed' ORDER BY id LIMIT 1)$q$, s2, s1),
  '23514', 'transfer into a full class is refused') FROM ids;

UPDATE sessions SET status = 'cancelled', cancelled_at = now(), cancel_reason = 'test' FROM ids WHERE id = s2;
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
     SELECT %s, id, 'checkout', 1, now() + interval '15 min' FROM orders LIMIT 1$q$, s2),
  '23514', 'no new holds on a cancelled class') FROM ids;

-- ---------------------------------------------------------------------------
-- Refunds, webhooks, audit
-- ---------------------------------------------------------------------------
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO refunds (order_id, amount_cents, reason, requires_manager_approval, status, requested_by_user_id, approved_by_user_id)
     SELECT id, 10800, 'goodwill', true, 'approved', %s, %s FROM orders LIMIT 1$q$, cs, cs),
  '42501', 'a role without the permission cannot approve a large refund') FROM ids;

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO refunds (order_id, amount_cents, reason, requires_manager_approval, status, requested_by_user_id)
     SELECT id, 10800, 'goodwill', true, 'approved', %s FROM orders LIMIT 1$q$, cs),
  '23514', 'large refund cannot be marked approved without an approver') FROM ids;

INSERT INTO webhook_events (provider, event_id, event_type, signature_valid) VALUES ('stripe', 'evt_1', 'checkout.session.completed', true);
SELECT pg_temp.expect_error(
  $q$INSERT INTO webhook_events (provider, event_id, event_type, signature_valid) VALUES ('stripe', 'evt_1', 'checkout.session.completed', true)$q$,
  '23505', 'repeated Stripe event is rejected (processed once)');

INSERT INTO audit_log (actor_type, action, entity_type, entity_id) VALUES ('system', 'test', 'session', 1);
SELECT pg_temp.expect_error($q$UPDATE audit_log SET action = 'tampered'$q$, '42501', 'audit log rows cannot be changed');
SELECT pg_temp.expect_error($q$DELETE FROM audit_log$q$, '42501', 'audit log rows cannot be deleted');

SELECT pg_temp.check(
  (SELECT waitlist_needed_for_co_instructor = 2 AND class_price_cents = 8800 FROM session_break_even, ids WHERE session_id = s1),
  'break-even per class from its lowest price: $88 → 2 (rules doc §4 table)');

-- ---------------------------------------------------------------------------
-- Fixes from the coverage review
-- ---------------------------------------------------------------------------
-- A third class in a metro still on Enrollware, and an unpublished one in Richmond.
INSERT INTO metros (slug, name, state_code, market_code, time_zone) VALUES ('houston-tx', 'Houston', 'TX', 'HOU', 'America/Chicago');
INSERT INTO sites (metro_id, slug, name, address_line1, city, state_code, postal_code, time_zone)
SELECT id, 'galleria', 'Galleria', '1 Main St', 'Houston', 'TX', '77056', 'America/Chicago' FROM metros WHERE slug = 'houston-tx';
INSERT INTO rooms (site_id, max_student_count) SELECT id, 12 FROM sites WHERE slug = 'galleria';
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT m.id, si.id, r.id, cf.id, 'blended', '2027-01-20 15:00+00', '2027-01-20 19:00+00', 'America/Chicago', 'hou-1',
       true, 12, 12, 12
FROM metros m JOIN sites si ON si.metro_id = m.id JOIN rooms r ON r.site_id = si.id, course_families cf
WHERE m.slug = 'houston-tx' AND cf.code = 'FA_CPR_AED';
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at + interval '7 days', ends_at + interval '7 days',
       time_zone, 'unpublished', false, 12, 12, 12 FROM sessions WHERE slug = '2027-01-16-henrico-small';

SELECT pg_temp.expect_error(
  $q$INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
     SELECT (SELECT id FROM sessions WHERE slug = 'hou-1'), id, 'checkout', 1, now() + interval '15 min' FROM orders LIMIT 1$q$,
  '23514', 'no sales in a metro still on Enrollware, even with Status "Enrollware"');
SELECT pg_temp.expect_error(
  $q$INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
     SELECT (SELECT id FROM sessions WHERE slug = 'unpublished'), id, 'checkout', 1, now() + interval '15 min' FROM orders LIMIT 1$q$,
  '23514', 'no public sales of an unpublished class');

SELECT pg_temp.expect_error(format(
  $q$INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents, stripe_price_id, stripe_price_amount_cents)
     VALUES (%s, %s, (SELECT course_family_id FROM products WHERE id = %s), 'blended', 9500, 'price_X', 10800)
     ON CONFLICT (session_id, product_id) DO UPDATE SET price_cents = 9500, stripe_price_id = 'price_X', stripe_price_amount_cents = 10800$q$,
  s1, ap, ap), '23514', 'a Stripe price id can never charge a different amount than the class page shows') FROM ids;

-- Enrollware seats are facts: recorded even past capacity, then nothing more sells.
INSERT INTO external_seat_reservations (session_id, external_class_ref, seats, counted_at)
SELECT s1, 'EW-123', 30, now() FROM ids;
SET CONSTRAINTS ALL IMMEDIATE; SET CONSTRAINTS ALL DEFERRED;
SELECT pg_temp.check((SELECT seats_left < 0 FROM session_availability, ids WHERE session_id = s1),
  'Enrollware import onto a full class is recorded and shows the class as oversold');
SELECT pg_temp.expect_error(format('SELECT pg_temp.book(%s, %s, 1, %L)', s1, ap, 'after_import'), '23514',
  '...and the engine sells nothing more in it') FROM ids;
DELETE FROM external_seat_reservations;

-- Waitlist size limit (s1 limit 8).
INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164, party_size)
SELECT s1, ap, 'Wait', 'Group', 'group@example.test', '+18045551212', 6 FROM ids;
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164, party_size)
     VALUES (%s, %s, 'Too', 'Big', 'big@example.test', '+18045551213', 3)$q$, s1, ap),
  '23514', 'a group larger than the waitlist space left cannot join') FROM ids;

-- An offered seat is held from the moment the offer is queued.
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO waitlist_offers (waitlist_entry_id, offered_session_id, seats, trigger, send_after)
     SELECT id, %s, 1, 'seat_freed', now() + interval '12 hours' FROM waitlist_entries LIMIT 1$q$, s1),
  '23514', 'a queued overnight waitlist offer must hold its seat (no public resale)') FROM ids;

-- Room equipped only for FA/CPR/AED cannot host IT.
INSERT INTO room_course_families (room_id, course_family_id)
SELECT r.id, cf.id FROM rooms r JOIN sites si ON si.id = r.site_id, course_families cf
WHERE si.slug = 'galleria' AND cf.code = 'FA_CPR_AED';
SELECT pg_temp.expect_error(
  $q$UPDATE sessions SET course_family_id = (SELECT id FROM course_families WHERE code = 'IT') WHERE slug = 'hou-1'$q$,
  '23514', 'a room without an IT setup cannot host Instructor Training');

-- Sessions must agree on room/site/metro.
SELECT pg_temp.expect_error(
  $q$UPDATE sessions SET metro_id = (SELECT id FROM metros WHERE slug = 'richmond-va') WHERE slug = 'hou-1'$q$,
  '23503', 'a class''s room, site and metro must match');

-- Customer messages must go through GHL.
SELECT pg_temp.expect_error(
  $q$INSERT INTO notifications (kind, audience, channel, provider, recipient, dedupe_key)
     VALUES ('no_seat_opened', 'customer', 'email', 'email_service', 'x@example.test', 'k1')$q$,
  '23514', 'customer messages cannot bypass GHL');

-- Cancelling a class frees its instructors.
UPDATE sessions SET status = 'cancelled', cancelled_at = now() FROM ids WHERE id = s1;
SELECT pg_temp.check((SELECT count(*) = 0 FROM assignments, ids WHERE session_id = s1 AND status = 'assigned'),
  'cancelling a class releases its lead and co-instructor');

-- Forfeit needs a reason code.
SELECT pg_temp.expect_error(
  $q$UPDATE registrations SET status = 'forfeited', cancelled_at = now()
     WHERE id = (SELECT min(id) FROM registrations WHERE status = 'confirmed')$q$,
  '23514', 'a forfeit or cancellation must record its reason code');

-- ---------------------------------------------------------------------------
-- Accounts, roles and permissions
-- ---------------------------------------------------------------------------
INSERT INTO user_accounts (email, display_name, status) VALUES
  ('hou-mgr@example.test', 'Houston Manager', 'active'),
  ('admin@example.test',   'Admin',           'active'),
  ('teach@example.test',   'Instructor',      'active');
INSERT INTO user_roles (user_account_id, role_code, scope_metro_id)
SELECT id, 'customer_service', (SELECT id FROM metros WHERE slug = 'houston-tx') FROM user_accounts WHERE email = 'hou-mgr@example.test'
UNION ALL SELECT id, 'admin', NULL FROM user_accounts WHERE email = 'admin@example.test'
UNION ALL SELECT id, 'instructor', NULL FROM user_accounts WHERE email = 'teach@example.test';

SELECT pg_temp.expect_error(
  $q$INSERT INTO seat_overrides (session_id, seats, reason, approved_by_user_id)
     SELECT (SELECT id FROM sessions WHERE slug = 'unpublished'), 1, 'test',
            (SELECT id FROM user_accounts WHERE email = 'hou-mgr@example.test')$q$,
  '42501', 'a Houston-only manager cannot add seats to a Richmond class');
INSERT INTO seat_overrides (session_id, seats, reason, approved_by_user_id)
SELECT (SELECT id FROM sessions WHERE slug = 'hou-1'), 1, 'test',
       (SELECT id FROM user_accounts WHERE email = 'hou-mgr@example.test');
SELECT pg_temp.check(true, 'a Houston-only manager can add seats to a Houston class');

SELECT pg_temp.check(
  user_has_permission((SELECT id FROM user_accounts WHERE email = 'admin@example.test'), 'pay.approve')
  AND user_has_permission((SELECT id FROM user_accounts WHERE email = 'admin@example.test'), 'settings.manage'),
  'admin holds every permission');

SELECT pg_temp.check(
  user_has_permission((SELECT id FROM user_accounts WHERE email = 'teach@example.test'), 'own.classes_view')
  AND NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'teach@example.test'), 'class.view')
  AND NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'teach@example.test'), 'student.view'),
  'instructors see only their own classes, not all classes or students');

SELECT pg_temp.check(
  (SELECT count(*) FROM user_effective_permissions WHERE user_account_id = (SELECT mgr FROM ids))
  > (SELECT count(*) FROM user_effective_permissions WHERE user_account_id = (SELECT cs FROM ids)),
  'customer service (all office work) has more than the limited test role');

UPDATE user_roles SET revoked_at = now(), revoked_by_user_id = (SELECT id FROM user_accounts WHERE email = 'admin@example.test')
WHERE user_account_id = (SELECT cs FROM ids);
SELECT pg_temp.check(NOT user_has_permission((SELECT cs FROM ids), 'booking.transfer'),
  'a revoked role stops working at once');

UPDATE user_accounts SET status = 'suspended' WHERE id = (SELECT mgr FROM ids);
SELECT pg_temp.check(NOT user_has_permission((SELECT mgr FROM ids), 'refund.approve_large'),
  'a suspended account loses all permissions');

SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code)
     SELECT id, 'instructor' FROM user_accounts WHERE email = 'teach@example.test'$q$,
  '23505', 'the same role cannot be granted twice');

-- Role grants and revokes made by a person (admin dashboard), migration 0003.
INSERT INTO user_accounts (email, display_name, status) VALUES
  ('newhire@example.test', 'New Hire', 'active'),
  ('people@example.test',  'People Admin', 'active'),
  ('admin2@example.test',  'Second Admin', 'active');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
     SELECT (SELECT id FROM user_accounts WHERE email = 'newhire@example.test'), 'instructor',
            (SELECT id FROM user_accounts WHERE email = 'teach@example.test')$q$,
  '42501', 'someone without user.manage cannot grant a role');
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'newhire@example.test'), 'instructor',
       (SELECT id FROM user_accounts WHERE email = 'admin@example.test');
SELECT pg_temp.check(true, 'an admin can give a person a role');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
     SELECT (SELECT id FROM user_accounts WHERE email = 'people@example.test'), 'customer_service',
            (SELECT id FROM user_accounts WHERE email = 'admin@example.test')$q$,
  '42501', 'nobody gives a person the Ops Hub''s service role (0031)');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
     SELECT (SELECT id FROM user_accounts WHERE email = 'newhire@example.test'), 'student',
            (SELECT id FROM user_accounts WHERE email = 'admin@example.test')$q$,
  '42501', 'nobody grants the student role by hand (only a paid seat does)');
INSERT INTO roles (code, name, description, dashboard_key, sign_in_method, is_staff, sort_order)
VALUES ('people_admin', 'People admin', 'test role', 'admin', 'microsoft', true, 15);
INSERT INTO role_permissions VALUES ('people_admin', 'user.manage');
INSERT INTO user_roles (user_account_id, role_code)
SELECT id, 'people_admin' FROM user_accounts WHERE email = 'people@example.test';
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'admin2@example.test'), 'instructor',
       (SELECT id FROM user_accounts WHERE email = 'people@example.test');
SELECT pg_temp.check(true, 'anyone with user.manage can grant a role');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
     SELECT (SELECT id FROM user_accounts WHERE email = 'newhire@example.test'), 'admin',
            (SELECT id FROM user_accounts WHERE email = 'people@example.test')$q$,
  '42501', 'only an admin can grant the admin role');
SELECT pg_temp.expect_error(
  $q$UPDATE user_roles SET revoked_at = now(),
            revoked_by_user_id = (SELECT id FROM user_accounts WHERE email = 'admin@example.test')
      WHERE role_code = 'admin' AND user_account_id = (SELECT id FROM user_accounts WHERE email = 'admin@example.test')$q$,
  '23001', 'the last active admin cannot lose the admin role');
SELECT pg_temp.expect_error(
  $q$UPDATE user_accounts SET status = 'suspended' WHERE email = 'admin@example.test'$q$,
  '23001', 'the last active admin cannot be suspended');
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'admin2@example.test'), 'admin',
       (SELECT id FROM user_accounts WHERE email = 'admin@example.test');
UPDATE user_roles SET revoked_at = now(),
       revoked_by_user_id = (SELECT id FROM user_accounts WHERE email = 'admin2@example.test')
 WHERE role_code = 'admin' AND user_account_id = (SELECT id FROM user_accounts WHERE email = 'admin@example.test');
SELECT pg_temp.check(
  NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'admin@example.test'), 'user.manage')
  AND user_has_permission((SELECT id FROM user_accounts WHERE email = 'admin2@example.test'), 'role.manage'),
  'with a second admin, an admin role can be handed over');

-- ---------------------------------------------------------------------------
-- Self-service accounts: password sign-in and automatic student role
-- ---------------------------------------------------------------------------
INSERT INTO user_accounts (email, display_name, status, signup_intent) VALUES
  ('student2b@example.test', 'Future Student', 'active', 'student'),
  ('wannabe@example.test',   'Says Instructor', 'active', 'instructor');
-- Neither holds a role yet: a customer account is normally a student from the start (the app grants it), but an
-- account with no role still becomes one when a seat is paid for.

SELECT pg_temp.expect_error(
  $q$INSERT INTO user_identities (user_account_id, provider, subject)
     SELECT id, 'password', email FROM user_accounts WHERE email = 'wannabe@example.test'$q$,
  '23514', 'a password sign-in must have a password hash');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_identities (user_account_id, provider, subject, password_hash)
     SELECT id, 'password', 'Wannabe@Example.test', 'scrypt:x' FROM user_accounts WHERE email = 'wannabe@example.test'$q$,
  '23514', 'sign-in emails are stored lower-cased');

SELECT pg_temp.check(
  NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'wannabe@example.test'), 'own.classes_view'),
  'signing up "as an instructor" grants no instructor access');

-- Buying a seat makes the account a student (attendee email matches).
INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode)
VALUES ('web', 'Future', 'Student', 'student2b@example.test', false);
UPDATE metros SET booking_system = 'engine', cutover_at = now() WHERE slug = 'houston-tx';
INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
SELECT (SELECT id FROM sessions WHERE slug = 'hou-1'), (SELECT max(id) FROM orders), 'checkout', 1, now() + interval '15 min';
SELECT pg_temp.check(
  NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'student2b@example.test'), 'self.bookings_view'),
  'an account with no role cannot see bookings before buying');
INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
SELECT s.id, p.id, p.course_family_id, p.delivery_mode, p.base_price_cents
FROM sessions s JOIN products p ON p.id = (SELECT ap FROM ids) WHERE s.slug = 'hou-1'
ON CONFLICT DO NOTHING;
INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name, attendee_last_name,
                           attendee_email, unit_price_cents, status, confirmed_at)
SELECT (SELECT max(id) FROM orders), (SELECT max(id) FROM seat_holds),
       (SELECT id FROM sessions WHERE slug = 'hou-1'), (SELECT ap FROM ids),
       'Future', 'Student', 'student2b@example.test', 10800, 'confirmed', now();
SELECT pg_temp.check(
  user_has_permission((SELECT id FROM user_accounts WHERE email = 'student2b@example.test'), 'self.bookings_view'),
  'paying for a seat makes the account a student automatically');

-- ap1@example.test booked earlier in this script as a guest (no account then).
INSERT INTO user_accounts (email, display_name, status) VALUES
  ('ap1@example.test', 'Booked Before Signing Up', 'active'),
  ('never-booked@example.test', 'Never Booked', 'active');
CREATE TEMP TABLE grant_results AS
SELECT grant_student_role_if_booked((SELECT id FROM user_accounts WHERE email = 'ap1@example.test'))          AS booked,
       grant_student_role_if_booked((SELECT id FROM user_accounts WHERE email = 'never-booked@example.test')) AS not_booked;
SELECT pg_temp.check(
  (SELECT booked AND NOT not_booked FROM grant_results)
  AND user_has_permission((SELECT id FROM user_accounts WHERE email = 'ap1@example.test'), 'self.bookings_view')
  AND NOT user_has_permission((SELECT id FROM user_accounts WHERE email = 'never-booked@example.test'), 'self.bookings_view'),
  'someone who booked as a guest becomes a student when they create an account; others do not');

-- 0004: Google sign-in, and the account that booked becomes a student even with another email.
INSERT INTO user_accounts (email, display_name, status) VALUES ('google-booker@example.test', 'Google Booker', 'active');
INSERT INTO user_identities (user_account_id, provider, subject)
SELECT id, 'google', '109876543210987654321' FROM user_accounts WHERE email = 'google-booker@example.test';
SELECT pg_temp.check(
  EXISTS (SELECT 1 FROM user_identities WHERE provider = 'google' AND subject = '109876543210987654321'),
  'an account can sign in with Google');
INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode, buyer_user_id)
SELECT 'web', 'Google', 'Booker', 'typed-another-email@example.test', false, id
  FROM user_accounts WHERE email = 'google-booker@example.test';
INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
SELECT (SELECT id FROM sessions WHERE slug = 'hou-1'), (SELECT max(id) FROM orders), 'checkout', 1, now() + interval '15 minutes';
INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name, attendee_last_name,
                           attendee_email, unit_price_cents, status, confirmed_at)
SELECT (SELECT max(id) FROM orders), (SELECT max(id) FROM seat_holds),
       (SELECT id FROM sessions WHERE slug = 'hou-1'), (SELECT ap FROM ids),
       'Someone', 'Else', 'someone-else@example.test', 10800, 'confirmed', now();
SELECT pg_temp.check(
  user_has_permission((SELECT id FROM user_accounts WHERE email = 'google-booker@example.test'), 'self.bookings_view'),
  'the account that booked a seat becomes a student, whatever emails were typed');

-- 0005: only admins can "view as" someone else (unless an admin ticks it for another role).
SELECT pg_temp.check(
  EXISTS (SELECT 1 FROM permissions WHERE code = 'user.impersonate')
  AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code = 'user.impersonate'),
  'user.impersonate exists and no role but admin (all permissions) has it');

-- 0006: only admins see the Integrations page.
SELECT pg_temp.check(
  NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code IN ('system.health_view', 'system.issue_resolve'))
  AND (SELECT grants_all FROM roles WHERE code = 'admin'),
  'sync status and data problems are for admins only');

-- 0008: one email, one seat in a course per 18 months; questions, add-ons, invites.
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT m.id, si.id, r.id, cf.id, 'blended', d::timestamptz, d::timestamptz + interval '4 hours', 'America/New_York',
       'renew-' || cf.slug || '-' || to_char(d::timestamptz, 'YYYYMMDD'), true, 9, r.max_student_count, 9
  FROM metros m, sites si, rooms r, course_families cf,
       (VALUES ('2027-02-20 14:00+00', 'FA_CPR_AED'), ('2027-06-01 14:00+00', 'FA_CPR_AED'),
               ('2027-06-02 14:00+00', 'BLS'), ('2028-09-01 14:00+00', 'FA_CPR_AED')) v(d, code)
 WHERE m.slug = 'richmond-va' AND si.slug = 'henrico' AND r.site_id = si.id AND r.name = 'Small' AND cf.code = v.code;
INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
SELECT s.id, p.id, p.course_family_id, p.delivery_mode, p.base_price_cents
  FROM sessions s JOIN products p ON p.course_family_id = s.course_family_id AND p.delivery_mode = s.delivery_mode
 WHERE s.slug LIKE 'renew-%';
CREATE FUNCTION pg_temp.book_one(p_slug text, p_email text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE o bigint; h bigint; s bigint; p bigint;
BEGIN
  SELECT se.id, sp.product_id INTO s, p FROM sessions se JOIN session_products sp ON sp.session_id = se.id
   WHERE se.slug = p_slug ORDER BY sp.product_id LIMIT 1;
  INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode)
  VALUES ('web', 'Re', 'New', p_email, false) RETURNING id INTO o;
  INSERT INTO seat_holds (session_id, order_id, kind, quantity, expires_at)
  VALUES (s, o, 'checkout', 1, now() + interval '15 minutes') RETURNING id INTO h;
  INSERT INTO registrations (order_id, seat_hold_id, session_id, product_id, attendee_first_name, attendee_last_name,
                             attendee_email, unit_price_cents)
  VALUES (o, h, s, p, 'Re', 'New', p_email, 10800);
END $$;
SELECT pg_temp.book_one('renew-first-aid-cpr-aed-20270220', 'renew@example.test');
SELECT pg_temp.expect_error($q$SELECT pg_temp.book_one('renew-first-aid-cpr-aed-20270601', 'renew@example.test')$q$,
  '23514', 'the same email can''t book the same course again within 18 months (even while the first seat is held)');
SELECT pg_temp.book_one('renew-bls-20270602', 'renew@example.test');
SELECT pg_temp.check(true, 'the same email may book a different course');
SELECT pg_temp.book_one('renew-first-aid-cpr-aed-20280901', 'renew@example.test');
SELECT pg_temp.check(true, 'after 18 months the same email may book the course again to renew');
UPDATE app_settings SET value = '0' WHERE key = 'same_course_block_months';
SELECT pg_temp.book_one('renew-first-aid-cpr-aed-20270601', 'renew@example.test');
SELECT pg_temp.check(true, 'setting the months to 0 turns the rule off');
UPDATE app_settings SET value = '18' WHERE key = 'same_course_block_months';

SELECT pg_temp.expect_error($q$INSERT INTO booking_questions (label, kind, choices) VALUES ('Pick one', 'choice', '{only}')$q$,
  '23514', 'a choice question needs at least two choices');
SELECT pg_temp.expect_error($q$INSERT INTO booking_questions (label, kind, ghl_field_key) VALUES ('Q', 'short_text', 'contact.x')$q$,
  '23514', 'a question''s GHL field is an opportunity field');
SELECT pg_temp.expect_error($q$INSERT INTO addons (code, name, price_cents) VALUES ('Wallet Card', 'Card', 500)$q$,
  '23514', 'add-on codes are lower-case words joined by dashes');
SELECT pg_temp.check((SELECT column_default = 'false' FROM information_schema.columns
                       WHERE table_name = 'addons' AND column_name = 'show_on_booking_page'),
  'a new add-on is hidden from booking pages until staff choose to show it');
SELECT pg_temp.expect_error($q$INSERT INTO action_tokens (purpose, token_hash, expires_at)
                               VALUES ('account_invite', '\x01', now() + interval '1 day')$q$,
  '23514', 'an invite link belongs to a booked seat');
SELECT pg_temp.check(
  EXISTS (SELECT 1 FROM permissions WHERE code = 'booking_setup.manage')
  AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code = 'booking_setup.manage'),
  'booking questions and add-ons are set up by admins (no other role has it yet)');

-- 0009: waiting-list size and location type follow the room; desk settings; price-difference pages.
SELECT pg_temp.check((SELECT location_type = 'co_instructor' AND waitlist_limit = 8 FROM sessions, ids WHERE id = s1)
                     AND (SELECT location_type = 'one_instructor' AND waitlist_limit = 0 FROM sessions, ids WHERE id = s2),
  'a big room is a co-instructor location listing the space above one instructor''s max; a small room has no list (0023)');
UPDATE sessions SET room_max_student_count = 30, capacity = 12 FROM ids WHERE sessions.id = s1;
SELECT pg_temp.check((SELECT waitlist_limit = 12 FROM sessions, ids WHERE id = s1),
  'a waiting list is never longer than one instructor''s worth');
UPDATE sessions SET room_max_student_count = 20 FROM ids WHERE sessions.id = s1;
SELECT pg_temp.check((SELECT count(*) = 3 FROM app_settings
                       WHERE key IN ('phone_link_hold_minutes', 'invoice_due_days', 'attendance_instructor_days')),
  'phone links, invoices and attendance have their business settings');
SELECT pg_temp.check((SELECT value ? 'class_moved' AND value ? 'waitlist_offer' AND value ? 'payment_link'
                        FROM app_settings WHERE key = 'ghl_tags'),
  'GHL tags exist for a class move, a payment link and waiting-list offers');
SELECT pg_temp.check((SELECT is_nullable = 'YES' FROM information_schema.columns
                       WHERE table_name = 'checkout_sessions' AND column_name = 'seat_hold_id'),
  'a page collecting a transfer''s price difference holds no seat');

-- 0010: API keys for the NBC Ops Hub; the all-permissions role is the Superadmin.
SELECT pg_temp.check((SELECT name = 'Superadmin' AND grants_all FROM roles WHERE code = 'admin'),
  'the role holding every permission is called Superadmin');
SELECT pg_temp.expect_error($q$INSERT INTO api_keys (name, prefix, secret_hash, created_by_user_id)
                               SELECT 'Ops Hub', 'abcd1234', '\x01', id FROM user_accounts WHERE email = 'cs@example.test'$q$,
  '42501', 'only someone who may manage API keys can make one');
INSERT INTO user_accounts (email, display_name, status) VALUES ('super@example.test', 'Superadmin', 'active');
INSERT INTO user_roles (user_account_id, role_code) SELECT id, 'admin' FROM user_accounts WHERE email = 'super@example.test';
INSERT INTO api_keys (name, prefix, secret_hash, created_by_user_id)
SELECT 'Ops Hub', 'abcd1234', '\x01', id FROM user_accounts WHERE email = 'super@example.test';
SELECT pg_temp.expect_error($q$INSERT INTO api_key_permissions (api_key_id, permission_code)
                               SELECT id, 'no.such_permission' FROM api_keys WHERE prefix = 'abcd1234'$q$,
  '23503', 'an API key can only be given permissions that exist');
SELECT pg_temp.expect_error($q$UPDATE api_keys SET revoked_at = now(),
                                      revoked_by_user_id = (SELECT id FROM user_accounts WHERE email = 'cs@example.test')
                                WHERE prefix = 'abcd1234'$q$,
  '42501', 'only someone who may manage API keys can switch one off');

-- 0011: instructor data from Airtable.
SELECT pg_temp.check((SELECT count(*) = 3 FROM cert_type_course_families WHERE cert_type LIKE '%\_R25' ESCAPE '\'),
  'the three r.25 instructor certifications say which course each qualifies for');
INSERT INTO instructors (first_name, last_name, full_name) VALUES ('No', 'Email', 'No Email');
SELECT pg_temp.check((SELECT cert_status = 'No r.25' FROM instructor_cert_status s JOIN instructors i ON i.id = s.instructor_id
                       WHERE i.full_name = 'No Email'),
  'an instructor with no email in Airtable is still kept, and shows No r.25 until a certification is synced');
INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
SELECT id, 'ARC_BLS_INSTRUCTOR_R25', current_date + 30 FROM instructors WHERE full_name = 'No Email';
SELECT pg_temp.check((SELECT cert_status = 'Expiring within 60 days' FROM instructor_cert_status s
                        JOIN instructors i ON i.id = s.instructor_id WHERE i.full_name = 'No Email'),
  'cert status follows Airtable''s formula (expiring within 60 days)');
SELECT pg_temp.expect_error($q$INSERT INTO instructor_locations (instructor_id, location_record_id, relation)
                               SELECT id, 'recX', 'favourite' FROM instructors WHERE full_name = 'No Email'$q$,
  '23514', 'an instructor-location relation is pre-approved, taught or taught (inactive location)');
SELECT pg_temp.expect_error($q$INSERT INTO recruiting_needs (airtable_record_id) VALUES ('recNotSeen')$q$,
  '23503', 'a recruiting need comes from an Airtable record the sync has seen');

-- 0012: running without Enrollware.
SELECT pg_temp.check((SELECT count(*) = 2 FROM app_settings WHERE key IN ('enrollware_retired', 'confirm_days_before')),
  'the cutover and class-confirmation settings exist');
SELECT pg_temp.check(NOT EXISTS (SELECT 1 FROM role_permissions a WHERE a.permission_code = 'instructor.manage'
                                   AND NOT EXISTS (SELECT 1 FROM role_permissions b WHERE b.role_code = a.role_code
                                                     AND b.permission_code = 'instructor.requests')),
  'whoever manages instructors also handles their availability changes and "can''t teach" notices');
CREATE TEMP TABLE c12 AS
SELECT s.id AS sid, s.local_date AS day, to_char(timezone(s.time_zone, s.starts_at), 'Dy') AS weekday,
       (SELECT min(r.id) FROM registrations r WHERE r.session_id = s.id AND r.status = 'confirmed') AS reg,
       (SELECT o.id FROM sessions o WHERE o.id <> s.id AND o.status = 'scheduled' ORDER BY o.id LIMIT 1) AS other
  FROM sessions s
 WHERE s.status = 'scheduled' AND s.starts_at > now()
   AND EXISTS (SELECT 1 FROM registrations r WHERE r.session_id = s.id AND r.status = 'confirmed')
 ORDER BY s.id LIMIT 1;
INSERT INTO assignments (session_id, instructor_id, role, source)
SELECT sid, i.id, 'lead', 'airtable' FROM c12, instructors i WHERE i.full_name = 'No Email';
SELECT pg_temp.check((SELECT count(*) = 1 FROM c12, instructors i,
                        instructor_availability_conflicts(i.id, ARRAY[CASE WHEN weekday = 'Mon' THEN 'Tue' ELSE 'Mon' END],
                                                          NULL, NULL, NULL) c
                       WHERE i.full_name = 'No Email' AND c.why = 'day'),
  'an availability change dropping the class''s weekday clashes with the assigned class');
SELECT pg_temp.check((SELECT count(*) = 1 FROM c12, instructors i,
                        instructor_availability_conflicts(i.id, NULL, NULL, day - 1, day + 1) c
                       WHERE i.full_name = 'No Email' AND c.why = 'away'),
  'being away on the class day clashes with the assigned class');
SELECT pg_temp.check((SELECT count(*) = 0 FROM c12, instructors i,
                        instructor_availability_conflicts(i.id, ARRAY[weekday], ARRAY['Morning', 'Afternoon', 'Evening'],
                                                          day + 1, day + 3) c
                       WHERE i.full_name = 'No Email'),
  'a change that still covers the class doesn''t clash');
SELECT pg_temp.expect_error($q$INSERT INTO instructor_requests (instructor_id, kind, details, created_by_user_id)
                               SELECT i.id, 'availability',
                                      jsonb_build_object('available_days', jsonb_build_array(CASE WHEN weekday = 'Mon' THEN 'Tue' ELSE 'Mon' END)),
                                      cs FROM instructors i, ids, c12 WHERE i.full_name = 'No Email'$q$,
  '23514', 'an availability change can''t be sent without a word on each assigned class it rules out');
INSERT INTO instructor_requests (instructor_id, kind, details, created_by_user_id)
SELECT i.id, 'availability',
       jsonb_build_object('available_days', jsonb_build_array(CASE WHEN weekday = 'Mon' THEN 'Tue' ELSE 'Mon' END),
                          'classes', jsonb_build_object(a.id::text, 'keep')), cs
  FROM instructors i JOIN assignments a ON a.instructor_id = i.id, ids, c12 WHERE i.full_name = 'No Email';
INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id)
SELECT i.id, 'cant_teach', a.id, 'Away that weekend', cs
  FROM instructors i JOIN assignments a ON a.instructor_id = i.id, ids WHERE i.full_name = 'No Email';
SELECT pg_temp.expect_error($q$INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id)
                               SELECT i.id, 'cant_teach', a.id, 'Again', cs FROM instructors i
                                 JOIN assignments a ON a.instructor_id = i.id, ids WHERE i.full_name = 'No Email'$q$,
  '23505', 'one open "can''t teach" notice per class');
INSERT INTO instructors (first_name, last_name, full_name) VALUES ('Other', 'Teacher', 'Other Teacher');
SELECT pg_temp.expect_error($q$INSERT INTO instructor_requests (instructor_id, kind, assignment_id, reason, created_by_user_id)
                               SELECT o.id, 'cant_teach', a.id, 'Not mine', cs FROM instructors o, instructors i
                                 JOIN assignments a ON a.instructor_id = i.id, ids
                                WHERE o.full_name = 'Other Teacher' AND i.full_name = 'No Email'$q$,
  '23514', 'a "can''t teach" notice is only for a class the instructor is assigned to');
INSERT INTO roster_signatures (registration_id, session_id, signed_name, signature_path, collected_by_user_id)
SELECT reg, sid, 'Student One', 'M1 1 L5 5 L9 2 L12 8', cs FROM ids, c12;
SELECT pg_temp.expect_error($q$INSERT INTO roster_signatures (registration_id, session_id, signed_name, signature_path,
                                                             collected_by_user_id)
                               SELECT reg, other, 'Student One', 'M1 1 L5 5 L9 2', cs FROM ids, c12
                                ON CONFLICT (registration_id) DO UPDATE SET session_id = EXCLUDED.session_id$q$,
  '23514', 'only a student booked in a class can sign its roster');
SELECT pg_temp.expect_error($q$UPDATE roster_signatures SET signature_path = '<script>'
                                WHERE registration_id = (SELECT reg FROM c12)$q$,
  '23514', 'a signature is only pen strokes (SVG path data)');
INSERT INTO enrollware_imports (file_name, rows_total, imported_by_user_id) SELECT 'export.xlsx', 2, cs FROM ids;
INSERT INTO enrollware_import_rows (import_id, row_number, row_key, outcome, registration_id)
SELECT (SELECT max(id) FROM enrollware_imports), 2, 'cls-1|ann@example.test|ann|lee', 'imported',
       (SELECT min(id) FROM registrations);
SELECT pg_temp.expect_error($q$INSERT INTO enrollware_import_rows (import_id, row_number, row_key, outcome, registration_id)
                               SELECT (SELECT max(id) FROM enrollware_imports), 3, 'cls-1|ann@example.test|ann|lee',
                                      'imported', (SELECT max(id) FROM registrations)$q$,
  '23505', 'an Enrollware student is imported once, however many exports are loaded');

-- 0013: instructor bids.
SELECT pg_temp.check((SELECT count(*) = 4 FROM app_settings WHERE key LIKE 'bids\_%'), 'the four bid settings exist');
INSERT INTO user_accounts (email, display_name, status) VALUES ('ops@example.test', 'Operations', 'active');
INSERT INTO user_roles (user_account_id, role_code) SELECT id, 'customer_service' FROM user_accounts WHERE email = 'ops@example.test';
INSERT INTO metros (slug, name, state_code, market_code, time_zone, booking_system, cutover_at)
VALUES ('dallas-tx', 'Dallas', 'TX', 'DFW', 'America/Chicago', 'engine', now());
-- Two future FA classes in the small room on different days, and one at the same time as B1 in the big room.
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity, location_type, waitlist_limit)
SELECT m.id, si.id, r.id, cf.id, 'blended', d.st, d.st + interval '4 hours', 'America/New_York', d.slug,
       true, 12, r.max_student_count, 12, CASE r.name WHEN 'Big' THEN 'co_instructor' ELSE 'one_instructor' END, 0
FROM metros m, sites si, rooms r, course_families cf,
     (VALUES ('Small', now() + interval '40 days', 'bids-b1'), ('Small', now() + interval '41 days', 'bids-b2'),
             ('Big', now() + interval '40 days', 'bids-b3')) AS d (room, st, slug)
WHERE m.slug = 'richmond-va' AND si.slug = 'henrico' AND r.site_id = si.id AND r.name = d.room AND cf.code = 'FA_CPR_AED';
INSERT INTO instructors (first_name, last_name, full_name, home_metro_id, hub_metro_id, hub_priority)
SELECT 'Bid', x.last, 'Bid ' || x.last, CASE x.city WHEN 'rva' THEN (SELECT id FROM metros WHERE slug = 'richmond-va')
                                                   ELSE (SELECT id FROM metros WHERE slug = 'dallas-tx') END,
       CASE WHEN x.hub THEN (SELECT id FROM metros WHERE slug = 'richmond-va') END, CASE WHEN x.hub THEN 'primary' END
FROM (VALUES ('Lead', 'rva', false), ('Hub', 'rva', true), ('NoCert', 'rva', false), ('Texan', 'tx', false))
     AS x (last, city, hub);
INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
SELECT id, 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400 FROM instructors
 WHERE full_name IN ('Bid Lead', 'Bid Hub', 'Bid Texan');
CREATE TEMP TABLE b13 AS
SELECT (SELECT id FROM sessions WHERE slug = 'bids-b1') AS b1, (SELECT id FROM sessions WHERE slug = 'bids-b2') AS b2,
       (SELECT id FROM sessions WHERE slug = 'bids-b3') AS b3,
       (SELECT id FROM instructors WHERE full_name = 'Bid Lead') AS lead, (SELECT id FROM instructors WHERE full_name = 'Bid Hub') AS hub,
       (SELECT id FROM instructors WHERE full_name = 'Bid NoCert') AS nocert,
       (SELECT id FROM instructors WHERE full_name = 'Bid Texan') AS texan,
       (SELECT id FROM user_accounts WHERE email = 'cs@example.test') AS cs,
       (SELECT id FROM user_accounts WHERE email = 'mgr@example.test') AS mgr,
       (SELECT id FROM user_accounts WHERE email = 'ops@example.test') AS ops;
INSERT INTO class_offers (session_id, role, rate_cents, priority_until) SELECT b1, 'lead', 9000, now() + interval '7 days' FROM b13;
INSERT INTO class_offers (session_id, role, rate_cents) SELECT b2, 'lead', 9000 FROM b13;
SELECT pg_temp.expect_error($q$INSERT INTO class_offers (session_id, role, rate_cents) SELECT b2, 'lead', 9000 FROM b13$q$,
  '23505', 'one live offer per class and role');
SELECT pg_temp.expect_error($q$INSERT INTO class_offer_requests (class_offer_id, instructor_id)
                               SELECT o.id, lead FROM class_offers o, b13 WHERE o.session_id = b1$q$,
  '23514', 'in a HUB city''s first-dibs window only its HUB instructors may request');
SELECT pg_temp.check(bid_block_reason(lead, (SELECT id FROM class_offers WHERE session_id = b1)) LIKE '%HUB instructors only%',
  'the instructor is told why: HUB instructors only, and until when') FROM b13;
INSERT INTO class_offer_requests (class_offer_id, instructor_id) SELECT o.id, hub FROM class_offers o, b13 WHERE o.session_id = b1;
SELECT pg_temp.expect_error($q$INSERT INTO class_offer_requests (class_offer_id, instructor_id)
                               SELECT o.id, nocert FROM class_offers o, b13 WHERE o.session_id = b2$q$,
  '23514', 'an instructor without a current certification for the course can''t request it');
SELECT pg_temp.expect_error($q$INSERT INTO class_offer_requests (class_offer_id, instructor_id)
                               SELECT o.id, texan FROM class_offers o, b13 WHERE o.session_id = b2$q$,
  '23514', 'an instructor can''t request a class outside the cities they teach in');
INSERT INTO class_offer_requests (class_offer_id, instructor_id) SELECT o.id, lead FROM class_offers o, b13 WHERE o.session_id = b2;
INSERT INTO class_offer_requests (class_offer_id, instructor_id) SELECT o.id, hub FROM class_offers o, b13 WHERE o.session_id = b2;
INSERT INTO time_off (instructor_id, during) SELECT lead, tstzrange(starts_at - interval '1 hour', ends_at) FROM b13, sessions WHERE id = b2;
SELECT pg_temp.expect_error($q$UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = ops,
                                                     chosen_at = now()
                                 FROM class_offer_requests r, b13 WHERE o.session_id = b2 AND r.class_offer_id = o.id
                                  AND r.instructor_id = lead$q$,
  '23514', 'an instructor who is now away at that time can''t be chosen');
DELETE FROM time_off WHERE instructor_id = (SELECT lead FROM b13);
SELECT pg_temp.expect_error($q$UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = cs,
                                                     chosen_at = now()
                                 FROM class_offer_requests r, b13 WHERE o.session_id = b2 AND r.class_offer_id = o.id
                                  AND r.instructor_id = lead$q$,
  '42501', 'only someone who approves who teaches may choose a lead instructor');
SELECT pg_temp.expect_error($q$UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = mgr,
                                                     chosen_at = now()
                                 FROM class_offer_requests r, b13 WHERE o.session_id = b2 AND r.class_offer_id = o.id
                                  AND r.instructor_id = lead$q$,
  '42501', 'a manager can see bids but not choose (Operations approves who teaches)');
UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = ops, chosen_at = now()
  FROM class_offer_requests r, b13 WHERE o.session_id = b2 AND r.class_offer_id = o.id AND r.instructor_id = lead;
UPDATE class_offer_requests r SET status = 'chosen' FROM b13 WHERE r.instructor_id = lead
   AND r.class_offer_id = (SELECT id FROM class_offers WHERE session_id = b2);
-- Airtable names the chosen instructor: the sync's assignment settles the offer.
INSERT INTO assignments (session_id, instructor_id, role, source) SELECT b2, lead, 'lead', 'airtable' FROM b13;
SELECT pg_temp.check((SELECT o.status = 'awarded' AND o.closed_at IS NOT NULL AND r.status = 'awarded'
                             AND a.class_offer_request_id = r.id AND other.status = 'declined'
                        FROM b13, class_offers o JOIN class_offer_requests r ON r.id = o.chosen_request_id
                        JOIN assignments a ON a.session_id = o.session_id AND a.role = 'lead' AND a.status = 'assigned'
                        JOIN class_offer_requests other ON other.class_offer_id = o.id AND other.id <> r.id
                       WHERE o.session_id = b2),
  'the chosen instructor''s assignment awards the offer, links the request and declines the others');
-- Someone who didn't request B1 is assigned: the offer closes.
INSERT INTO assignments (session_id, instructor_id, role, source) SELECT b1, texan, 'lead', 'airtable' FROM b13;
SELECT pg_temp.check((SELECT o.status = 'cancelled' AND o.closed_reason LIKE 'Another instructor%' AND r.status = 'closed'
                        FROM b13, class_offers o JOIN class_offer_requests r ON r.class_offer_id = o.id WHERE o.session_id = b1),
  'an instructor assigned without a request closes the offer and its requests');
-- A helper slot at the same time as a class the instructor already leads can't be requested.
INSERT INTO class_offers (session_id, role, rate_cents) SELECT b3, 'co', 5000 FROM b13;
SELECT pg_temp.expect_error($q$INSERT INTO class_offer_requests (class_offer_id, instructor_id)
                               SELECT o.id, texan FROM class_offers o, b13 WHERE o.session_id = b3$q$,
  '23514', 'an instructor can''t request a class at the same time as one they already teach');
INSERT INTO class_offer_requests (class_offer_id, instructor_id) SELECT o.id, hub FROM class_offers o, b13 WHERE o.session_id = b3;
UPDATE class_offer_requests r SET status = 'withdrawn' FROM b13 WHERE r.instructor_id = hub
   AND r.class_offer_id = (SELECT id FROM class_offers WHERE session_id = b3);
INSERT INTO time_off (instructor_id, during) SELECT hub, tstzrange(starts_at, ends_at) FROM b13, sessions WHERE id = b3;
SELECT pg_temp.expect_error($q$UPDATE class_offer_requests r SET status = 'pending' FROM b13 WHERE r.instructor_id = hub
                                  AND r.class_offer_id = (SELECT id FROM class_offers WHERE session_id = b3)$q$,
  '23514', 'requesting again after withdrawing is checked like a new request');
SELECT pg_temp.expect_error($q$UPDATE class_offers SET status = 'awarded' WHERE session_id = (SELECT b3 FROM b13)$q$,
  '23514', 'a closed offer records when it closed');

-- 0014: replacing Enrollware for the Ops Hub.
SELECT pg_temp.check((SELECT count(*) = 4 FROM permissions WHERE code IN ('class.red_cross_number', 'shipping.manage',
                                                                       'payment.charge_saved_card', 'pay.adjust')),
  'the four permissions for replacing Enrollware exist');
SELECT pg_temp.check(user_has_permission((SELECT id FROM user_accounts WHERE email = 'ops@example.test'), 'pay.adjust')
                     AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE role_code = 'test_cs_limited'
                                       AND permission_code = 'pay.adjust'),
  'customer service (all office work) adds extra pay; the limited test role doesn''t');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM role_permissions WHERE role_code = 'customer_service'
                               AND permission_code = 'shipping.manage'),
  'customer service marks kits shipped');
UPDATE sessions SET red_cross_class_numbers = ARRAY['CLS 1'] WHERE id = (SELECT b1 FROM b13);
SELECT pg_temp.check((SELECT red_cross_class_numbers = ARRAY['CLS 1'] FROM sessions WHERE id = (SELECT b1 FROM b13)),
  'a class keeps its Red Cross class numbers');
SELECT pg_temp.expect_error($q$INSERT INTO pay_adjustments (instructor_id, kind, amount_cents, reason, created_by_user_id)
                               SELECT lead, 'extra_pay', 0, 'nothing', ops FROM b13$q$,
  '23514', 'extra pay is never $0');
SELECT pg_temp.expect_error($q$INSERT INTO pay_adjustments (instructor_id, kind, amount_cents, reason, status, created_by_user_id)
                               SELECT lead, 'extra_pay', 500, 'travel', 'paid', ops FROM b13$q$,
  '23514', 'extra pay marked paid records when');
INSERT INTO pay_adjustments (instructor_id, session_id, kind, amount_cents, reason, created_by_user_id)
SELECT lead, b2, 'travel', 4000, 'Chicago extra pay', ops FROM b13;
SELECT pg_temp.expect_error($q$INSERT INTO payment_disputes (stripe_dispute_id, amount_cents, status, livemode, raw)
                               VALUES ('dp_1', 100, 'needs_response', false, '{}'), ('dp_1', 100, 'needs_response', false, '{}')$q$,
  '23505', 'a Stripe dispute is kept once');

-- 0015: vendor applications.
CREATE TEMP TABLE va15 AS
WITH a AS (
  INSERT INTO vendor_applications (reference, path, first_name, last_name, email, phone, heard_from, address_line1,
                                   city, state_code, postal_code, will_drive_two_hours, instructor_stage,
                                   certifying_orgs, red_cross_login_email, adult_manikins, infant_manikins,
                                   aed_trainers, limb_trainers, has_laptop_hdmi, has_printer, long_term_goal,
                                   background, attested_at)
  VALUES ('VA-TEST01', 'vendor', 'Pat', 'Lee', 'pat@example.test', '(804) 555-0100', 'Indeed Job Post',
          '1 Main St', 'Richmond', 'VA', '23220', true, 'full_time', ARRAY['ARC'], 'pat@example.test',
          4, 4, 4, 4, true, true, 'Subcontracting', 'Ten years of teaching.', now())
  RETURNING id)
SELECT id FROM a;
SELECT pg_temp.check((SELECT status = 'applied' FROM vendor_applications WHERE reference = 'VA-TEST01'),
  'a new vendor application starts as applied');
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET red_cross_login_email = NULL WHERE reference = 'VA-TEST01'$q$,
  '23514', 'a Red Cross applicant gives their Red Cross login email');
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET certifying_orgs = ARRAY['NSC'] WHERE reference = 'VA-TEST01'$q$,
  '23514', 'certifying organizations are ARC, AHA or HSI');
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET adult_manikins = -1 WHERE reference = 'VA-TEST01'$q$,
  '23514', 'equipment counts are never negative');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name,
                                 content_type, size_bytes, sha256, data)
                               SELECT id, 'resume', 'cv.docx', 'application/msword', 3, repeat('a', 64), 'abc'::bytea FROM va15$q$,
  '23514', 'uploads are PDFs or images only');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name,
                                 content_type, size_bytes, sha256, data, check_status)
                               SELECT id, 'resume', 'cv.pdf', 'application/pdf', 3, repeat('a', 64), 'abc'::bytea, 'passed' FROM va15$q$,
  '23514', 'a checked document records when it was checked');
SELECT pg_temp.check(user_has_permission((SELECT id FROM user_accounts WHERE email = 'ops@example.test'), 'vendor_application.view')
                     AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE role_code = 'test_cs_limited'
                                       AND permission_code = 'vendor_application.view'),
  'customer service (all office work) sees vendor applications; the limited test role doesn''t');

-- 0016: vendor application review.
SELECT pg_temp.check((SELECT count(*) = 11 AND bool_and(built_in) FROM vendor_application_statuses WHERE built_in),
  'the eleven built-in vendor application statuses are there');
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET status = 'no_such_status' WHERE reference = 'VA-TEST01'$q$,
  '23514', 'an application''s status is one from the list');
SELECT pg_temp.expect_error($q$UPDATE vendor_application_statuses SET label = 'Approved' WHERE code = 'verified'$q$,
  '23514', 'built-in statuses keep their name');
SELECT pg_temp.expect_error($q$DELETE FROM vendor_application_statuses WHERE code = 'needs_fix'$q$,
  '23514', 'built-in statuses can''t be deleted');
UPDATE vendor_application_statuses SET applicant_message = 'Checking your documents.' WHERE code = 'applied';
SELECT pg_temp.check(true, 'a built-in status''s message for the applicant can be reworded');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_statuses (code, label, stage, applicant_message)
                               VALUES ('waiting_insurance', 'Waiting on insurance', 'waiting_on_applicant', 'Send us your insurance.')$q$,
  '23514', 'a custom status records the admin who added it');
INSERT INTO vendor_application_statuses (code, label, stage, applicant_message, staff_note, created_by_user_id)
VALUES ('waiting_insurance', 'Waiting on insurance', 'waiting_on_applicant', 'Send us your insurance.',
        'Use when insurance is the last thing missing.', (SELECT id FROM user_accounts WHERE email = 'ops@example.test'));
SELECT pg_temp.expect_error($q$UPDATE vendor_application_statuses SET stage = 'gone' WHERE code = 'waiting_insurance'$q$,
  '23514', 'a custom status sits in one of the fixed stages');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_statuses (code, label, stage, applicant_message, created_by_user_id)
                               VALUES ('insurance_wait', 'waiting on insurance ', 'with_staff', 'x', (SELECT id FROM user_accounts WHERE email = 'ops@example.test'))$q$,
  '23505', 'two statuses can''t share a name');
UPDATE vendor_applications SET status = 'waiting_insurance' WHERE reference = 'VA-TEST01';
SELECT pg_temp.check((SELECT status_changed_at = now() FROM vendor_applications WHERE reference = 'VA-TEST01'),
  'a status change records when it happened');
UPDATE vendor_application_statuses SET active = false WHERE code = 'waiting_insurance';
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET status = 'applied' WHERE reference = 'VA-TEST01';
                               UPDATE vendor_applications SET status = 'waiting_insurance' WHERE reference = 'VA-TEST01'$q$,
  '23514', 'a switched-off status can''t be newly set');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_events (vendor_application_id, kind, from_status, to_status, actor_user_id)
                               SELECT id, 'status', 'applied', 'verified', (SELECT id FROM user_accounts WHERE email = 'ops@example.test') FROM va15$q$,
  '23514', 'a status change made by staff carries a note');
INSERT INTO vendor_application_events (vendor_application_id, kind, from_status, to_status)
SELECT id, 'status', 'applied', 'needs_fix' FROM va15;
SELECT pg_temp.check(true, 'the automatic checks change a status without a note');
INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name, content_type, size_bytes, sha256, data)
SELECT id, 'resume', 'cv.pdf', 'application/pdf', 3, repeat('a', 64), 'abc'::bytea FROM va15;
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name,
                                 content_type, size_bytes, sha256, data, replaces_document_id)
                               SELECT va15.id, 'resume', 'cv2.pdf', 'application/pdf', 3, repeat('a', 64), 'abc'::bytea,
                                      (SELECT id FROM vendor_application_documents LIMIT 1) FROM va15$q$,
  '23514', 'a document that replaces another is a resubmission');
SELECT pg_temp.expect_error($q$UPDATE vendor_applications SET follow_token_hash = 'x'::bytea WHERE reference = 'VA-TEST01'$q$,
  '23514', 'a follow link has an expiry');
SELECT pg_temp.check(user_has_permission((SELECT id FROM user_accounts WHERE email = 'ops@example.test'), 'vendor_application.manage')
                     AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code = 'vendor_application.statuses'),
  'operations manages applications; only admins edit the status list');

-- 0017: the vendor form may be embedded on any website until admins narrow it.
SELECT pg_temp.check((SELECT value #>> '{}' = '*' FROM app_settings WHERE key = 'vendor_form_embed_sites'),
  'the vendor form can be embedded on other websites by default');

-- 0018: the Associate Partner application, the documents to download, the signed agreement.
INSERT INTO associate_applications (reference, first_name, last_name, email, phone, city, state_code, postal_code,
                                    instructor_stage, certifying_orgs, red_cross_login_email, business_name,
                                    business_status, yearly_students, call_times, attested_at)
VALUES ('AP-TEST01', 'Pat', 'Lee', 'pat@example.test', '(804) 555-0100', 'Richmond', 'VA', '23220', 'full_time',
        ARRAY['ARC'], 'pat@example.test', 'Lee CPR LLC', 'running', '100_499', ARRAY['mornings'], now());
SELECT pg_temp.check((SELECT status = 'applied' FROM associate_applications WHERE reference = 'AP-TEST01'),
  'a new Associate Partner application starts as applied');
SELECT pg_temp.expect_error($q$INSERT INTO associate_applications (reference, first_name, last_name, email, phone, city,
                                 state_code, postal_code, instructor_stage, business_name, business_status,
                                 yearly_students, attested_at)
                               VALUES ('AP-TEST02', 'Pat', 'Lee', 'PAT@example.test', '(804) 555-0100', 'Richmond', 'VA',
                                       '23220', 'full_time', 'Lee CPR LLC', 'running', '100_499', now())$q$,
  '23505', 'one open Associate Partner application per email');
SELECT pg_temp.expect_error($q$UPDATE associate_applications SET status = 'approved' WHERE reference = 'AP-TEST01'$q$,
  '23514', 'Associate Partner statuses are a fixed list');
SELECT pg_temp.expect_error($q$UPDATE associate_applications SET red_cross_login_email = NULL WHERE reference = 'AP-TEST01'$q$,
  '23514', 'a Red Cross Associate applicant gives their Red Cross login email');
SELECT pg_temp.expect_error($q$UPDATE associate_applications SET call_times = ARRAY['weekends'] WHERE reference = 'AP-TEST01'$q$,
  '23514', 'call times are mornings, afternoons or evenings');
UPDATE associate_applications SET status_changed_at = now() - interval '1 day' WHERE reference = 'AP-TEST01';
UPDATE associate_applications SET status = 'call_booked' WHERE reference = 'AP-TEST01';
SELECT pg_temp.check((SELECT status_changed_at > now() - interval '1 minute' FROM associate_applications
                       WHERE reference = 'AP-TEST01'), 'an Associate status change records when it happened');
SELECT pg_temp.expect_error($q$INSERT INTO associate_application_events (associate_application_id, kind, to_status, actor_user_id)
                               SELECT id, 'status', 'requirements', (SELECT id FROM user_accounts WHERE email = 'ops@example.test')
                                 FROM associate_applications WHERE reference = 'AP-TEST01'$q$,
  '23514', 'an Associate status change made by staff carries a note');
UPDATE associate_applications SET status = 'withdrawn' WHERE reference = 'AP-TEST01';
INSERT INTO associate_applications (reference, first_name, last_name, email, phone, city, state_code, postal_code,
                                    instructor_stage, business_name, business_status, yearly_students, attested_at)
VALUES ('AP-TEST02', 'Pat', 'Lee', 'pat@example.test', '(804) 555-0100', 'Richmond', 'VA', '23220', 'full_time',
        'Lee CPR LLC', 'running', '100_499', now());
SELECT pg_temp.check(true, 'a closed Associate application doesn''t stop a new one');
INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name, content_type, size_bytes, sha256, data)
SELECT id, 'responsibilities_agreement', 'pra.pdf', 'application/pdf', 3, repeat('b', 64), 'abc'::bytea FROM va15;
SELECT pg_temp.check(true, 'the signed Professional Responsibilities Agreement is a document type');
SELECT pg_temp.check((SELECT count(*) = 3 AND bool_and(data IS NULL) FROM vendor_form_downloads)
                     AND (SELECT link_url LIKE 'https://www.irs.gov/%' FROM vendor_form_downloads WHERE code = 'w9'),
  'the W-9, Handbook and agreement downloads exist; the W-9 is the IRS''s');
SELECT pg_temp.expect_error($q$UPDATE vendor_form_downloads SET data = 'x'::bytea WHERE code = 'instructor_handbook'$q$,
  '23514', 'an uploaded download has its file name, type, size and hash');
SELECT pg_temp.expect_error($q$UPDATE vendor_form_downloads SET file_name = 'w9.pdf', content_type = 'application/pdf',
                                 size_bytes = 1, sha256 = repeat('c', 64), data = 'x'::bytea WHERE code = 'w9'$q$,
  '23514', 'a download is a link or a file, not both');
SELECT pg_temp.check(user_has_permission((SELECT id FROM user_accounts WHERE email = 'ops@example.test'), 'associate_application.manage'),
  'operations manages Associate Partner applications');

-- 0019: certificates without a slot, the reading cache, signatures.
INSERT INTO vendor_application_documents (vendor_application_id, doc_type, file_name, content_type, size_bytes, sha256, data,
                                          stated_details)
SELECT id, 'instructor_cert', 'certs.pdf', 'application/pdf', 3, repeat('d', 64), 'abc'::bytea,
       '[{"title": "BLS Instructor", "organization": "ARC", "expires": "2027-01-31"}]' FROM va15;
SELECT pg_temp.check(true, 'an instructor certificate needs no labeled slot');
SELECT pg_temp.expect_error($q$INSERT INTO vendor_application_documents (vendor_application_id, doc_type, cert_key, file_name,
                                 content_type, size_bytes, sha256, data)
                               SELECT id, 'resume', 'arc_bls', 'r.pdf', 'application/pdf', 3, repeat('e', 64), 'abc'::bytea FROM va15$q$,
  '23514', 'only certificates carry a certificate slot');
INSERT INTO certificate_readings (sha256, details) VALUES (repeat('f', 64), '{"certificates": []}');
SELECT pg_temp.expect_error($q$INSERT INTO certificate_readings (sha256, details) VALUES (repeat('f', 64), '{}')$q$,
  '23505', 'one reading per certificate file');
SELECT pg_temp.expect_error($q$UPDATE associate_applications SET signature_name = 'Pat Lee' WHERE reference = 'AP-TEST02'$q$,
  '23514', 'an Associate signature has its time');
SELECT pg_temp.expect_error($q$UPDATE associate_applications SET red_cross_instructor = 'maybe' WHERE reference = 'AP-TEST02'$q$,
  '23514', 'Red Cross instructor is yes or will bridge');
SELECT pg_temp.check((SELECT value::text LIKE '%$10 per certification%' FROM app_settings WHERE key = 'associate_terms')
                     AND (SELECT value::text NOT LIKE '%Amy%' FROM app_settings WHERE key = 'associate_terms'),
  'the Associate terms are seeded, without staff names');

-- 0020: Airtable's Instructors fields and the lead status.
INSERT INTO instructors (first_name, last_name, status, airtable_status, employment_types, weekly_hours)
VALUES ('Lee', 'Lead', 'lead', 'Lead', '{1099}', '{"Mon": ["8:00 AM", "5:00 PM"]}');
SELECT pg_temp.check(true, 'an Airtable lead is kept with the lead status');
SELECT pg_temp.expect_error($q$INSERT INTO instructors (first_name, last_name, status) VALUES ('X', 'Y', 'prospect')$q$,
  '23514', 'instructor status is one of the known ones');
SELECT pg_temp.expect_error($q$UPDATE instructors SET equipment_adult_manikins = -1 WHERE last_name = 'Lead'$q$,
  '23514', 'equipment counts are not negative');

-- 0021: certified helpers on Instructor Training classes, and no double booking.
SELECT pg_temp.check((SELECT count(*) = 3 FROM app_settings WHERE key LIKE 'certified\_helper\_%'),
  'the three certified helper settings exist');
-- An Instructor Training class in the small room, an FA class at the same time in the big room, another IT class later.
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity, location_type, waitlist_limit)
SELECT m.id, si.id, r.id, cf.id, 'blended', d.st, d.st + interval '8 hours', 'America/New_York', d.slug,
       true, cf.one_instructor_max, r.max_student_count, cf.one_instructor_max, 'one_instructor', 0
FROM metros m, sites si, rooms r, course_families cf,
     (VALUES ('Small', 'IT', now() + interval '250 days', 'ch-it'), ('Big', 'FA_CPR_AED', now() + interval '250 days', 'ch-fa'),
             ('Small', 'IT', now() + interval '252 days', 'ch-it2'), ('Big', 'FA_CPR_AED', now() + interval '252 days', 'ch-fa2'))
       AS d (room, fam, st, slug)
WHERE m.slug = 'richmond-va' AND si.slug = 'henrico' AND r.site_id = si.id AND r.name = d.room AND cf.code = d.fam;
INSERT INTO instructors (first_name, last_name, full_name, home_metro_id)
SELECT 'Helper', x, 'Helper ' || x, (SELECT id FROM metros WHERE slug = 'richmond-va')
FROM unnest(ARRAY['Ann', 'Ben', 'Cal', 'Dee', 'None']) AS x;
INSERT INTO instructor_certs (instructor_id, cert_type, expires_on)
SELECT i.id, c.t, c.exp FROM instructors i JOIN (VALUES
  ('Helper Ann', 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400), ('Helper Ben', 'ARC_BLS_INSTRUCTOR_R25', current_date + 400),
  ('Helper Cal', 'ARC_INSTRUCTOR_TRAINER_R25', current_date + 400), ('Helper Dee', 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 10))
  AS c (n, t, exp) ON c.n = i.full_name;
CREATE TEMP TABLE h21 AS
SELECT (SELECT id FROM sessions WHERE slug = 'ch-it') AS it, (SELECT id FROM sessions WHERE slug = 'ch-fa') AS fa,
       (SELECT id FROM sessions WHERE slug = 'ch-it2') AS it2, (SELECT id FROM sessions WHERE slug = 'ch-fa2') AS fa2,
       (SELECT id FROM instructors WHERE full_name = 'Helper Ann') AS ann, (SELECT id FROM instructors WHERE full_name = 'Helper Ben') AS ben,
       (SELECT id FROM instructors WHERE full_name = 'Helper Cal') AS cal, (SELECT id FROM instructors WHERE full_name = 'Helper Dee') AS dee,
       (SELECT id FROM instructors WHERE full_name = 'Helper None') AS nocert,
       (SELECT id FROM user_accounts WHERE email = 'ops@example.test') AS ops,
       (SELECT id FROM user_accounts WHERE email = 'cs@example.test') AS cs;
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT fa, ann, 'certified_helper', 'console', ops FROM h21$q$,
  '23514', 'a certified helper is only for Instructor Training classes');
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it, nocert, 'certified_helper', 'console', ops FROM h21$q$,
  '23514', 'a certified helper needs a certification');
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it, dee, 'certified_helper', 'console', ops FROM h21$q$,
  '23514', 'a certified helper''s certification must be current on the class date');
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it, ann, 'certified_helper', 'console', cs FROM h21$q$,
  '42501', 'only someone who adds helpers in the city may add a certified helper');
INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id) SELECT it, ann, 'certified_helper', 'console', ops FROM h21;
SELECT pg_temp.check((SELECT rate_cents = 5000 FROM assignments, h21 WHERE session_id = it AND instructor_id = ann),
  'a certified helper''s pay is taken from the setting ($50)');
INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id) SELECT it, ben, 'certified_helper', 'console', ops FROM h21;
SELECT pg_temp.check((SELECT count(*) = 2 FROM assignments, h21 WHERE session_id = it AND role = 'certified_helper' AND status = 'assigned'),
  'a class can have two certified helpers (the one-per-role rule is for the lead and the helper instructor)');
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it, cal, 'certified_helper', 'console', ops FROM h21$q$,
  '23514', 'no more certified helpers than certified_helper_max');
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source)
                               SELECT fa, ann, 'lead', 'airtable' FROM h21$q$,
  '23P01', 'a certified helper can''t also teach another class at the same time (double booking)');
-- Cal leads the class (its Instructor Trainer). Ben steps down, so there's room for one more helper, but not Cal.
INSERT INTO assignments (session_id, instructor_id, role, source) SELECT it, cal, 'lead', 'airtable' FROM h21;
UPDATE assignments SET status = 'removed', released_at = now(), released_by = 'ops' FROM h21
 WHERE session_id = it AND instructor_id = ben;
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it, cal, 'certified_helper', 'console', ops FROM h21$q$,
  '23P01', 'the class''s Instructor Trainer can''t also be one of its certified helpers');
INSERT INTO time_off (instructor_id, during) SELECT ben, tstzrange(starts_at, ends_at) FROM h21, sessions WHERE id = it2;
SELECT pg_temp.expect_error($q$INSERT INTO assignments (session_id, instructor_id, role, source, awarded_by_user_id)
                               SELECT it2, ben, 'certified_helper', 'console', ops FROM h21$q$,
  '23514', 'a certified helper can''t be added while away (time off)');
INSERT INTO pay_records (assignment_id, instructor_id, session_id, role, amount_cents)
SELECT a.id, a.instructor_id, a.session_id, a.role, a.rate_cents FROM assignments a, h21 WHERE a.session_id = it AND a.instructor_id = ann;
SELECT pg_temp.check(true, 'a certified helper gets a pay record like an instructor');
-- Choosing: someone already chosen (waiting for Airtable) for another class at that time can't be chosen again.
INSERT INTO instructor_certs (instructor_id, cert_type, expires_on) SELECT dee, 'ARC_FA_CPR_AED_INSTRUCTOR_R25', current_date + 400 FROM h21;
UPDATE instructors SET status = 'active' FROM h21 WHERE id = dee;
INSERT INTO class_offers (session_id, role, rate_cents) SELECT fa2, 'lead', 9000 FROM h21;
INSERT INTO class_offers (session_id, role, rate_cents) SELECT it2, 'lead', 9000 FROM h21;
INSERT INTO instructor_certs (instructor_id, cert_type, expires_on) SELECT dee, 'ARC_INSTRUCTOR_TRAINER_R25', current_date + 400 FROM h21;
INSERT INTO class_offer_requests (class_offer_id, instructor_id) SELECT o.id, dee FROM class_offers o, h21 WHERE o.session_id IN (fa2, it2);
UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = ops, chosen_at = now()
  FROM class_offer_requests r, h21 WHERE o.session_id = fa2 AND r.class_offer_id = o.id AND r.instructor_id = dee;
SELECT pg_temp.expect_error($q$UPDATE class_offers o SET status = 'chosen', chosen_request_id = r.id, chosen_by_user_id = ops,
                                                     chosen_at = now()
                                 FROM class_offer_requests r, h21 WHERE o.session_id = it2 AND r.class_offer_id = o.id
                                  AND r.instructor_id = dee$q$,
  '23514', 'an instructor already chosen for another class at that time can''t be chosen (double booking)');

-- 0022: four roles, one per account (0031: Customer service is the Ops Hub's service role, given to nobody).
SELECT pg_temp.check(
  (SELECT array_agg(code ORDER BY code) FROM roles WHERE NOT is_retired AND code NOT LIKE 'test\_%' AND code <> 'people_admin')
  = ARRAY['admin', 'customer_service', 'instructor', 'student'],
  'the live roles are Superadmin, Instructor, Student and the Ops Hub''s service role');
SELECT pg_temp.check(NOT EXISTS (SELECT 1 FROM role_permissions rp JOIN roles r ON r.code = rp.role_code WHERE r.is_retired),
  'retired roles grant nothing');
SELECT pg_temp.check(
  (SELECT count(*) = 4 FROM role_permissions WHERE role_code = 'customer_service'
     AND permission_code IN ('refund.approve_large', 'teaching.award', 'class.capacity_override', 'vendor_application.manage'))
  AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE role_code = 'customer_service'
                   AND permission_code IN ('user.manage', 'api_key.manage', 'role.manage', 'settings.manage')),
  'customer service does all office work; people, roles, keys and settings stay with the Superadmin');
INSERT INTO user_accounts (email, display_name, status) VALUES
  ('onerole@example.test', 'One Role', 'active'), ('newstaff@example.test', 'New Staff', 'active');
SELECT pg_temp.expect_error(
  $q$INSERT INTO user_roles (user_account_id, role_code)
     SELECT id, 'manager' FROM user_accounts WHERE email = 'onerole@example.test'$q$,
  '23514', 'a retired role cannot be given');
INSERT INTO user_roles (user_account_id, role_code) SELECT id, 'student' FROM user_accounts WHERE email = 'onerole@example.test';
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'onerole@example.test'), 'instructor',
       (SELECT id FROM user_accounts WHERE email = 'admin2@example.test');
SELECT pg_temp.check(
  (SELECT array_agg(role_code) FROM user_roles
    WHERE user_account_id = (SELECT id FROM user_accounts WHERE email = 'onerole@example.test') AND revoked_at IS NULL)
  = ARRAY['instructor'],
  'giving the instructor role replaces the student role');
INSERT INTO user_roles (user_account_id, role_code) SELECT id, 'student' FROM user_accounts WHERE email = 'onerole@example.test';
SELECT pg_temp.check(
  (SELECT count(*) = 1 FROM user_roles
    WHERE user_account_id = (SELECT id FROM user_accounts WHERE email = 'onerole@example.test') AND revoked_at IS NULL),
  'an instructor never becomes a student too (they book with a separate account)');
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'newstaff@example.test'), 'instructor',
       (SELECT id FROM user_accounts WHERE email = 'admin2@example.test');
INSERT INTO user_roles (user_account_id, role_code, granted_by_user_id)
SELECT (SELECT id FROM user_accounts WHERE email = 'newstaff@example.test'), 'admin',
       (SELECT id FROM user_accounts WHERE email = 'admin2@example.test');
SELECT pg_temp.check(
  (SELECT array_agg(role_code) FROM user_roles
    WHERE user_account_id = (SELECT id FROM user_accounts WHERE email = 'newstaff@example.test') AND revoked_at IS NULL)
  = ARRAY['admin'],
  'a person holds one role: Superadmin replaces Instructor');

-- 0023: the waiting list with a saved card.
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164)
     VALUES (%s, %s, 'No', 'List', 'nolist@example.test', '+18045551299')$q$, s2, ap),
  '23514', 'nobody can join a waiting list at a one-instructor location') FROM ids;
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT metro_id, site_id, room_id, course_family_id, delivery_mode, '2027-02-20 14:00+00', '2027-02-20 18:00+00',
       time_zone, '2027-02-20-wl-0023', true, 12, 20, 12
  FROM sessions, ids WHERE sessions.id = s1;
INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
SELECT (SELECT id FROM sessions WHERE slug = '2027-02-20-wl-0023'), product_id, course_family_id, delivery_mode, price_cents
  FROM session_products, ids WHERE session_id = s1;
SELECT pg_temp.book((SELECT id FROM sessions WHERE slug = '2027-02-20-wl-0023'), ap, 1, 'wlsame') FROM ids;
INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164, status)
SELECT (SELECT id FROM sessions WHERE slug = '2027-02-20-wl-0023'), ap, 'Grp', 'Lead', 'grplead@example.test',
       '+18045551300', 'card_pending' FROM ids;
SELECT pg_temp.expect_error(
  $q$INSERT INTO waitlist_entry_people (waitlist_entry_id, position, first_name, last_name, email)
     SELECT id, 2, 'Al', 'Ready', 'wlsame1@example.test' FROM waitlist_entries WHERE email = 'grplead@example.test'$q$,
  '23514', 'someone who already has the course within 18 months cannot be named on a waiting-list place');
INSERT INTO waitlist_entry_people (waitlist_entry_id, position, first_name, last_name, email)
SELECT id, 1, 'Grp', 'Lead', 'grplead@example.test' FROM waitlist_entries WHERE email = 'grplead@example.test';
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164, party_size)
     VALUES ((SELECT id FROM sessions WHERE slug = '2027-02-20-wl-0023'), %s, 'Big', 'Group', 'biggrp@example.test',
             '+18045551301', 8)$q$, ap),
  '23514', 'places still saving their card count toward the list limit') FROM ids;
SELECT pg_temp.check(NOT EXISTS (SELECT 1 FROM waitlist_queue WHERE email = 'grplead@example.test'),
  'a place saving its card has no position in line yet');
UPDATE waitlist_entries SET status = 'card_declined' WHERE email = 'grplead@example.test';
SELECT pg_temp.check((SELECT position = 1 FROM waitlist_queue WHERE email = 'grplead@example.test'),
  'a refused card keeps the place in line');
SELECT pg_temp.expect_error(format(
  $q$INSERT INTO waitlist_entries (session_id, preferred_product_id, first_name, last_name, email, phone_e164)
     VALUES ((SELECT id FROM sessions WHERE slug = '2027-02-20-wl-0023'), %s, 'Grp', 'Again', 'grplead@example.test',
             '+18045551300')$q$, ap),
  '23505', 'one live place per email per class, a refused card included') FROM ids;
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'waitlist_offers_kind_check')
                     AND (SELECT count(*) = 2 FROM app_settings
                           WHERE key IN ('waitlist_enroll_cutoff_hours', 'waitlist_card_minutes')),
  'waiting-list offers are a pay link or a charge to the saved card, with the 24-hour and card settings');

-- ---------------------------------------------------------------------------
-- 0024: credit codes and the transfer rules
-- ---------------------------------------------------------------------------
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT metro_id, site_id, room_id, course_family_id, delivery_mode, '2027-03-06 14:00+00', '2027-03-06 18:00+00',
       time_zone, '2027-03-06-cr-0024', true, 12, 20, 12
  FROM sessions, ids WHERE sessions.id = s1;
INSERT INTO sessions (metro_id, site_id, room_id, course_family_id, delivery_mode, starts_at, ends_at, time_zone, slug,
                      is_published, one_instructor_max, room_max_student_count, capacity)
SELECT metro_id, site_id, room_id, course_family_id, delivery_mode, now() + interval '5 hours',
       now() + interval '9 hours', time_zone, 'soon-cr-0024', true, 12, 20, 12
  FROM sessions, ids WHERE sessions.id = s1;
INSERT INTO session_products (session_id, product_id, course_family_id, delivery_mode, price_cents)
SELECT x.id, sp.product_id, sp.course_family_id, sp.delivery_mode, sp.price_cents
  FROM session_products sp, ids, sessions x WHERE sp.session_id = s1 AND x.slug IN ('2027-03-06-cr-0024', 'soon-cr-0024');
SELECT pg_temp.book((SELECT id FROM sessions WHERE slug = '2027-03-06-cr-0024'), ap, 1, 'credit') FROM ids;
UPDATE registrations SET amount_paid_cents = 10800 WHERE attendee_email = 'credit1@example.test';
SELECT pg_temp.expect_error(
  $q$INSERT INTO credit_codes (code, amount_cents, balance_cents, source_registration_id, issued_to_first_name,
                               issued_to_email, via, expires_at, livemode)
     SELECT 'NBC-AAAA-BBBB', 10800, 10800, id, 'Student', 'credit1@example.test', 'student', now() + interval '1 year', false
       FROM registrations WHERE attendee_email = 'credit1@example.test'$q$,
  '23514', 'a credit needs its seat turned in first');
UPDATE registrations SET status = 'cancelled', cancelled_at = now(), cancel_reason_code = 'credit'
 WHERE attendee_email = 'credit1@example.test';
SELECT pg_temp.expect_error(
  $q$INSERT INTO credit_codes (code, amount_cents, balance_cents, source_registration_id, issued_to_first_name,
                               issued_to_email, via, expires_at, livemode)
     SELECT 'NBC-AAAA-BBBB', 10900, 10900, id, 'Student', 'credit1@example.test', 'student', now() + interval '1 year', false
       FROM registrations WHERE attendee_email = 'credit1@example.test'$q$,
  '23514', 'a credit is worth at most what its seat paid');
INSERT INTO credit_codes (code, amount_cents, balance_cents, source_registration_id, issued_to_first_name,
                          issued_to_email, via, expires_at, livemode)
SELECT 'NBC-AAAA-BBBB', 10800, 10800, id, 'Student', 'credit1@example.test', 'student', now() + interval '1 year', false
  FROM registrations WHERE attendee_email = 'credit1@example.test';
INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode, subtotal_cents, total_cents,
                    discount_cents)
VALUES ('web', 'Use', 'Credit', 'usecredit@example.test', false, 10800, 4800, 6000);
INSERT INTO credit_redemptions (credit_code_id, order_id, amount_cents)
SELECT (SELECT id FROM credit_codes WHERE code = 'NBC-AAAA-BBBB'), id, 6000 FROM orders WHERE buyer_email = 'usecredit@example.test';
SELECT pg_temp.check((SELECT balance_cents = 4800 AND status = 'active' FROM credit_codes WHERE code = 'NBC-AAAA-BBBB'),
  'using a code takes its amount off the balance');
INSERT INTO orders (channel, buyer_first_name, buyer_last_name, buyer_email, livemode, subtotal_cents, total_cents)
VALUES ('web', 'Too', 'Much', 'toomuch@example.test', false, 10800, 10800);
SELECT pg_temp.expect_error(
  $q$INSERT INTO credit_redemptions (credit_code_id, order_id, amount_cents)
     SELECT (SELECT id FROM credit_codes WHERE code = 'NBC-AAAA-BBBB'), id, 5000 FROM orders WHERE buyer_email = 'toomuch@example.test'$q$,
  '23514', 'a code can''t be used for more than its balance');
UPDATE orders SET status = 'expired', expired_at = now() WHERE buyer_email = 'usecredit@example.test';
SELECT pg_temp.check((SELECT balance_cents = 10800 FROM credit_codes WHERE code = 'NBC-AAAA-BBBB')
                     AND (SELECT reversed_at IS NOT NULL FROM credit_redemptions d JOIN orders o ON o.id = d.order_id
                           WHERE o.buyer_email = 'usecredit@example.test'),
  'an order that lapses unpaid gives its credit back');
SELECT pg_temp.book((SELECT id FROM sessions WHERE slug = '2027-03-06-cr-0024'), ap, 1, 'mover') FROM ids;
SELECT pg_temp.expect_error(
  $q$INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id, to_product_id,
                                         reason, via)
     SELECT r.id, r.session_id, r.product_id, (SELECT id FROM sessions WHERE slug = 'soon-cr-0024'), r.product_id,
            'customer_request', 'customer_link'
       FROM registrations r WHERE attendee_email = 'mover1@example.test'$q$,
  '23514', 'no transfer into a class starting within 24 hours');
INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id, to_product_id,
                                    reason, via)
SELECT r.id, r.session_id, r.product_id, s1, r.product_id, 'customer_request', 'customer_link'
  FROM registrations r, ids WHERE attendee_email = 'mover1@example.test';
SELECT pg_temp.expect_error(
  $q$INSERT INTO registration_transfers (registration_id, from_session_id, from_product_id, to_session_id, to_product_id,
                                         reason, via)
     SELECT r.id, r.session_id, r.product_id, ids.s1, r.product_id, 'customer_request', 'customer_link'
       FROM registrations r, ids WHERE attendee_email = 'mover1@example.test'$q$,
  '23514', 'a student moves a seat themselves only once');
SELECT pg_temp.check((SELECT count(*) = 2 FROM role_permissions WHERE role_code = 'customer_service'
                       AND permission_code IN ('booking.credit', 'certificate.record')),
  'customer service can turn seats into credit and record certificate links');

-- ---------------------------------------------------------------------------
-- 0025: team alerts, confirm reminders, Enrollware history
-- ---------------------------------------------------------------------------
INSERT INTO team_alerts (kind, desk, title, dedupe_key) VALUES ('certificate_late', 'customer_service', 'Check', 'chk-0025');
SELECT pg_temp.expect_error(
  $q$INSERT INTO team_alerts (kind, desk, title, dedupe_key) VALUES ('certificate_late', 'customer_service', 'Again', 'chk-0025')$q$,
  '23505', 'a team alert is raised once (dedupe_key)');
SELECT pg_temp.expect_error(
  $q$UPDATE team_alerts SET handled_at = now() WHERE dedupe_key = 'chk-0025'$q$,
  '23514', 'a handled alert says who handled it');
SELECT pg_temp.check((SELECT column_default = '0' FROM information_schema.columns
                       WHERE table_name = 'assignments' AND column_name = 'confirm_reminders_sent'),
  'assignments count confirm reminders, from 0');
SELECT pg_temp.check((SELECT count(*) = 2 FROM role_permissions WHERE role_code = 'customer_service'
                       AND permission_code IN ('alerts.view', 'history.view'))
                     AND NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code = 'reports.view'),
  'customer service sees alerts and history; reports are for Superadmins');
SELECT pg_temp.check((SELECT value = 'false'::jsonb FROM app_settings WHERE key = 'airtable_instructor_writeback'),
  'writing instructor changes to Airtable starts switched off');

-- 0026: staff groups, alert routing, refund approvers, helper instructors, class changes
-- ---------------------------------------------------------------------------
SELECT pg_temp.check((SELECT count(*) = 5 FROM staff_groups)
                     AND (SELECT group_code = 'class_processing' FROM alert_routes WHERE kind = 'certificate_late'),
  'five staff groups (Class processing among them) and every alert kind has a route');
INSERT INTO team_alerts (kind, desk, title, dedupe_key) VALUES ('roster_missing', 'class_processing', 'Check', 'chk-0026');
SELECT pg_temp.expect_error(
  $q$INSERT INTO team_alerts (kind, desk, title, dedupe_key) VALUES ('roster_missing', 'payments', 'x', 'chk-0026b')$q$,
  '23514', 'alerts go to a known desk');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'refunds_approver_group')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'assignments_co_timing')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'assignments_co_opens_room')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'assignments_co_leaves'),
  'refund approvers and helper-instructor timing and seats are enforced by the database');
SELECT pg_temp.check((SELECT value = '36'::jsonb FROM app_settings WHERE key = 'co_instructor_cutoff_hours')
                     AND (SELECT value = '24'::jsonb FROM app_settings WHERE key = 'co_instructor_no_add_hours')
                     AND (SELECT value = 'true'::jsonb FROM app_settings WHERE key = 'require_birth_date'),
  'helper-instructor cutoff 36 hours, no helper inside 24 hours, birth dates required (0039)');
SELECT pg_temp.check(NOT EXISTS (SELECT 1 FROM role_permissions WHERE permission_code = 'alerts.settings'),
  'alert settings are for Superadmins');
SELECT pg_temp.check((SELECT count(*) = 0 FROM class_change_seats WHERE status = 'accepted' AND transfer_id IS NULL),
  'an accepted class change always has its transfer');

-- 0027: corporate codes
-- ---------------------------------------------------------------------------
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'corporate_code_uses_check')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'credit_codes_code_not_taken')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'orders_release_corporate_seats'),
  'corporate code seats, dates and courses are enforced; credit and corporate codes never share a code');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM role_permissions WHERE role_code = 'customer_service'
                              AND permission_code = 'corporate.manage'),
  'customer service makes corporate codes');

-- 0028: only active 1099 instructors can sign in
-- ---------------------------------------------------------------------------
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_instructor_portal_rule')
                     AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_refuse_ineligible_instructor_account'),
  'the instructor portal rule (active 1099 in Airtable) is enforced by the database');
SELECT pg_temp.check(NOT EXISTS (SELECT 1 FROM instructors i JOIN user_accounts a ON a.id = i.user_account_id
                                  WHERE NOT i.portal_eligible AND a.status = 'active' AND is_instructor_only_account(a.id)),
  'no instructor who is not active 1099 can sign in');

-- 0029: a Superadmin approves refunds too; the helper instructor minimum is 13 / 10.
SELECT pg_temp.check(position('grants_all' IN (SELECT prosrc FROM pg_proc WHERE proname = 'trg_refund_approver_group')) > 0,
  'a Superadmin may approve a refund that needs approval');
SELECT pg_temp.check((SELECT value FROM app_settings WHERE key = 'co_instructor_min_enrollment')
                     = '{"BLS": 10, "FA_CPR_AED": 13}'::jsonb, 'helper instructor minimum is 13 / 10');

-- 0030: an add-on's course can be limited to blended or classroom classes
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'addon_courses'
                              AND column_name = 'delivery_mode')
                     AND EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'addon_courses_delivery_mode_check'),
  'an add-on course row can be limited to blended or classroom classes');
SELECT pg_temp.check((SELECT value FROM app_settings WHERE key = 'bring_a_friend_courses') = '["FA_CPR_AED", "BLS"]'::jsonb,
  'Bring a Friend is offered with First Aid/CPR/AED and BLS, not Instructor Training');

-- 0031: three roles people hold; customer service works in the Ops Hub through its service account
SELECT pg_temp.check((SELECT is_service AND is_self_service FROM roles WHERE code = 'customer_service'),
  'Customer service is the Ops Hub''s service role: nobody is given it');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM user_accounts a JOIN user_roles ur ON ur.user_account_id = a.id
                              WHERE a.email = 'opshub-service@nationsbestcpr.com' AND ur.role_code = 'customer_service'
                                AND ur.revoked_at IS NULL AND a.status = 'active'),
  'the Ops Hub has its own active service account');
SELECT pg_temp.check(position('is_service' IN (SELECT prosrc FROM pg_proc WHERE proname = 'trg_refund_approver_group')) > 0,
  'a refund approval from the Ops Hub is accepted (the hub checks the approver)');
SELECT pg_temp.check((SELECT array_agg(name ORDER BY sort_order) FROM roles
                       WHERE NOT is_retired AND NOT is_service AND NOT (is_self_service AND code <> 'student')
                         AND code NOT LIKE 'test\_%' AND code <> 'people_admin')
                     = ARRAY['Superadmin', 'Instructor', 'Student'],
  'people hold one of three roles: Superadmin, Instructor, Student');

-- 0032: staff alerts come from the Ops Hub; the engine records them and sends nothing while this is off
SELECT pg_temp.check((SELECT value FROM app_settings WHERE key = 'engine_staff_alerts') = 'false'::jsonb,
  'the engine sends no staff alerts of its own (the Ops Hub does)');

-- 0033: virtual classes
SELECT pg_temp.check((SELECT count(*) FROM sites WHERE is_virtual) = 1
                     AND (SELECT count(*) FROM metros WHERE is_virtual) = 1,
  'one built-in online city and location for virtual classes');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'sessions_virtual_site'),
  'a virtual class stays on the online location, and only a virtual class is there');
SELECT pg_temp.check(position('virtual' IN (SELECT pg_get_constraintdef(oid) FROM pg_constraint
                                             WHERE conname = 'sessions_no_room_overlap')) > 0,
  'online classes may overlap; the one-class-per-room rule leaves them out');
SELECT pg_temp.check((SELECT count(*) FROM addons WHERE code LIKE 'virtual-%-kit' AND ships) = 3,
  'the three virtual kits ship');

-- 0034: the class-day checklist and Finalize the Class
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'sessions_finalize_complete'),
  'a class is finalized only with every grade, signature and review box');

-- 0036: temporary passwords
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_identities'
                                                                   AND column_name = 'must_change'),
  'a temporary password is marked, so its owner chooses their own first');

-- 0037: online booking closes before class day
SELECT pg_temp.check(online_sales_close(timestamptz '2027-01-11 14:00+00', 'America/New_York')
                     = timestamptz '2027-01-11 09:00+00',
  'online booking closes before the class (5 hours since 0039)');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'sessions_sales_close'),
  'every class''s sales close follows the setting');

-- 0038: pretend Airtable edits (test site)
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'airtable_practice_changes'),
  'the test site keeps pretend Airtable edits apart from the real base');

-- 0039: hours-based online cutoff; business bookings
SELECT pg_temp.check(online_sales_close(timestamptz '2030-01-10 15:00Z', 'America/New_York') = timestamptz '2030-01-10 10:00Z',
  'online booking closes 5 hours before class by default');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'orders' AND column_name = 'booking_type'),
  'orders say whether a booking was made as an individual or a business');

-- 0040: promo codes.
SELECT pg_temp.check(to_regclass('discount_codes') IS NOT NULL AND to_regclass('discount_code_uses') IS NOT NULL,
  'discount (DC-) promo codes and their uses are kept');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'discount_codes_proof'),
  'a Red Cross price-match code needs proof');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'credit_codes_code_check'
                               AND pg_get_constraintdef(oid) LIKE '%(NBC|SC)%'),
  'student credit codes may start SC-');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM permissions WHERE code = 'promo_code.manage'),
  'there is a permission for managing promo codes');

-- 0041: the 12/29 test review.
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'orders' AND column_name = 'mail_zip'),
  'an order keeps the buyer''s mailing address');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'booking_questions_follow_up'),
  'a yes-or-no booking question can ask for a contact on Yes');
SELECT pg_temp.check((SELECT value::text FROM app_settings WHERE key = 'business_booking_max_seats') = '12',
  'a business books up to 12 seats online (0043; 9 for BLS)');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'discount_codes' AND column_name = 'stripe_promotion_code_id'),
  'a discount code keeps its Stripe promotion code');

-- 0042: NBC's shared Zoom room.
SELECT pg_temp.check(EXISTS (SELECT 1 FROM app_settings WHERE key = 'virtual_join_url'),
  'online classes can fall back to NBC''s Zoom room');

-- 0043: birth month and year on the account, the business seat caps.
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_accounts'
                               AND column_name = 'birth_month'), 'accounts keep a birth month and year');
SELECT pg_temp.check(EXISTS (SELECT 1 FROM app_settings WHERE key = 'business_booking_max_seats_bls'),
  'business BLS bookings have their own cap');

-- 0044: per-student roster notes hold a student from certificate processing.
SELECT pg_temp.check(EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'registrations'
                               AND column_name = 'roster_note_resolved_at'), 'a roster note is held until resolved');
SELECT pg_temp.check(jsonb_typeof((SELECT value FROM app_settings WHERE key = 'roster_note_options')) = 'array',
  'the roster note options are a list');

\echo 'All schema checks passed.'
ROLLBACK;
