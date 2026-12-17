-- 0022 downgrade: the nine roles come back with their 0021 permissions; customer service goes back to its own.
-- Frozen: later edits to db/schema.sql never change what this does. Grants revoked by 0022 stay revoked.
DROP TRIGGER user_roles_one_role ON user_roles;
DROP FUNCTION trg_user_roles_one_role();
UPDATE roles SET description = 'Customer service plus large refunds, extra seats over the limit and the audit log.' WHERE code = 'manager';
UPDATE roles SET description = 'Teaching side: post classes to instructors, approve who teaches, add helpers, coverage.' WHERE code = 'operations';
UPDATE roles SET description = 'Gets alerts when a waiting list justifies a helper instructor; sees demand and coverage.' WHERE code = 'helper_recruiting';
UPDATE roles SET description = 'Gets alerts when a small room has enough people waiting for a second class.' WHERE code = 'location_approver';
UPDATE roles SET description = 'Read-only overview: classes, waiting lists, coverage and reports.' WHERE code = 'viewer';
UPDATE roles SET description = 'Anyone with an account: browse and book classes, manage their profile. Every new account starts here.' WHERE code = 'user';
UPDATE roles SET description = 'Find classes and students; book by phone or invoice; transfer, cancel, refund within policy.' WHERE code = 'customer_service';
UPDATE roles SET description = 'Has booked a class: sees their bookings and certificates. Granted automatically when a seat is paid for.' WHERE code = 'student';
DELETE FROM role_permissions WHERE role_code = 'customer_service' AND permission_code <> ALL (ARRAY['booking.cancel', 'booking.create_invoice', 'booking.create_phone', 'booking.transfer', 'booking.transfer_bulk', 'class.view', 'payment.charge_saved_card', 'payment.view', 'refund.issue', 'shipping.manage', 'student.edit', 'student.note', 'student.view', 'waitlist.manage', 'waitlist.view']);
DELETE FROM role_permissions WHERE role_code = 'student' AND permission_code <> ALL (ARRAY['self.book', 'self.bookings_view', 'self.profile_manage']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'manager', unnest(ARRAY['associate_application.manage', 'associate_application.view', 'audit.view', 'booking.attendance', 'booking.cancel', 'booking.create_invoice', 'booking.create_phone', 'booking.transfer', 'booking.transfer_bulk', 'class.capacity_override', 'class.packet_view', 'class.red_cross_number', 'class.view', 'content.approve', 'pay.adjust', 'payment.charge_saved_card', 'payment.view', 'refund.approve_large', 'refund.issue', 'report.view', 'shipping.manage', 'student.edit', 'student.note', 'student.view', 'teaching.coverage_view', 'vendor_application.manage', 'vendor_application.view', 'waitlist.manage', 'waitlist.view']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'operations', unnest(ARRAY['alert.coverage', 'associate_application.manage', 'associate_application.view', 'booking.attendance', 'class.packet_view', 'class.red_cross_number', 'class.roster_export', 'class.sync_now', 'class.view', 'content.edit', 'instructor.manage', 'instructor.requests', 'instructor.view', 'pay.adjust', 'pay.view_all', 'teaching.award', 'teaching.coverage_view', 'teaching.helper_assign', 'teaching.post_offer', 'vendor_application.manage', 'vendor_application.view', 'waitlist.view']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'helper_recruiting', unnest(ARRAY['alert.helper_demand', 'class.view', 'instructor.view', 'teaching.coverage_view', 'waitlist.view']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'location_approver', unnest(ARRAY['alert.second_session', 'class.view', 'waitlist.view']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'viewer', unnest(ARRAY['class.view', 'report.view', 'teaching.coverage_view', 'waitlist.view']);
INSERT INTO role_permissions (role_code, permission_code) SELECT 'user', unnest(ARRAY['self.book', 'self.profile_manage']);
CREATE OR REPLACE FUNCTION trg_user_roles_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  v_actor bigint;
  v_role  roles%ROWTYPE;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_actor := NEW.granted_by_user_id;
  ELSIF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    v_actor := NEW.revoked_by_user_id;
  ELSE
    RETURN NEW;
  END IF;
  IF v_actor IS NULL THEN
    RETURN NEW;
  END IF;
  SELECT * INTO v_role FROM roles WHERE code = NEW.role_code;
  IF v_role.is_self_service THEN
    RAISE EXCEPTION 'role % is granted automatically, not by a person', NEW.role_code
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT user_has_permission(v_actor, 'user.manage') THEN
    RAISE EXCEPTION 'user % lacks permission user.manage', v_actor
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_role.grants_all AND NOT EXISTS (
       SELECT 1 FROM user_roles ur
         JOIN roles r ON r.code = ur.role_code
         JOIN user_accounts a ON a.id = ur.user_account_id
        WHERE ur.user_account_id = v_actor AND ur.revoked_at IS NULL
          AND r.grants_all AND a.status = 'active') THEN
    RAISE EXCEPTION 'only an admin can grant or revoke role %', NEW.role_code
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
ALTER TABLE roles DROP COLUMN is_retired;
