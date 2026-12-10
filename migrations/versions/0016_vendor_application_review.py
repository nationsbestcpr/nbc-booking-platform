"""Vendor application review: statuses, history and notes, Claude's document checks, the applicant's account.

Revision ID: 0016
Revises: 0015
Created: 2026-12-10

The SQL is migrations/sql/0016_vendor_application_review.sql (frozen). Adds:
  * vendor_application_statuses: the build spec's built-in statuses (fixed) and custom ones admins add, each in
    a fixed stage; vendor_applications.status now points at it (a switched-off status can't be newly set);
  * vendor_application_events: status changes (staff ones with a note), check results, document decisions,
    uploads, notes;
  * vendor_applications: status_changed_at, user_account_id, the one-time follow link, date_of_birth, checks_done_at;
  * vendor_application_documents: check_details, expires_on, source, replaces_document_id, replaced_at,
    decided_by_user_id;
  * permissions vendor_application.manage (operations, manager) and vendor_application.statuses (admins);
  * settings vendor_checks_min_confidence, vendor_checks_auto_decline, vendor_background_check_max_age_days;
  * a check job for every document not checked yet.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0016_vendor_application_review.sql")


def downgrade() -> None:
    run_sql("""
        DELETE FROM app_settings WHERE key IN ('vendor_checks_min_confidence', 'vendor_checks_auto_decline',
                                               'vendor_background_check_max_age_days');
        DELETE FROM role_permissions WHERE permission_code IN ('vendor_application.manage', 'vendor_application.statuses');
        DELETE FROM api_key_permissions WHERE permission_code IN ('vendor_application.manage', 'vendor_application.statuses');
        DELETE FROM permissions WHERE code IN ('vendor_application.manage', 'vendor_application.statuses');
        DELETE FROM outbox_jobs WHERE target = 'internal' AND operation = 'vendor_document_check';
        DROP TABLE vendor_application_events;
        DROP INDEX vendor_application_documents_current_idx;
        ALTER TABLE vendor_application_documents DROP CONSTRAINT vendor_application_documents_resubmitted,
            DROP CONSTRAINT vendor_application_documents_source_check,
            DROP COLUMN decided_by_user_id, DROP COLUMN replaced_at, DROP COLUMN replaces_document_id,
            DROP COLUMN source, DROP COLUMN expires_on, DROP COLUMN check_details;
        DROP TRIGGER vendor_applications_status ON vendor_applications;
        DROP FUNCTION trg_vendor_application_status();
        DROP INDEX vendor_applications_account_idx;
        DROP INDEX vendor_applications_follow_token_key;
        ALTER TABLE vendor_applications DROP CONSTRAINT vendor_applications_follow_token,
            DROP COLUMN checks_done_at, DROP COLUMN date_of_birth, DROP COLUMN follow_token_expires_at,
            DROP COLUMN follow_token_hash, DROP COLUMN user_account_id, DROP COLUMN status_changed_at;
        ALTER TABLE vendor_applications DROP CONSTRAINT vendor_applications_status_fkey;
        UPDATE vendor_applications SET status = 'manual_review'
         WHERE status NOT IN ('applied', 'needs_fix', 'manual_review', 'bridge_course', 'not_vendor_eligible',
                              'declined', 'verified', 'call_booked', 'signed', 'active', 'withdrawn');
        ALTER TABLE vendor_applications ADD CONSTRAINT vendor_applications_status_check CHECK (status IN (
            'applied', 'needs_fix', 'manual_review', 'bridge_course', 'not_vendor_eligible',
            'declined', 'verified', 'call_booked', 'signed', 'active', 'withdrawn'));
        DROP TABLE vendor_application_statuses;
        DROP FUNCTION trg_vendor_status_built_in_fixed();
    """)
