DROP TRIGGER IF EXISTS trg_refuse_ineligible_instructor_account ON user_accounts;
DROP FUNCTION IF EXISTS refuse_ineligible_instructor_account();
DROP TRIGGER IF EXISTS trg_instructor_portal_rule ON instructors;
DROP FUNCTION IF EXISTS apply_instructor_portal_rule();
DROP FUNCTION IF EXISTS is_instructor_only_account(bigint);
ALTER TABLE user_accounts DROP COLUMN IF EXISTS deactivated_reason;
ALTER TABLE instructors DROP COLUMN IF EXISTS portal_eligible;
