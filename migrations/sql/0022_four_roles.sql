-- 0022: four roles, one per account (12/17).
-- Frozen: later edits to db/schema.sql never change what this does.
--
-- Roles: Superadmin (admin), Customer service, Instructor, Student. Manager, Operations, Helper instructor
-- recruiting, Second-class approver, Viewer and User are retired: they stay in the table for the history (the
-- action log and revoked grants point at them) but grant nothing and can't be given. Customer service takes every
-- office permission they had; Student takes what User had. Lead, helper and certified helper are not roles: they
-- are the job an instructor holds in one class (assignments.role).

ALTER TABLE roles ADD COLUMN is_retired boolean NOT NULL DEFAULT false;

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

-- One role per account. The highest role each account holds is kept: Superadmin, then Customer service (anyone on
-- a retired office role), then Instructor, then Student (anyone on User or Student). Instructor applicants who
-- haven't booked keep no role, so their sign-in stays limited to their application.
ALTER TABLE user_roles DISABLE TRIGGER user_roles_guard;

CREATE TEMP TABLE _role_actor ON COMMIT DROP AS
SELECT (SELECT ur.user_account_id FROM user_roles ur JOIN user_accounts a ON a.id = ur.user_account_id
         WHERE ur.role_code = 'admin' AND ur.revoked_at IS NULL AND a.status = 'active'
         ORDER BY ur.granted_at LIMIT 1) AS id;

INSERT INTO user_roles (user_account_id, role_code, scope_metro_id, granted_by_user_id)
SELECT DISTINCT ur.user_account_id, 'customer_service', ur.scope_metro_id, (SELECT id FROM _role_actor)
  FROM user_roles ur
 WHERE ur.revoked_at IS NULL
   AND ur.role_code IN ('manager', 'operations', 'helper_recruiting', 'location_approver', 'viewer')
   AND NOT EXISTS (SELECT 1 FROM user_roles x WHERE x.user_account_id = ur.user_account_id AND x.revoked_at IS NULL
                      AND (x.role_code = 'admin'
                           OR (x.role_code = 'customer_service'
                               AND (x.scope_metro_id IS NULL OR x.scope_metro_id = ur.scope_metro_id))));

INSERT INTO user_roles (user_account_id, role_code)
SELECT DISTINCT ur.user_account_id, 'student'
  FROM user_roles ur
 WHERE ur.revoked_at IS NULL AND ur.role_code = 'user'
   AND NOT EXISTS (SELECT 1 FROM user_roles x WHERE x.user_account_id = ur.user_account_id AND x.revoked_at IS NULL
                      AND x.role_code NOT IN ('user'))
   AND NOT EXISTS (SELECT 1 FROM vendor_applications v WHERE v.user_account_id = ur.user_account_id)
   AND NOT EXISTS (SELECT 1 FROM associate_applications p WHERE p.user_account_id = ur.user_account_id);

WITH keep AS (
  SELECT user_account_id,
         CASE WHEN bool_or(role_code = 'admin') THEN 'admin'
              WHEN bool_or(role_code = 'customer_service') THEN 'customer_service'
              WHEN bool_or(role_code = 'instructor') THEN 'instructor'
              WHEN bool_or(role_code = 'student') THEN 'student' END AS code
    FROM user_roles WHERE revoked_at IS NULL GROUP BY user_account_id
)
UPDATE user_roles ur
   SET revoked_at = now(), revoked_by_user_id = coalesce((SELECT id FROM _role_actor), ur.user_account_id)
  FROM keep k
 WHERE k.user_account_id = ur.user_account_id AND ur.revoked_at IS NULL
   AND ur.role_code IS DISTINCT FROM k.code;

ALTER TABLE user_roles ENABLE TRIGGER user_roles_guard;

-- A grant made inside a role swap (below) may revoke the account's other role without the usual checks: the
-- grant itself was already checked.
CREATE OR REPLACE FUNCTION trg_user_roles_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  v_actor bigint;
  v_role  roles%ROWTYPE;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_actor := NEW.granted_by_user_id;
  ELSIF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    IF current_setting('nbc.role_swap', true) = 'on' THEN
      RETURN NEW;                       -- revoked by a role swap: the grant itself was checked
    END IF;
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

-- One role per account, enforced on every grant: a retired role can't be given; Student is never added to an
-- account that already holds another role (instructors and staff book with a separate student account); any
-- other grant replaces the account's current role. The same role in another city is allowed.
CREATE FUNCTION trg_user_roles_one_role() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_role roles%ROWTYPE;
BEGIN
  SELECT * INTO v_role FROM roles WHERE code = NEW.role_code;
  IF v_role.is_retired THEN
    RAISE EXCEPTION 'role % is retired', NEW.role_code USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = NEW.user_account_id AND revoked_at IS NULL
                AND role_code <> NEW.role_code) THEN
    IF v_role.is_self_service THEN
      RETURN NULL;
    END IF;
    PERFORM set_config('nbc.role_swap', 'on', true);
    UPDATE user_roles SET revoked_at = now(),
           revoked_by_user_id = coalesce(NEW.granted_by_user_id, NEW.user_account_id)
     WHERE user_account_id = NEW.user_account_id AND revoked_at IS NULL AND role_code <> NEW.role_code;
    PERFORM set_config('nbc.role_swap', 'off', true);
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER user_roles_one_role BEFORE INSERT ON user_roles
  FOR EACH ROW EXECUTE FUNCTION trg_user_roles_one_role();
