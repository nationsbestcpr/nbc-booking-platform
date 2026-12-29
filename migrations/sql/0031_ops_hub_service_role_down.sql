-- Back to 0030: Customer service is a role people hold again (the people switched off by 0031 are switched back on
-- with it), and the Ops Hub's account is removed from it.
SELECT set_config('nbc.role_swap', 'on', true);
INSERT INTO user_roles (user_account_id, role_code)
SELECT a.id, 'customer_service' FROM user_accounts a WHERE a.deactivated_reason = 'ops_hub_staff';
UPDATE user_accounts SET status = 'active', deactivated_reason = NULL, updated_at = now()
 WHERE deactivated_reason = 'ops_hub_staff';
UPDATE user_roles SET revoked_at = now(), revoked_by_user_id = user_account_id
 WHERE revoked_at IS NULL AND user_account_id = (SELECT id FROM user_accounts WHERE email = 'opshub-service@nationsbestcpr.com');
SELECT set_config('nbc.role_swap', 'off', true);
UPDATE user_accounts SET status = 'deactivated', updated_at = now() WHERE email = 'opshub-service@nationsbestcpr.com';

UPDATE roles SET name = 'Customer service',
       description = 'All office work: students and bookings, refunds and their approval, extra seats, classes, '
                     'instructors and teaching, recruiting, pay, alerts and reports. People, roles, API keys and '
                     'settings stay with the Superadmin.',
       is_self_service = false
 WHERE code = 'customer_service';

CREATE OR REPLACE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id)
     AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                      WHERE ur.user_account_id = NEW.approved_by_user_id AND ur.revoked_at IS NULL
                        AND ro.grants_all) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;

ALTER TABLE user_accounts DROP CONSTRAINT IF EXISTS user_accounts_deactivated_reason_check;
ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_deactivated_reason_check
  CHECK (deactivated_reason IN ('not_active_1099'));
ALTER TABLE roles DROP COLUMN is_service;
