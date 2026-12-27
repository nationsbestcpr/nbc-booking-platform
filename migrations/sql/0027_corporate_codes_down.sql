-- 0027 down: refuses while corporate codes exist, so nothing is lost silently.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM corporate_codes) THEN
    RAISE EXCEPTION '0027 down: corporate codes exist; remove them first';
  END IF;
END $$;

DROP TRIGGER corporate_codes_code_not_taken ON corporate_codes;
DROP TRIGGER credit_codes_code_not_taken ON credit_codes;
DROP FUNCTION trg_code_not_taken();
DROP TRIGGER orders_release_corporate_seats ON orders;
DROP FUNCTION trg_order_releases_corporate_seats();
DROP TABLE corporate_code_uses;
DROP FUNCTION trg_corporate_code_use();
DROP TABLE corporate_codes;

DELETE FROM role_permissions WHERE permission_code = 'corporate.manage';
DELETE FROM permissions WHERE code = 'corporate.manage';
