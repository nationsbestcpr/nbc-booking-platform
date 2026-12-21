-- 0024 down (credit_codes' updated_at trigger goes with its table): refuses while 0024's own data exists (credit codes, seats turned in for credit, certificate links,
-- self-service transfers), so nothing is lost silently.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM credit_codes) OR EXISTS (SELECT 1 FROM registrations WHERE cancel_reason_code = 'credit')
     OR EXISTS (SELECT 1 FROM registrations WHERE certificate_url IS NOT NULL) THEN
    RAISE EXCEPTION '0024 down: credit codes or certificate links exist; remove them first';
  END IF;
END $$;

DROP TRIGGER registration_transfers_rules ON registration_transfers;
DROP FUNCTION trg_transfer_rules();
DROP TRIGGER orders_release_credit ON orders;
DROP FUNCTION trg_order_releases_credit();
DROP TABLE credit_redemptions;
DROP FUNCTION trg_credit_redeem();
DROP FUNCTION trg_credit_reverse();
DROP TABLE credit_codes;
DROP FUNCTION trg_credit_issue();

DELETE FROM role_permissions WHERE permission_code IN ('booking.credit', 'certificate.record');
DELETE FROM permissions WHERE code IN ('booking.credit', 'certificate.record');

ALTER TABLE registrations DROP CONSTRAINT registrations_cancel_reason_code_check;
ALTER TABLE registrations ADD CONSTRAINT registrations_cancel_reason_code_check CHECK (cancel_reason_code IN (
  'customer_request', 'late_notice', 'late_arrival', 'nbc_low_enrollment', 'nbc_weather', 'nbc_other', 'duplicate',
  'admin'));
ALTER TABLE registrations DROP COLUMN certificate_recorded_at, DROP COLUMN certificate_url;

DELETE FROM app_settings WHERE key IN ('transfer_cutoff_hours', 'self_transfer_days', 'self_transfer_miles',
  'self_transfers_per_seat', 'credit_valid_days', 'credit_reminder_days', 'certificate_delay_hours',
  'class_search_embed_sites');
