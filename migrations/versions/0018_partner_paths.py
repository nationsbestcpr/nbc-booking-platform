"""Three ways to apply, the Associate Partner application, and the documents applicants download.

Revision ID: 0018
Revises: 0017
Created: 2026-12-11

The SQL is migrations/sql/0018_partner_paths.sql (frozen). Adds:
  * associate_applications and associate_application_events: the Associate Partner track, with its own statuses
    (applied, call_booked, requirements, forwarded, red_cross_signed, active, not_approved, withdrawn); one open
    application per email. Vendor + Associate applications sent before this release get theirs;
  * vendor_applications.handbook_read_at, and 'responsibilities_agreement' as a document type (the signed
    Professional Responsibilities Agreement); vendor_applications.associate_status goes (the track has it now);
  * vendor_form_downloads: the W-9 (the IRS's link), the Instructor Handbook and the Professional Responsibilities
    Agreement, uploaded on Recruiting settings;
  * permissions associate_application.view and .manage (operations, manager).
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0018_partner_paths.sql")


def downgrade() -> None:
    run_sql("""
        DELETE FROM role_permissions WHERE permission_code IN ('associate_application.view', 'associate_application.manage');
        DELETE FROM api_key_permissions WHERE permission_code IN ('associate_application.view', 'associate_application.manage');
        DELETE FROM permissions WHERE code IN ('associate_application.view', 'associate_application.manage');
        UPDATE vendor_application_statuses
           SET applicant_message = 'Thank you for signing the Vendor Agreement and Handbook acknowledgment. Next: the Enrollware tutorial.',
               staff_note = 'Vendor Agreement and Handbook acknowledgment signed.'
         WHERE code = 'signed' AND applicant_message = 'Your onboarding call is done. Next: the Enrollware tutorial.';
        DROP TABLE vendor_form_downloads;
        DELETE FROM vendor_application_events
         WHERE document_id IN (SELECT id FROM vendor_application_documents WHERE doc_type = 'responsibilities_agreement');
        UPDATE vendor_application_documents SET replaces_document_id = NULL
         WHERE replaces_document_id IN (SELECT id FROM vendor_application_documents WHERE doc_type = 'responsibilities_agreement');
        DELETE FROM vendor_application_documents WHERE doc_type = 'responsibilities_agreement';
        ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_doc_type_check;
        ALTER TABLE vendor_application_documents ADD CONSTRAINT vendor_application_documents_doc_type_check CHECK (doc_type IN (
            'resume', 'drivers_license', 'instructor_cert', 'cert_update', 'equipment_photo',
            'background_check', 'w9', 'liability_insurance'));
        ALTER TABLE vendor_applications DROP COLUMN handbook_read_at;
        ALTER TABLE vendor_applications ADD COLUMN associate_status text NOT NULL DEFAULT 'not_selected'
            CHECK (associate_status IN ('not_selected', 'application_sent', 'application_submitted', 'active'));
        UPDATE vendor_applications v SET associate_status = 'application_submitted'
          FROM associate_applications a WHERE a.vendor_application_id = v.id AND v.path = 'vendor_associate';
        ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_associate_path CHECK (
            path = 'vendor_associate' OR associate_status = 'not_selected');
        DROP TABLE associate_application_events;
        DROP TABLE associate_applications;
        DROP FUNCTION trg_associate_application_status();
    """)
