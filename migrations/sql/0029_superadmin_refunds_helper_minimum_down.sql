-- 0029 down: only the Refund approvers group approves; the helper instructor minimum back to 12 / 9.

-- While Refund approvers has members, only they approve a refund that needs approval.
CREATE OR REPLACE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;

UPDATE app_settings SET value = '{"BLS": 9, "FA_CPR_AED": 12}'::jsonb, updated_at = now()
 WHERE key = 'co_instructor_min_enrollment' AND value = '{"BLS": 10, "FA_CPR_AED": 13}'::jsonb;
