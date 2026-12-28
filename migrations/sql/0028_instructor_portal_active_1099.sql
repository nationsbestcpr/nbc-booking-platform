-- 0028 (12/29): only active 1099 instructors can sign in to the instructor portal.
-- Airtable's Instructors table is the source: STATUS Active and Employment Type including 1099, still in Airtable.
-- Everyone else with an instructor account is deactivated (reason 'not_active_1099'), and comes back by itself
-- when Airtable makes them active 1099 again. Staff accounts linked to an instructor record are left alone.

ALTER TABLE instructors
  ADD COLUMN portal_eligible boolean GENERATED ALWAYS AS
    (status = 'active' AND '1099' = ANY (employment_types) AND source_deleted_at IS NULL) STORED;
COMMENT ON COLUMN instructors.portal_eligible IS
  'Active in Airtable, Employment Type 1099, still in Airtable: may sign in to the instructor portal (0028).';

ALTER TABLE user_accounts
  ADD COLUMN deactivated_reason text CHECK (deactivated_reason IN ('not_active_1099'));
COMMENT ON COLUMN user_accounts.deactivated_reason IS
  'Why the database deactivated the account: not_active_1099 = an instructor who is not active 1099 in Airtable (0028).';

-- Is this account an instructor-only account (no staff role)?
CREATE FUNCTION is_instructor_only_account(p_user bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code = 'instructor' AND revoked_at IS NULL)
     AND NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code IN ('admin', 'customer_service')
                                                AND revoked_at IS NULL)
$$;

-- Apply the rule to one instructor's account.
CREATE FUNCTION apply_instructor_portal_rule() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.user_account_id IS NULL OR NOT is_instructor_only_account(NEW.user_account_id) THEN
    RETURN NULL;
  END IF;
  IF NEW.portal_eligible THEN
    UPDATE user_accounts SET status = 'active', deactivated_reason = NULL, updated_at = now()
     WHERE id = NEW.user_account_id AND status = 'deactivated' AND deactivated_reason = 'not_active_1099';
  ELSE
    UPDATE user_accounts SET status = 'deactivated', deactivated_reason = 'not_active_1099', updated_at = now()
     WHERE id = NEW.user_account_id AND status IN ('active', 'invited');
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER trg_instructor_portal_rule
  AFTER INSERT OR UPDATE OF status, employment_types, source_deleted_at, user_account_id ON instructors
  FOR EACH ROW EXECUTE FUNCTION apply_instructor_portal_rule();

-- Refuse to switch an instructor-only account back on while its instructor isn't active 1099.
CREATE FUNCTION refuse_ineligible_instructor_account() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'active' AND OLD.status IS DISTINCT FROM 'active' AND is_instructor_only_account(NEW.id)
     AND EXISTS (SELECT 1 FROM instructors i WHERE i.user_account_id = NEW.id AND NOT i.portal_eligible) THEN
    RAISE EXCEPTION 'only active 1099 instructors can sign in: this instructor is not Active with Employment Type 1099 in Airtable'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'active' THEN
    NEW.deactivated_reason := NULL;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER trg_refuse_ineligible_instructor_account
  BEFORE UPDATE OF status ON user_accounts
  FOR EACH ROW EXECUTE FUNCTION refuse_ineligible_instructor_account();

-- The clean-up: every instructor-only account whose instructor is not active 1099 now.
UPDATE user_accounts a SET status = 'deactivated', deactivated_reason = 'not_active_1099', updated_at = now()
  FROM instructors i
 WHERE i.user_account_id = a.id AND NOT i.portal_eligible AND a.status IN ('active', 'invited')
   AND is_instructor_only_account(a.id);
