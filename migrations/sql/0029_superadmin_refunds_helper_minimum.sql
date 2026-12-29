-- 0029 (12/29): two decisions from Christopher's testing review.
-- 1. A Superadmin may approve or turn down a refund that needs approval, as well as the Refund approvers group.
-- 2. A helper instructor is kept at the cutoff from 13 students (First Aid/CPR/AED) and 10 (BLS), not 12 / 9.
--    Only changed where it still has the old default (a value the team set stays).

-- While Refund approvers has members, only they (and a Superadmin, 0029) approve a refund that needs approval.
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

UPDATE app_settings SET value = '{"BLS": 10, "FA_CPR_AED": 13}'::jsonb, updated_at = now()
 WHERE key = 'co_instructor_min_enrollment' AND value = '{"BLS": 9, "FA_CPR_AED": 12}'::jsonb;
