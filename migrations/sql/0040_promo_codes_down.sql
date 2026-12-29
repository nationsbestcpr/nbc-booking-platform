DELETE FROM role_permissions WHERE permission_code = 'promo_code.manage';
DELETE FROM permissions WHERE code = 'promo_code.manage';
DROP TRIGGER IF EXISTS orders_release_discount ON orders;
DROP FUNCTION IF EXISTS trg_order_releases_discount();
DROP TABLE IF EXISTS discount_code_uses;
DROP FUNCTION IF EXISTS trg_discount_code_use();
DROP TABLE IF EXISTS discount_codes;
ALTER TABLE credit_codes DROP CONSTRAINT credit_codes_code_check;
ALTER TABLE credit_codes ADD CONSTRAINT credit_codes_code_check
  CHECK (code ~ '^NBC-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$') NOT VALID;
ALTER TABLE corporate_codes DROP CONSTRAINT corporate_codes_code_check;
ALTER TABLE corporate_codes ADD CONSTRAINT corporate_codes_code_check
  CHECK (code ~ '^NBC-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$') NOT VALID;
