"""Certificates read at upload, the applicant's corrections, consent, terms and an electronic signature.

Revision ID: 0019
Revises: 0018
Created: 2026-12-14

The SQL is migrations/sql/0019_flexible_certificates.sql (frozen). Adds:
  * certificate_readings: what the document reader found in a certificate file at upload time, by file hash
    (the check after sending reuses it);
  * vendor_application_documents.stated_details, and cert_key no longer required for a certificate;
  * vendor_applications: documents_consent_at, signature_name / signed_at, responsibilities_signed_at,
    terms_version, sms_transactional / sms_marketing;
  * associate_applications: the ARC Associate Agreement form's fields (certs_last_year, liability_insurance,
    red_cross_instructor, growth_support), signature, terms_version and message consents;
  * settings recruiting_bridge_url, recruiting_red_cross_rule and associate_terms.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0019_flexible_certificates.sql")


def downgrade() -> None:
    run_sql("""
        DELETE FROM app_settings WHERE key IN ('recruiting_bridge_url', 'recruiting_red_cross_rule', 'associate_terms');
        ALTER TABLE associate_applications
          DROP CONSTRAINT associate_applications_signed,
          DROP COLUMN certs_last_year, DROP COLUMN liability_insurance, DROP COLUMN red_cross_instructor,
          DROP COLUMN growth_support, DROP COLUMN growth_support_other, DROP COLUMN signature_name,
          DROP COLUMN signed_at, DROP COLUMN terms_version, DROP COLUMN sms_transactional, DROP COLUMN sms_marketing;
        ALTER TABLE vendor_applications
          DROP CONSTRAINT vendor_applications_signed,
          DROP COLUMN documents_consent_at, DROP COLUMN signature_name, DROP COLUMN signed_at,
          DROP COLUMN responsibilities_signed_at, DROP COLUMN terms_version, DROP COLUMN sms_transactional,
          DROP COLUMN sms_marketing;
        ALTER TABLE vendor_application_documents DROP COLUMN stated_details;
        -- Certificates sent without a slot get the closest old one, so the old rule can hold again.
        UPDATE vendor_application_documents SET cert_key = CASE doc_type WHEN 'cert_update' THEN 'arc_2025_update'
                                                                         ELSE 'arc_fa_cpr_aed' END
         WHERE cert_key IS NULL AND doc_type IN ('instructor_cert', 'cert_update');
        ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_cert_typed;
        ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_cert_typed CHECK (
            (doc_type IN ('instructor_cert', 'cert_update')) = (cert_key IS NOT NULL));
        DROP TABLE certificate_readings;
    """)
