"""Vendor applications.

Revision ID: 0015
Revises: 0014
Created: 2026-12-10

The SQL is migrations/sql/0015_vendor_applications.sql (frozen). Adds:
  * vendor_applications: the 1099 vendor instructor application from /become-a-vendor;
  * vendor_application_documents: its uploads, one typed slot each, with the check result;
  * permission vendor_application.view (operations, manager; the Superadmin has every permission);
  * setting vendor_intro_video_url.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0015_vendor_applications.sql")


def downgrade() -> None:
    run_sql("""
        DELETE FROM app_settings WHERE key = 'vendor_intro_video_url';
        DELETE FROM role_permissions WHERE permission_code = 'vendor_application.view';
        DELETE FROM api_key_permissions WHERE permission_code = 'vendor_application.view';
        DELETE FROM permissions WHERE code = 'vendor_application.view';
        DROP TABLE vendor_application_documents;
        DROP TABLE vendor_applications;
    """)
