-- 0031 (12/29, Christopher): the booking app has three roles people hold: Superadmin, Instructor and Student.
-- Customer service works in the NBC Ops Hub only.
--
--   * roles.is_service: a role only a connected tool's own account holds. Nobody is given it and nobody signs in
--     with it. The tool vouches for the person it acts for (the Ops Hub checks its own logins and who may approve a
--     refund) and the booking app records that person's name with each action.
--   * The role code customer_service stays (alerts, permissions and history refer to it) but becomes "NBC Ops Hub
--     (service account)": its permissions are what the hub may do. One account holds it, NBC Ops Hub.
--   * The people who held Customer service lose it, and their accounts are switched off with the reason
--     ops_hub_staff ("works in the Ops Hub"). Their names stay for the history, staff groups and alert emails.
--   * Refund approvals that come from the Ops Hub's account are accepted: the hub checks the approver.

ALTER TABLE roles ADD COLUMN is_service boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN roles.is_service IS
  'Only a connected tool''s own account holds it (0031): never given to a person, never used to sign in.';

ALTER TABLE user_accounts DROP CONSTRAINT IF EXISTS user_accounts_deactivated_reason_check;
ALTER TABLE user_accounts ADD CONSTRAINT user_accounts_deactivated_reason_check
  CHECK (deactivated_reason IN ('not_active_1099', 'ops_hub_staff'));
COMMENT ON COLUMN user_accounts.deactivated_reason IS
  'Why the account is switched off by the system: not_active_1099 = an instructor who is not active 1099 in Airtable '
  '(0028); ops_hub_staff = works in the Ops Hub, with no booking-app sign-in (0031).';

UPDATE roles SET name = 'NBC Ops Hub (service account)',
       description = 'The Ops Hub''s own account in the booking app: what the hub may do for its staff. Nobody is '
                     'given this role or signs in with it; customer service works in the Ops Hub.',
       is_service = true, is_self_service = true
 WHERE code = 'customer_service';

INSERT INTO user_accounts (email, display_name, status, email_verified_at)
VALUES ('opshub-service@nationsbestcpr.com', 'NBC Ops Hub', 'active', now())
ON CONFLICT (email) DO NOTHING;

-- Everyone else who held Customer service: role removed, account switched off (works in the Ops Hub).
SELECT set_config('nbc.role_swap', 'on', true);
UPDATE user_accounts a SET status = 'deactivated', deactivated_reason = 'ops_hub_staff', updated_at = now()
 WHERE a.email <> 'opshub-service@nationsbestcpr.com'
   AND EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id AND ur.role_code = 'customer_service'
                  AND ur.revoked_at IS NULL)
   AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.code = ur.role_code
                    WHERE ur.user_account_id = a.id AND ur.revoked_at IS NULL AND r.grants_all);
UPDATE user_roles ur SET revoked_at = now(),
       revoked_by_user_id = (SELECT id FROM user_accounts WHERE email = 'opshub-service@nationsbestcpr.com')
 WHERE ur.role_code = 'customer_service' AND ur.revoked_at IS NULL
   AND ur.user_account_id <> (SELECT id FROM user_accounts WHERE email = 'opshub-service@nationsbestcpr.com');
SELECT set_config('nbc.role_swap', 'off', true);

INSERT INTO user_roles (user_account_id, role_code)
SELECT a.id, 'customer_service' FROM user_accounts a
 WHERE a.email = 'opshub-service@nationsbestcpr.com'
   AND NOT EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id AND ur.revoked_at IS NULL);

-- While Refund approvers has members, only they, a Superadmin (0029) or the Ops Hub (0031: the hub checks who
-- approves) approve a refund that needs approval.
CREATE OR REPLACE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id)
     AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                      WHERE ur.user_account_id = NEW.approved_by_user_id AND ur.revoked_at IS NULL
                        AND (ro.grants_all OR ro.is_service)) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;
